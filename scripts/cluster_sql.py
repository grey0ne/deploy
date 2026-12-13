"""Read-only SQL in the shared production cluster as its admin: `pc sqlprod`, `pc dbconnections`.

For inspecting the cluster as a whole (every role's connections, locks, sizes, slow queries), which
the project's own role cannot see. The admin credentials are read from the DigitalOcean API on every
run and never stored; psql runs in a postgres container on the server (the cluster firewall admits
only the droplets) with the password on stdin, like `pc dbuser`.

Every session is read only (``default_transaction_read_only``) with a statement timeout. That is a
guard against mistakes, not a security boundary: the admin may turn it off. Changes go through
migrations or `pc dbuser`, never through these commands.
"""
import os
import subprocess
import sys

from scripts.db_user import ADMIN_USER, remote_psql_command
from scripts.errors import UsageError

STATEMENT_TIMEOUT = '30s'
READ_ONLY_OPTIONS = (
    f'-c default_transaction_read_only=on -c statement_timeout={STATEMENT_TIMEOUT} '
    '-c idle_in_transaction_session_timeout=60s'
)
USAGE = 'pc sqlprod [--db <database>] [--csv] ["<SQL>"]  (or the SQL on stdin)'

# max_connections minus the slots Postgres keeps for superusers and DigitalOcean's own agents
# (_dodb, the monitors) is what the projects share.
CONNECTIONS_SQL = r"""
\echo '== Cluster'
SELECT current_setting('max_connections')::int AS max_connections,
       current_setting('superuser_reserved_connections')::int AS superuser_reserved,
       count(*) FILTER (WHERE backend_type = 'client backend') AS client_connections,
       count(*) FILTER (WHERE backend_type = 'client backend' AND state = 'active') AS active,
       count(*) FILTER (WHERE backend_type = 'client backend' AND state LIKE 'idle in transaction%') AS idle_in_transaction
FROM pg_stat_activity;

\echo '== Roles: connections now and CONNECTION LIMIT (-1: none)'
SELECT r.rolname AS role, coalesce(a.connections, 0) AS connections, coalesce(a.active, 0) AS active,
       r.rolconnlimit AS connection_limit, a.applications
FROM pg_roles r
LEFT JOIN (
    SELECT usename, count(*) AS connections, count(*) FILTER (WHERE state = 'active') AS active,
           string_agg(DISTINCT nullif(application_name, ''), ', ') AS applications
    FROM pg_stat_activity WHERE backend_type = 'client backend' GROUP BY usename
) a ON a.usename = r.rolname
WHERE r.rolcanlogin AND (a.connections IS NOT NULL OR r.rolname NOT LIKE '\_%')
ORDER BY connections DESC, role;

\echo '== Connections older than a minute in a transaction or a query'
SELECT pid, usename AS role, datname AS database, application_name, state,
       date_trunc('second', now() - xact_start) AS transaction_age,
       date_trunc('second', now() - state_change) AS in_state,
       wait_event_type, wait_event, left(regexp_replace(query, '\s+', ' ', 'g'), 160) AS query
FROM pg_stat_activity
WHERE backend_type = 'client backend' AND pid <> pg_backend_pid()
  AND (state = 'active' OR state LIKE 'idle in transaction%')
  AND now() - coalesce(xact_start, query_start) > interval '1 minute'
ORDER BY xact_start NULLS LAST;
"""


def parse_args(args: list[str]) -> tuple[str | None, bool, str | None]:
    """(database, csv, sql): SQL is the remaining arguments joined, None when they are absent."""
    database: str | None = None
    csv = False
    rest: list[str] = []
    items = iter(args)
    for item in items:
        if item in ('-h', '--help'):
            raise UsageError(USAGE)
        if item == '--csv':
            csv = True
        elif item == '--db':
            database = next(items, None)
            if not database:
                raise UsageError(f'--db needs a database name\n{USAGE}')
        elif item.startswith('--db='):
            database = item.removeprefix('--db=')
        else:
            rest.append(item)
    return database, csv, (' '.join(rest) if rest else None)


def admin_connection() -> dict:
    """The cluster's admin connection from the DigitalOcean API (PG_CLUSTER_NAME, DO_TOKEN)."""
    from scripts.constants import project_env
    from scripts.do_utils import get_existing_pg_cluster
    if not project_env.do_token:
        raise SystemExit('DO_TOKEN is not set: the cluster admin credentials are read from the DigitalOcean API')
    cluster = get_existing_pg_cluster(project_env.pg_cluster_name)
    if cluster is None:
        raise SystemExit(f'Postgres cluster {project_env.pg_cluster_name} not found (PG_CLUSTER_NAME)')
    connection = dict(cluster['connection'])
    if not connection.get('password'):
        raise SystemExit('the DigitalOcean API did not return the admin password of the cluster: '
                         'the token needs the database:view_credentials scope')
    connection['cluster_id'] = cluster['id']
    return connection


def run_sql(sql: str, *, database: str | None = None, csv: bool = False,
            connection: dict | None = None, ssh_target: str | None = None) -> int:
    """Run the psql script read only as the admin; its output goes to ours. Returns psql's exit code."""
    from scripts.server import ssh_command
    connection = connection or admin_connection()
    database = database or os.environ.get('DATABASE_NAME') or connection.get('database') or 'defaultdb'
    psql_args = ['-v', 'ON_ERROR_STOP=1', '-P', 'pager=off']
    if csv:
        psql_args.append('--csv')
    command = remote_psql_command(
        connection['host'], connection['port'], connection.get('user') or ADMIN_USER, database,
        env={'PGOPTIONS': READ_ONLY_OPTIONS, 'PGAPPNAME': 'pc-sqlprod'}, psql_args=psql_args,
    )
    script = connection['password'] + '\n' + sql.rstrip().rstrip(';') + ';\n'
    result = subprocess.run([*ssh_command(ssh_target), command], input=script, text=True)
    return result.returncode


def read_sql(sql: str | None) -> str:
    if sql is not None:
        return sql
    if sys.stdin.isatty():
        raise UsageError(f'no SQL: pass it as an argument or on stdin\n{USAGE}')
    text = sys.stdin.read()
    if not text.strip():
        raise UsageError(f'the SQL on stdin is empty\n{USAGE}')
    return text


def sqlprod(args: list[str]) -> None:
    """`pc sqlprod`: read-only SQL as the cluster admin in the project's database (or --db)."""
    database, csv, sql = parse_args(args)
    code = run_sql(read_sql(sql), database=database, csv=csv)
    if code:
        raise SystemExit(code)


def connection_pools(cluster_id: str) -> list[dict]:
    from scripts.do_utils import DO_API_DOMAIN, do_get_request
    return do_get_request(f'{DO_API_DOMAIN}/v2/databases/{cluster_id}/pools').get('pools') or []


def dbconnections(args: list[str]) -> None:
    """`pc dbconnections`: who holds the cluster's connection slots, against the limits."""
    database, csv, sql = parse_args(args)
    if sql is not None:
        raise UsageError('pc dbconnections [--csv]: takes no SQL (use pc sqlprod)')
    connection = admin_connection()
    code = run_sql(CONNECTIONS_SQL, database=database, csv=csv, connection=connection)
    pools = connection_pools(connection['cluster_id'])
    print('== DigitalOcean connection pools (PgBouncer)')
    if not pools:
        print('none')
    for pool in pools:
        print(f"{pool.get('name')}: {pool.get('mode')} mode, size {pool.get('size')}, "
              f"database {pool.get('db')}, user {pool.get('user') or '(the client\'s)'}")
    if code:
        raise SystemExit(code)
