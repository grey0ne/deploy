"""A missing environment/env.dev is created before a dev command, so a fresh checkout runs at once.

- With ``environment/env.dev.example`` in the project: a copy of it (the project knows its settings).
- Without: the defaults of this module, from env.base (PROJECT_NAME, PROJECT_DOMAIN) and
  deploy.json: the dev domain ``dev.<PROJECT_DOMAIN>``, the accounts `pc up` creates in the shared
  dev Postgres / MinIO (dev_shared.py: role, password and database ``<name>``, MinIO user and
  secret ``<name>_minio``, buckets ``<name>-*``) when deploy.json enables them, and for Django a
  random DJANGO_SECRET_KEY with DJANGO_DEBUG.

The file is created readable by the owner only. This module runs before the environment is loaded:
it must not import ``constants`` or ``deploy_config`` (they read the environment on import), so it
reads deploy.json itself with the same defaults (dev services default to on with Django).
"""
import json
import os
import secrets
import shutil

from scripts.env_files import parse_env_file
from scripts.paths import BASE_ENV_FILE, DEV_ENV_FILE, PROJECT_DIR
from scripts.printing import print_status

DEPLOY_JSON = os.path.join(PROJECT_DIR, 'deploy.json')

# Must match scripts/compose/services.py (DEV_POSTGRES_HOST, DEV_MINIO_ENDPOINT).
DEV_POSTGRES_HOST = 'dev-postgres'
DEV_MINIO_ENDPOINT = 'http://dev-minio:9000'


def _enabled(value, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, dict):
        enabled = value.get('enabled', default)
        return enabled if isinstance(enabled, bool) else str(enabled).lower() in ('true', '1', 'yes')
    return default


def _component(data: dict, name: str) -> bool:
    """A component section is on when present, not false/null and not "enabled": false."""
    return data.get(name) not in (None, False) and _enabled(data[name], True)


def default_env_dev(base: dict[str, str], deploy: dict) -> str:
    """The text of a default env.dev for the project of env.base and deploy.json."""
    name = base.get('PROJECT_NAME', '')
    domain = base.get('PROJECT_DOMAIN', '')
    if not name or not domain:
        raise SystemExit(f'{BASE_ENV_FILE} must set PROJECT_NAME and PROJECT_DOMAIN')
    django = _component(deploy, 'django')
    dev = deploy.get('dev', {}) if isinstance(deploy.get('dev'), dict) else {}
    lines = [
        '# Created by dc with the defaults of this project (not committed: edit freely).',
        f'PROJECT_DOMAIN=dev.{domain}',
    ]
    if django:
        lines += ['', f'DJANGO_SECRET_KEY={secrets.token_urlsafe(50)}', 'DJANGO_DEBUG=True']
    if _enabled(dev.get('postgres'), django):
        lines += [
            '',
            '# Shared dev Postgres (pc up creates the role and the database)',
            f'DATABASE_HOST={DEV_POSTGRES_HOST}',
            f'DATABASE_USER={name}',
            f'DATABASE_PASSWORD={name}',
            f'DATABASE_NAME={name}',
            'DATABASE_SSLMODE=disable',
        ]
    # A project with deploy.json s3 gets its buckets and the dev MinIO from the compose file.
    if _enabled(dev.get('minio'), django) and 's3' not in deploy:
        lines += [
            '',
            '# Shared dev MinIO (pc up creates the user, with access to the buckets <name>-*)',
            f'S3_ENDPOINT_URL={DEV_MINIO_ENDPOINT}',
            f'S3_ACCESS_KEY_ID={name}_minio',
            f'S3_SECRET_KEY={name}_minio',
            f'S3_MEDIA_BUCKET={name}-media',
            'S3_SIGNATURE_VERSION=s3v4',
        ]
    return '\n'.join(lines) + '\n'


def ensure_dev_env_file(env_file: str = DEV_ENV_FILE, base_file: str = BASE_ENV_FILE,
                        deploy_json: str = DEPLOY_JSON) -> bool:
    """Create a missing env.dev (see the module doc). True when the file was created."""
    if os.path.exists(env_file):
        return False
    example = env_file + '.example'
    if os.path.isfile(example):
        content = None
    else:
        if not os.path.isfile(base_file):
            return False  # read_environment reports the missing env.base
        try:
            with open(deploy_json, encoding='utf-8') as handle:
                deploy = json.load(handle)
        except (OSError, json.JSONDecodeError):
            deploy = {}
        content = default_env_dev(parse_env_file(base_file), deploy if isinstance(deploy, dict) else {})
    fd = os.open(env_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as out:
        if content is None:
            with open(example, encoding='utf-8') as src:
                shutil.copyfileobj(src, out)
        else:
            out.write(content)
    source = os.path.basename(example) if content is None else 'the defaults of this project'
    print_status(f'Created {env_file} from {source}: check it before the first run')
    return True
