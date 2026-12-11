"""One-off production commands over ssh: database dumps, commands in the app images, logs."""
import os
import re
import shlex
import subprocess
from collections.abc import Sequence
from typing import IO

from scripts.compose.services import POSTGRES_IMAGE
from scripts.constants import get_docker_image_prefix, project_env
from scripts.paths import BACKUP_DIR, DEPLOY_ENV_FILE
from scripts.errors import UsageError
from scripts.printing import print_status, print_warning


def _ssh(command: str, *, stdin: IO[str] | None = None, stdout: IO[str] | None = None) -> None:
    from scripts.server import ssh_command
    subprocess.run([*ssh_command(), command], check=True, stdin=stdin, stdout=stdout)


def _require(key: str) -> str:
    value = os.environ.get(key)
    if not value:
        raise SystemExit(f'{key} is not set in environment/env.prod or {DEPLOY_ENV_FILE}')
    return value


def _psql_container(tool: str, *args: str) -> str:
    """A postgres client container on the server, connected to the production database."""
    return (
        f'docker run --rm -i -e PGPASSWORD={shlex.quote(_require("DATABASE_PASSWORD"))} {POSTGRES_IMAGE} '
        f'{tool} -U {shlex.quote(_require("DATABASE_USER"))} -h {shlex.quote(_require("DATABASE_HOST"))} '
        f'-p {shlex.quote(_require("DATABASE_PORT"))} ' + ' '.join(shlex.quote(a) for a in args)
    )


def dumpprod(_args: list[str]) -> None:
    os.makedirs(BACKUP_DIR, exist_ok=True)
    path = os.path.join(BACKUP_DIR, f'{project_env.project_name}.sql')
    print_status(f'Dumping the production database to {path}')
    with open(path, 'w', encoding='utf-8') as out:
        _ssh(_psql_container('pg_dump', _require('DATABASE_NAME')), stdout=out)


def restoreprod(args: list[str]) -> None:
    if len(args) != 2:
        raise SystemExit('usage: dc restoreprod <database> <dump.sql>')
    database, path = args
    print_status(f'Restoring {path} into the production database {database}')
    with open(path, encoding='utf-8') as dump:
        _ssh(_psql_container('psql', '-d', database), stdin=dump)


def _run_in_image(component: str, command: Sequence[str]) -> None:
    app = project_env.prod_app_path
    _ssh(
        f'docker run --rm -i --env-file={app}/env.base --env-file={app}/env '
        f'{get_docker_image_prefix()}-{component} ' + ' '.join(shlex.quote(c) for c in command)
    )


def _image_output(component: str, command: Sequence[str]) -> tuple[int, str]:
    """_run_in_image with the output captured (stdout and stderr) and the exit status returned."""
    from scripts.server import ssh_command

    app = project_env.prod_app_path
    result = subprocess.run(
        [*ssh_command(), f'docker run --rm --env-file={app}/env.base --env-file={app}/env '
                         f'{get_docker_image_prefix()}-{component} ' + ' '.join(shlex.quote(c) for c in command)],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    return result.returncode, result.stdout


def backend_command(backend: str, args: Sequence[str]) -> list[str]:
    """What a backend's production image runs for `dc execprod <args>`: manage.py (django), the Go
    binary (go), the command itself (fastapi)."""
    if backend == 'django':
        return ['python', 'manage.py', *args]
    if backend == 'go':
        from scripts.compose.go_image import GO_BINARY

        return [GO_BINARY, *args]
    return list(args)


def _choose_backend(args: list[str]) -> tuple[str, list[str]]:
    """The project's only backend, or the one named first when there are several."""
    from scripts.deploy_config import get_deploy_config

    backends = list(get_deploy_config().backends)
    if len(backends) == 1:
        return backends[0], args
    if args and args[0] in backends:
        return args[0], args[1:]
    raise UsageError(f'Several backends ({", ".join(backends)}): dc execprod <backend> <args>')


def execprod(args: list[str]) -> None:
    """A one-off command in the production image of the project's backend: manage.py for Django,
    the binary for Go, the command itself for FastAPI (`dc execprod migrate`)."""
    backend, rest = _choose_backend(args)
    if not rest:
        raise UsageError('usage: dc execprod [<backend>] <args> (dc listprodcommands lists them)')
    _run_in_image(backend, backend_command(backend, rest))


# go_utils before `app help`: the unknown command's error lists them, `unknown command "help" (a, b)`
GO_UNKNOWN_COMMAND_LIST = re.compile(r'unknown command \\?"help\\?" \(([^)]*)\)')


def parse_go_commands(code: int, output: str) -> list[str] | None:
    if code == 0:
        return [line.strip() for line in output.splitlines() if line.strip() and not line.startswith('{')]
    match = GO_UNKNOWN_COMMAND_LIST.search(output)
    return [name.strip() for name in match.group(1).split(',') if name.strip()] if match else None


def parse_django_commands(code: int, output: str) -> list[str] | None:
    """`manage.py help --commands`: one name per line."""
    if code != 0:
        return None
    return [line.strip() for line in output.splitlines() if re.fullmatch(r'[a-z0-9_]+', line.strip())]


def listprodcommands() -> None:
    """The commands `dc execprod` can run in each backend's production image."""
    from scripts.deploy_config import get_deploy_config

    backends = list(get_deploy_config().backends)
    for backend in backends:
        prefix = 'dc execprod' + (f' {backend}' if len(backends) > 1 else '')
        if backend == 'fastapi':
            print_status(f'{backend}: any command of the image ({prefix} <command>); it has no list of its own')
            continue
        if backend == 'django':
            names = parse_django_commands(*_image_output('django', backend_command('django', ['help', '--commands'])))
        else:
            names = parse_go_commands(*_image_output('go', backend_command('go', ['help'])))
        if names is None:
            print_warning(f'{backend}: the production image did not list its commands')
            continue
        print_status(f'{backend} ({prefix} <command>):')
        for name in names:
            print(f'  {name}')


def logsprod(args: list[str]) -> None:
    if len(args) != 1:
        raise SystemExit('usage: dc logsprod <service>')
    name = project_env.project_name
    _ssh(f'docker service logs {name}_{name}-{shlex.quote(args[0])}')
