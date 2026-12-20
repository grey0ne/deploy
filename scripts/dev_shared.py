"""Shared dev Postgres and MinIO: one container each for every project (like the balancer).

`pc up` starts the ones the project needs (deploy.json `dev.postgres` / `dev.minio`) and provisions
the project's own account, idempotently, as the superuser:

- Postgres: the role `<name>` (password `<name>`) and the databases it owns: `<name>` (the dev data)
  and `<name>_test` (the tests': `pc test` passes it as TEST_DATABASE_URL; on the host it is
  `test_database_url(name, host=True)`, the container's port published on 127.0.0.1);
- MinIO: the user `<name>_minio` (secret `<name>_minio`) with a policy over the buckets `<name>-*`,
  and the buckets of deploy.json `s3` (and those env.dev still names, `S3_*_BUCKET=<name>-…`), like
  `pc spaces` in production.

The accounts keep the names and passwords of the former per-project containers, so env.dev changes
only the hosts: `pc up` rewrites `DATABASE_HOST=<name>-postgres` and
`S3_ENDPOINT_URL=http://<name>-minio:9000` in env.dev to the shared containers.
"""
import json
import os
import re
import subprocess
import sys
import time

from scripts.compose.services import (
    DEV_MINIO_ENDPOINT,
    DEV_POSTGRES_SUPERPASSWORD,
    DEV_MINIO_HOST,
    DEV_MINIO_ROOT_PASSWORD,
    DEV_MINIO_ROOT_USER,
    DEV_POSTGRES_HOST,
    DEV_POSTGRES_HOST_PORT,
    DEV_POSTGRES_SUPERUSER,
)
from scripts.constants import project_env
from scripts.deploy_config import DeployConfig
from scripts.helpers import save_env_option
from scripts.paths import DEV_ENV_FILE, GENERATED_COMPOSE_DIR
from scripts.printing import print_status

READY_TIMEOUT_SECONDS = 60
# The mc alias of the shared MinIO inside its own container
MC_ALIAS = 'devshared'


def shared_compose(*args: str) -> list[str]:
    return ['docker', 'compose', '-f', os.path.join(GENERATED_COMPOSE_DIR, 'dev_shared.yml'), *args]


