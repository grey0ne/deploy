"""The project's own Postgres user in the shared DigitalOcean cluster.

The DigitalOcean API creates users and databases but cannot grant privileges or change owners,
so this is done in SQL as the cluster admin (``doadmin``), whose credentials are read from the
API on every run and never stored in env.prod:

- the role ``DATABASE_USER`` (default: the project name) is created by the admin, which in
  Postgres 16 makes the admin able to manage it, and gets a new random password;
- the role becomes the owner of ``DATABASE_NAME`` and of every object the admin owns in it
  (a project that used the admin user keeps its tables, now owned by its own role);
- other roles of the cluster lose the default CONNECT privilege on the database;
- the role gets a CONNECTION LIMIT (deploy.json ``database.connection_limit``): the cluster's
  connection slots are shared by every project.

The SQL runs in a postgres container on the server (the cluster firewall admits only the
droplets), with the secrets on stdin: neither the admin password nor the new password is on a
command line, and the new password reaches Postgres only as a SCRAM verifier (never in its logs).
"""
import base64
import hashlib
import hmac
import re
import secrets
import shlex
import subprocess
import time

from scripts.compose.services import POSTGRES_IMAGE
from scripts.printing import print_error, print_status

ADMIN_USER = 'doadmin'
IDENTIFIER = re.compile(r'^[a-z_][a-z0-9_-]{0,62}$')
SCRAM_ITERATIONS = 4096
CONNECT_ATTEMPTS = 6
CONNECT_RETRY_SECONDS = 10


class DatabaseUserError(Exception):
    pass


def generate_password() -> str:
    """URL-safe, so it fits a DATABASE_URL without escaping."""
    return secrets.token_urlsafe(32)


def scram_sha256(password: str, salt: bytes | None = None, iterations: int = SCRAM_ITERATIONS) -> str:
    """The SCRAM-SHA-256 verifier Postgres stores for a password (RFC 5802 / 7677)."""
    salt = salt if salt is not None else secrets.token_bytes(16)
    salted = hashlib.pbkdf2_hmac('sha256', password.encode(), salt, iterations)
    client_key = hmac.new(salted, b'Client Key', 'sha256').digest()
    stored_key = hashlib.sha256(client_key).digest()
    server_key = hmac.new(salted, b'Server Key', 'sha256').digest()
    b64 = lambda raw: base64.b64encode(raw).decode()  # noqa: E731
    return f'SCRAM-SHA-256${iterations}:{b64(salt)}${b64(stored_key)}:{b64(server_key)}'


def check_identifier(kind: str, name: str) -> str:
    if not IDENTIFIER.match(name):
        raise DatabaseUserError(
            f'{kind} {name!r}: use lowercase letters, digits, _ and - (starting with a letter or _)'
        )
    return name


def ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def access_sql(role: str, database: str, password_verifier: str, connection_limit: int = -1) -> str:
    """psql script run as the cluster admin, connected to its maintenance database. Idempotent."""
    if isinstance(connection_limit, bool) or not isinstance(connection_limit, int) or (connection_limit < 1 and connection_limit != -1):
        raise DatabaseUserError(f'invalid connection limit {connection_limit!r}')
    check_identifier('Database user', role)
    check_identifier('Database', database)
    if role == ADMIN_USER:
        raise DatabaseUserError(f'the project database user must not be the cluster admin {ADMIN_USER}')
    r, d = ident(role), ident(database)
    # Objects of the admin inside the project database that move to the project role. Sequences
    # owned by a column (serial / identity) move with their table; extension members stay.
    transfer = f"""
DO $transfer$
DECLARE
    obj record;
    admin_oid oid := (SELECT oid FROM pg_roles WHERE rolname = current_user);
BEGIN
    FOR obj IN
        SELECT n.nspname FROM pg_namespace n
        WHERE n.nspowner = admin_oid AND n.nspname <> 'information_schema' AND n.nspname NOT LIKE 'pg\\_%'
          AND NOT EXISTS (SELECT 1 FROM pg_depend e WHERE e.classid = 'pg_namespace'::regclass AND e.objid = n.oid AND e.deptype = 'e')
    LOOP
        EXECUTE format('ALTER SCHEMA %I OWNER TO %I', obj.nspname, {literal(role)});
    END LOOP;

    FOR obj IN
        SELECT c.oid::regclass AS name, c.relkind FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE c.relowner = admin_oid AND c.relkind IN ('r', 'p', 'v', 'm', 'f', 'S')
          AND n.nspname <> 'information_schema' AND n.nspname NOT LIKE 'pg\\_%'
          AND NOT EXISTS (SELECT 1 FROM pg_depend e WHERE e.classid = 'pg_class'::regclass AND e.objid = c.oid AND e.deptype = 'e')
          AND NOT (c.relkind = 'S' AND EXISTS (
              SELECT 1 FROM pg_depend s WHERE s.classid = 'pg_class'::regclass AND s.objid = c.oid
                AND s.refclassid = 'pg_class'::regclass AND s.deptype IN ('a', 'i')))
    LOOP
        EXECUTE format('ALTER %s %s OWNER TO %I',
            CASE obj.relkind WHEN 'S' THEN 'SEQUENCE' WHEN 'v' THEN 'VIEW' WHEN 'm' THEN 'MATERIALIZED VIEW'
                             WHEN 'f' THEN 'FOREIGN TABLE' ELSE 'TABLE' END,
            obj.name, {literal(role)});
    END LOOP;

    FOR obj IN
        SELECT p.oid::regprocedure AS name FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
        WHERE p.proowner = admin_oid AND n.nspname <> 'information_schema' AND n.nspname NOT LIKE 'pg\\_%'
          AND NOT EXISTS (SELECT 1 FROM pg_depend e WHERE e.classid = 'pg_proc'::regclass AND e.objid = p.oid AND e.deptype = 'e')
    LOOP
        EXECUTE format('ALTER ROUTINE %s OWNER TO %I', obj.name, {literal(role)});
    END LOOP;

    -- Enums, domains, ranges and standalone composite types (table row types move with the table).
    FOR obj IN
        SELECT t.oid::regtype AS name FROM pg_type t JOIN pg_namespace n ON n.oid = t.typnamespace
        WHERE t.typowner = admin_oid AND n.nspname <> 'information_schema' AND n.nspname NOT LIKE 'pg\\_%'
          AND (t.typtype IN ('e', 'd', 'r')
               OR (t.typtype = 'c' AND (SELECT relkind FROM pg_class WHERE oid = t.typrelid) = 'c'))
          AND NOT EXISTS (SELECT 1 FROM pg_depend e WHERE e.classid = 'pg_type'::regclass AND e.objid = t.oid AND e.deptype = 'e')
    LOOP
        EXECUTE format('ALTER TYPE %s OWNER TO %I', obj.name, {literal(role)});
    END LOOP;
END
$transfer$;
"""
    return f"""\\set ON_ERROR_STOP on
\\set QUIET on
SET client_min_messages = warning;
SELECT format('CREATE ROLE %I LOGIN', {literal(role)})
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = {literal(role)}) \\gexec
-- SUPERUSER / REPLICATION are off by default and only a superuser may name them; doadmin is not one.
ALTER ROLE {r} WITH LOGIN NOCREATEDB NOCREATEROLE CONNECTION LIMIT {connection_limit} PASSWORD {literal(password_verifier)};
-- The admin keeps access to the project database through membership in its owner.
GRANT {r} TO CURRENT_USER WITH INHERIT TRUE, SET TRUE;
ALTER DATABASE {d} OWNER TO {r};
REVOKE ALL ON DATABASE {d} FROM PUBLIC;
\\connect {d}
{transfer}
SELECT 'database ' || current_database() || ' is owned by ' || pg_get_userbyid(datdba)
    || ' (connection limit ' || (SELECT rolconnlimit FROM pg_roles WHERE rolname = {literal(role)}) || ')' AS result
FROM pg_database WHERE datname = current_database();
"""


def remote_psql_command(
    host: str, port: str | int, admin_user: str, admin_database: str,
    *, env: dict[str, str] | None = None, psql_args: list[str] | None = None,
) -> str:
    """Shell command on the server: the admin password is the first line of stdin, the script follows.

    ``env``: more variables of the psql container (not secrets: they are on the command line).
    """
    extra_env = ''.join(f' -e {shlex.quote(f"{key}={value}")}' for key, value in (env or {}).items())
    extra_args = ''.join(' ' + shlex.quote(arg) for arg in (psql_args or []))
    psql = (
        f'docker run --rm -i -e PGPASSWORD -e PGSSLMODE=require{extra_env} {POSTGRES_IMAGE} '
        f'psql -X -h {shlex.quote(host)} -p {shlex.quote(str(port))} '
        f'-U {shlex.quote(admin_user)} -d {shlex.quote(admin_database)}{extra_args}'
    )
    return f'read -r PGPASSWORD && export PGPASSWORD && exec {psql}'


