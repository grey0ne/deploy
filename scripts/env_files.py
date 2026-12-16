"""Environment files of the project, loaded once per `dc` run.

dev:  environment/env.base, environment/env.dev, .env (optional)
prod: ~/environment/env.deploy (optional), environment/env.base, environment/env.prod, .env (optional)

env.deploy holds the credentials of the deploy machine shared by every project (DEPLOY_KEYS:
registry, Sentry release token, DigitalOcean token, Grey ID admin API token). It is outside the
project and never copied to the server, while env.prod is the runtime environment of the
production containers.

Later files override earlier ones; variables already set in the shell are overridden too (as
`source` did). The syntax is the shell subset the files use: comments, blank lines, optional
`export`, KEY=value with '…' (literal) or "…" / unquoted values, where $NAME and ${NAME} are
expanded. "~" is not expanded here (constants.py expands the path settings).
"""
import os
import re
import shutil
from collections.abc import Mapping
from typing import Literal

from scripts.paths import BASE_ENV_FILE, DEPLOY_ENV_FILE, DEV_ENV_FILE, LOCAL_ENV_FILE, PROD_ENV_FILE, REMOTE_ENV_FILE
from scripts.printing import print_status, print_warning

# remote: env.base + env.remote, the program of deploy.json "remote" (pc deployremote) without env.prod.
EnvKind = Literal['dev', 'prod', 'remote']

# Deploy credentials: read from DEPLOY_ENV_FILE; in env.prod they would reach the containers.
DEPLOY_KEYS: tuple[str, ...] = ('REGISTRY_USERNAME', 'REGISTRY_PASSWORD', 'SENTRY_RELEASE_TOKEN', 'DO_TOKEN', 'GREYID_ADMIN_TOKEN')

_KEY = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*$')
_REFERENCE = re.compile(r'\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))')


class EnvFileError(Exception):
    """An env file is missing or cannot be parsed."""


def _expand(value: str, defined: Mapping[str, str]) -> str:
    return _REFERENCE.sub(lambda m: defined.get(m.group(1) or m.group(2), ''), value)


def _parse_value(raw: str, defined: Mapping[str, str], where: str) -> str:
    if raw.startswith("'"):
        end = raw.find("'", 1)
        if end == -1:
            raise EnvFileError(f'{where}: unterminated single quote')
        return raw[1:end]
    if raw.startswith('"'):
        chars: list[str] = []
        i = 1
        while i < len(raw):
            char = raw[i]
            if char == '\\' and i + 1 < len(raw) and raw[i + 1] in '"\\$`':
                chars.append(raw[i + 1])
                i += 2
                continue
            if char == '"':
                return _expand(''.join(chars), defined)
            chars.append(char)
            i += 1
        raise EnvFileError(f'{where}: unterminated double quote')
    # Unquoted: a " #" starts a comment.
    value = re.split(r'\s+#', raw, maxsplit=1)[0].strip()
    return _expand(value, defined)


def parse_env_file(path: str, defined: Mapping[str, str] | None = None) -> dict[str, str]:
    """Variables of one file; ``defined`` resolves references to earlier variables."""
    known = dict(defined or {})
    values: dict[str, str] = {}
    with open(path, encoding='utf-8') as f:
        for number, line in enumerate(f, start=1):
            text = line.strip()
            if not text or text.startswith('#'):
                continue
            if text.startswith('export '):
                text = text[len('export '):].lstrip()
            key, sep, raw = text.partition('=')
            where = f'{path}:{number}'
            if not sep or not _KEY.match(key):
                raise EnvFileError(f'{where}: expected KEY=value, got {text[:60]!r}')
            value = _parse_value(raw.strip(), known, where)
            values[key] = value
            known[key] = value
    return values


def env_files(kind: EnvKind) -> list[str]:
    """Required files of the ``kind`` environment (optional ones are added by ``read_environment``)."""
    return [BASE_ENV_FILE, {'dev': DEV_ENV_FILE, 'prod': PROD_ENV_FILE, 'remote': REMOTE_ENV_FILE}[kind]]


def _warn_deploy_keys(path: str, values: Mapping[str, str]) -> None:
    misplaced = [key for key in DEPLOY_KEYS if values.get(key)]
    if misplaced:
        print_warning(
            f'{", ".join(misplaced)} in {path}: env.prod is copied to the server and passed to the containers. '
            f'Move deploy credentials to {DEPLOY_ENV_FILE}.'
        )


def read_environment(kind: EnvKind, base: Mapping[str, str]) -> dict[str, str]:
    """Variables of the ``kind`` environment layered over ``base`` (the process environment)."""
    paths = env_files(kind)
    for path in paths:
        if not os.path.isfile(path):
            example = f' (a copy of {os.path.basename(path)}.example to fill in)' if os.path.isfile(path + '.example') else ''
            raise EnvFileError(f'{path} is required for {kind} commands but was not found{example}')
    if kind == 'prod' and os.path.isfile(DEPLOY_ENV_FILE):
        paths.insert(0, DEPLOY_ENV_FILE)
    if os.path.isfile(LOCAL_ENV_FILE):
        paths.append(LOCAL_ENV_FILE)
    values: dict[str, str] = {}
    for path in paths:
        file_values = parse_env_file(path, {**base, **values})
        if path == PROD_ENV_FILE:
            _warn_deploy_keys(path, file_values)
        values.update(file_values)
    return values


def ensure_prod_env_file() -> bool:
    """Create a missing env.prod as a copy of env.prod.example (an empty file without one), readable
    by the owner only: it gets the production secrets. True when the file was created."""
    if os.path.exists(PROD_ENV_FILE):
        return False
    example = PROD_ENV_FILE + '.example'
    fd = os.open(PROD_ENV_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'wb') as out:
        if os.path.isfile(example):
            with open(example, 'rb') as src:
                shutil.copyfileobj(src, out)
    if os.path.isfile(example):
        print_status(f'Created {PROD_ENV_FILE} from {os.path.basename(example)}')
    else:
        print_warning(f'Created an empty {PROD_ENV_FILE} (no {os.path.basename(example)} in the project)')
    return True


def load_environment(kind: EnvKind) -> None:
    """Load the ``kind`` environment into ``os.environ`` (subprocesses inherit it). DEPLOY_ENV names
    it: deploy.json components limited to some ``environments`` follow it."""
    os.environ.update(read_environment(kind, os.environ))
    # the remote program belongs to production: deploy.json sections limited to prod stay on
    os.environ['DEPLOY_ENV'] = 'prod' if kind == 'remote' else kind