def _run(args: list[str], stdin: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(args, input=stdin, text=True, capture_output=True)


def _check(args: list[str], stdin: str | None = None) -> str:
    result = _run(args, stdin)
    if result.returncode != 0:
        raise SystemExit(f'{" ".join(args[:4])}…: {result.stderr.strip() or result.stdout.strip()}')
    return result.stdout


def _wait(what: str, probe: list[str]) -> None:
    deadline = time.monotonic() + READY_TIMEOUT_SECONDS
    while _run(probe).returncode != 0:
        if time.monotonic() > deadline:
            raise SystemExit(f'{what} is not ready after {READY_TIMEOUT_SECONDS}s: docker logs {what}')
        time.sleep(1)


def quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def quote_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def test_database(name: str) -> str:
    """The database of the project's tests, apart from its dev data."""
    return f'{name}_test'


def test_database_url(name: str, host: bool = False) -> str:
    """TEST_DATABASE_URL of the project: from its dev containers, or from the host (host=True)."""
    address = f'localhost:{DEV_POSTGRES_HOST_PORT}' if host else f'{DEV_POSTGRES_HOST}:5432'
    return f'postgres://{name}:{name}@{address}/{test_database(name)}?sslmode=disable'


def postgres_provision_sql(name: str) -> str:
    """The project's role and its databases (dev data, tests), created only when missing (psql: \\gexec)."""
    role, password = quote_ident(name), quote_literal(name)
    sql = (
        f"SELECT 'CREATE ROLE {role} LOGIN PASSWORD ' || {quote_literal(password)}\n"
        f"WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = {quote_literal(name)}) \\gexec\n"
    )
    for database in (name, test_database(name)):
        sql += (
            f"SELECT {quote_literal(f'CREATE DATABASE {quote_ident(database)} OWNER {role}')}\n"
            f"WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = {quote_literal(database)}) \\gexec\n"
        )
    return sql


def ensure_postgres_account(name: str) -> None:
    # Over TCP: on the first start the image runs a temporary socket-only server for its init.
    _wait(DEV_POSTGRES_HOST, ['docker', 'exec', DEV_POSTGRES_HOST, 'pg_isready', '-h', 'localhost', '-U', DEV_POSTGRES_SUPERUSER])
    _check(
        ['docker', 'exec', '-i', '-e', f'PGPASSWORD={DEV_POSTGRES_SUPERPASSWORD}', DEV_POSTGRES_HOST, 'psql',
         '-v', 'ON_ERROR_STOP=1', '-q', '-h', 'localhost', '-U', DEV_POSTGRES_SUPERUSER, '-d', 'postgres'],
        postgres_provision_sql(name),
    )


def minio_policy(name: str) -> dict:
    """Everything on the project's own buckets `<name>-*`, nothing on the others'."""
    return {
        'Version': '2012-10-17',
        'Statement': [
            {'Effect': 'Allow', 'Action': ['s3:*'],
             'Resource': [f'arn:aws:s3:::{name}-*', f'arn:aws:s3:::{name}-*/*']},
            {'Effect': 'Allow', 'Action': ['s3:ListAllMyBuckets', 's3:GetBucketLocation'], 'Resource': ['arn:aws:s3:::*']},
        ],
    }


def minio_access_key(name: str) -> str:
    return f'{name}_minio'


def _mc(*args: str, stdin: str | None = None) -> str:
    return _check(['docker', 'exec', '-i', DEV_MINIO_HOST, 'mc', *args], stdin)


def ensure_minio_account(name: str, config: DeployConfig | None = None) -> None:
    alias = ['alias', 'set', MC_ALIAS, 'http://localhost:9000', DEV_MINIO_ROOT_USER, DEV_MINIO_ROOT_PASSWORD]
    _wait(DEV_MINIO_HOST, ['docker', 'exec', DEV_MINIO_HOST, 'mc', *alias])
    policy, key = f'{name}-buckets', minio_access_key(name)
    path = f'/tmp/{policy}.json'
    _check(['docker', 'exec', '-i', DEV_MINIO_HOST, 'sh', '-c', f'cat > {path}'], json.dumps(minio_policy(name)))
    _mc('admin', 'policy', 'create', MC_ALIAS, policy, path)  # creates or replaces
    _mc('admin', 'user', 'add', MC_ALIAS, key, key)  # creates or resets the secret
    info = json.loads(_mc('admin', 'user', 'info', MC_ALIAS, key, '--json'))
    if policy not in (info.get('policyName') or '').split(','):
        _mc('admin', 'policy', 'attach', MC_ALIAS, policy, '--user', key)
    for bucket in dev_buckets(name, config=config):
        _mc('mb', '--ignore-existing', f'{MC_ALIAS}/{bucket}')


BUCKET_VARIABLE = re.compile(r'^S3_[A-Z0-9_]*BUCKET$')


def dev_buckets(name: str, env_file: str = DEV_ENV_FILE, config: DeployConfig | None = None) -> list[str]:
    """The project's dev buckets: deploy.json ``s3.buckets``, then the ones env.dev still names
    (`S3_*_BUCKET` values) that belong to the project (`<name>-…`)."""
    buckets = [b.dev_bucket for b in config.s3_buckets] if config else []
    if not os.path.exists(env_file):
        return buckets
    with open(env_file, encoding='utf-8') as f:
        for line in f:
            key, sep, value = line.strip().removeprefix('export ').partition('=')
            value = value.strip().strip('"\'')
            if sep and BUCKET_VARIABLE.match(key.strip()) and value.startswith(f'{name}-') and value not in buckets:
                buckets.append(value)
    return buckets


def _read_env_value(path: str, key: str) -> str | None:
    if not os.path.exists(path):
        return None
    value = None
    with open(path, encoding='utf-8') as f:
        for line in f:
            stripped = line.strip().removeprefix('export ').strip()
            if stripped.startswith(f'{key}='):
                value = stripped.split('=', 1)[1].strip().strip('"\'')
    return value


def env_dev_updates(name: str, env_file: str = DEV_ENV_FILE) -> dict[str, str]:
    """env.dev values that still point at the former per-project containers, with their new values."""
    updates = {}
    if _read_env_value(env_file, 'DATABASE_HOST') == f'{name}-postgres':
        updates['DATABASE_HOST'] = DEV_POSTGRES_HOST
    if _read_env_value(env_file, 'S3_ENDPOINT_URL') == f'http://{name}-minio:9000':
        updates['S3_ENDPOINT_URL'] = DEV_MINIO_ENDPOINT
    return updates


def migrate_env_dev(name: str) -> None:
    for key, value in env_dev_updates(name).items():
        print_status(f'env.dev: {key}={value} (the shared dev container)')
        save_env_option(key, value, DEV_ENV_FILE)


def ensure_test_database() -> str:
    """Starts the shared dev Postgres and provisions the project (with its test database) like
    `pc up`; returns TEST_DATABASE_URL for tests run on the host. Writes only the URL to stdout."""
    from scripts.compose.renderer import render_dev_shared_compose

    render_dev_shared_compose()
    subprocess.run(shared_compose('up', '-d', 'postgres'), check=True, stdout=sys.stderr)
    name = project_env.project_name
    ensure_postgres_account(name)
    return test_database_url(name, host=True)


def ensure_dev_shared(config: DeployConfig) -> None:
    services = [service for service, enabled in (('postgres', config.postgres_enabled), ('minio', config.minio_enabled)) if enabled]
    if not services:
        return
    name = project_env.project_name
    subprocess.run(shared_compose('up', '-d', *services), check=True)
    if config.postgres_enabled:
        ensure_postgres_account(name)
    if config.minio_enabled:
        ensure_minio_account(name, config)
    migrate_env_dev(name)