def ensure_database_user(
    ssh_target: str | None,
    connection: dict,
    role: str,
    database: str,
    password: str,
    *,
    connection_limit: int = -1,
    attempts: int = CONNECT_ATTEMPTS,
) -> None:
    """Run the access script on the server as the admin from the cluster's ``connection`` (API)."""
    admin_user = connection.get('user') or ADMIN_USER
    admin_password = connection.get('password')
    if not admin_password:
        raise DatabaseUserError(
            'the DigitalOcean API did not return the admin password of the cluster: '
            'the token needs the database:view_credentials scope'
        )
    from scripts.server import ssh_command
    ssh = ssh_command(ssh_target)
    if subprocess.run([*ssh, 'command -v docker'], capture_output=True).returncode != 0:
        raise DatabaseUserError(
            f'docker is not available on {ssh[-1]}: run `pc initprod` first, then `pc dbuser`'
        )
    command = remote_psql_command(
        connection['host'], connection['port'], admin_user, connection.get('database') or 'defaultdb'
    )
    script = admin_password + '\n' + access_sql(role, database, scram_sha256(password), connection_limit)
    for attempt in range(1, attempts + 1):
        result = subprocess.run([*ssh, command], input=script, text=True, capture_output=True)
        if result.returncode == 0:
            for line in result.stdout.splitlines():
                if 'is owned by' in line:
                    print_status(line.strip())
            return
        error = result.stderr.strip()
        # The firewall rule of a new droplet takes a moment to apply.
        if attempt < attempts and ('timeout' in error.lower() or 'could not connect' in error.lower()
                                   or 'no pg_hba.conf entry' in error.lower()):
            print_status(f'The database is not reachable from the server yet, retrying ({attempt}/{attempts})')
            time.sleep(CONNECT_RETRY_SECONDS)
            continue
        print_error(error)
        raise DatabaseUserError(f'granting the database to {role} failed')


def project_role(configured_user: str, project_name: str, admin_user: str = ADMIN_USER) -> str:
    """DATABASE_USER unless it is empty or the cluster admin (projects set up before own users)."""
    if configured_user and configured_user != admin_user:
        return configured_user
    return project_name


def role_password(role: str, configured_user: str, configured_password: str) -> str:
    """Keep the password of the project's own user; a new role (or a migration from the admin) gets a new one."""
    if role == configured_user and configured_password:
        return configured_password
    return generate_password()


def setup_database_user(ssh_target: str | None = None, cluster: dict | None = None) -> str:
    """Create or update the project's database user and write its credentials into env.prod.

    ``ssh_target`` defaults to the production server (root@PROJECT_DOMAIN); ``initinfra`` passes
    the droplet address because the new DNS record may not resolve yet. Returns the role name.
    """
    import os

    from scripts.constants import project_env
    from scripts.deploy_config import get_deploy_config
    from scripts.do_utils import get_existing_pg_cluster, get_or_create_pg_database
    from scripts.helpers import save_env_option

    if not project_env.do_token:
        raise DatabaseUserError('DO_TOKEN is not set: the cluster admin credentials are read from the DigitalOcean API')
    cluster = cluster or get_existing_pg_cluster(project_env.pg_cluster_name)
    if cluster is None:
        raise DatabaseUserError(f'Postgres cluster {project_env.pg_cluster_name} not found (PG_CLUSTER_NAME)')
    connection = cluster['connection']
    admin_user = connection.get('user') or ADMIN_USER
    configured_user = project_env.pg_username
    role = project_role(configured_user, project_env.project_name, admin_user)
    password = role_password(role, configured_user, os.environ.get('DATABASE_PASSWORD', ''))
    database = project_env.pg_db_name
    get_or_create_pg_database(cluster['id'], database)
    if configured_user == admin_user:
        print_status(f'Moving {database} from the cluster admin {admin_user} to its own user {role}')
    else:
        print_status(f'Database user {role} owns {database}')
    limit = get_deploy_config().database_connection_limit
    ensure_database_user(
        ssh_target, connection, role, database, password,
        connection_limit=limit,
    )
    # Written only after the database accepted them, so env.prod never holds credentials that do not work.
    for key, value in (
        ('DATABASE_NAME', database),
        ('DATABASE_HOST', str(connection['host'])),
        ('DATABASE_PORT', str(connection['port'])),
        ('DATABASE_USER', role),
        ('DATABASE_PASSWORD', password),
    ):
        save_env_option(key, value, create=True)
    return role


def dbuser() -> None:
    """`pc dbuser`: the project's own database user; then `pc deployprod` ships it to the app."""
    try:
        role = setup_database_user()
    except DatabaseUserError as e:
        raise SystemExit(f'dbuser: {e}')
    print_status(f'env.prod uses the database user {role}; run `pc deployprod` to restart the app with it')
