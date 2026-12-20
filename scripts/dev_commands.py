"""Development commands: docker compose for the project and the shared balancer."""
import os
import subprocess
from collections.abc import Sequence
from typing import IO

from scripts.compose.services import DEV_POSTGRES_HOST, DEV_PROXY_IMAGE, backend_internal_url
from scripts.constants import project_env
from scripts.compose.renderer import render_dev_balancer_compose
from scripts.deploy_config import get_deploy_config
from scripts.dev_balancer import (
    dev_proxy_is_newer, ensure_dev_balancer, generate_dev_certs, running_dev_proxy_image, update_dev_proxy,
)
from scripts.dev_shared import ensure_dev_shared, ensure_test_database, shared_compose, test_database_url
from scripts.errors import UsageError
from scripts.paths import BACKUP_DIR, BASE_ENV_FILE, DEV_ENV_FILE, GENERATED_COMPOSE_DIR, PROJECT_DIR
from scripts.printing import print_status, print_warning

DEV_SUPERUSER_PASSWORD = 'devpass'


def run(args: Sequence[str], *, stdin: IO[str] | None = None, stdout: IO[str] | None = None) -> None:
    """Run a command; a non-zero exit stops `dc` with the same code."""
    subprocess.run(list(args), check=True, stdin=stdin, stdout=stdout)


def dev_compose(*args: str) -> list[str]:
    return [
        'docker', 'compose', '-f', os.path.join(GENERATED_COMPOSE_DIR, 'dev.yml'),
        '--env-file', BASE_ENV_FILE, '--env-file', DEV_ENV_FILE, *args,
    ]


def balancer_compose(*args: str) -> list[str]:
    return ['docker', 'compose', '-f', os.path.join(GENERATED_COMPOSE_DIR, 'dev_balancer.yml'), *args]


def compose(args: list[str]) -> None:
    """The docker compose subcommands of cli.COMPOSE_SUBCOMMANDS (args start with it), dev compose file."""
    run(dev_compose(*args))


UP_SKIP_CERTS = '--skip-certs'


def up(args: list[str]) -> None:
    # Certificates, /etc/hosts and the project's proxy config are created/updated only when
    # missing or outdated (sudo is asked only then; --skip-certs skips certificates and hosts,
    # so `pc up` never needs sudo); a changed config is validated first.
    # The running proxy picks up config and certificate changes without a restart.
    unknown = [arg for arg in args if arg != UP_SKIP_CERTS]
    if unknown:
        raise UsageError(f'pc up: unknown arguments {" ".join(unknown)} (supported: {UP_SKIP_CERTS})')
    ensure_dev_balancer(skip_certs=UP_SKIP_CERTS in args)
    if dev_proxy_is_newer():
        # Shared by every project: a project with an older deploy submodule must not downgrade it.
        print_status(f'The dev balancer runs {running_dev_proxy_image()}, newer than {DEV_PROXY_IMAGE}: kept')
    else:
        # The ports of the projects' nodes may have changed with this project's proxy config.
        render_dev_balancer_compose()
        # --remove-orphans: the nginx container of the previous balancer holds the same ports.
        run(balancer_compose('up', '-d', '--remove-orphans'))
    # Shared Postgres/MinIO with the project's accounts, before the backends connect.
    ensure_dev_shared(get_deploy_config())
    # --remove-orphans: the former per-project postgres/minio containers (their volumes stay).
    # --build: a changed image (a new GO_IMAGE, the dependencies) is rebuilt, from the cache when
    # nothing changed; without it a container stays on its old image (a go.mod needing a newer Go
    # then fails to build).
    run(dev_compose('up', '-d', '--build', '--remove-orphans'))


def rebuild(_args: list[str]) -> None:
    config = get_deploy_config()
    run(dev_compose('down'))
    run(dev_compose('build', *config.dev_components))
    if config.nextjs.enabled:
        run(dev_compose('run', '--rm', '-i', 'nextjs', 'sh', '-c', 'rm -rf node_modules package-lock.json && npm install'))
    run(dev_compose('up', '-d'))


def migrate(args: list[str]) -> None:
    config = get_deploy_config()
    if config.django.enabled:
        run(dev_compose('run', '--rm', 'django', 'python', 'manage.py', 'migrate', *args))
    if config.fastapi.enabled and config.fastapi.migrate_command:
        run(dev_compose('run', '--rm', 'fastapi', 'sh', '-c', config.fastapi.migrate_command))
    if config.go.enabled and config.go.migrate_command:
        # The dev image has no built binary: the migrate command runs against the mounted source
        run(dev_compose('run', '--rm', 'go', 'sh', '-c', dev_go_command(config.go.migrate_command)))


# Test command of each backend in its dev container
TEST_COMMANDS: dict[str, tuple[str, ...]] = {
    'django': ('pytest',),
    'fastapi': ('pytest',),
    'go': ('go', 'test', './...'),
}


def dev_go_command(command: str) -> str:
    """A production command (``app migrate``) in the dev container: ``app`` is ``go run <main>``."""
    from scripts.compose.go_image import GO_BINARY

    main = get_deploy_config().go.main
    words = command.split(maxsplit=1)
    if words and words[0] in ('app', GO_BINARY):
        return f'go run {main}' + (f' {words[1]}' if len(words) > 1 else '')
    return command


# ── Fixtures ──────────────────────────────────────────────────────────────────
# Dev data from backend-independent JSON files in <project>/fixtures, loaded by the backends'
# own command: go_utils `fixtures.Command` (`app load_fixtures`), django_utils
# `manage.py load_fixtures`. Same format and SQL in both (see README: Fixtures).

FIXTURES_DIR = os.path.join(PROJECT_DIR, 'fixtures')
FIXTURES_MOUNT = '/fixtures'
# The loaders write only with this set: never in production.
FIXTURES_ENV = 'FIXTURES_DEV=1'
# go_utils app.Main's exit status for an unknown command (app.ExitUnknownCommand)
GO_UNKNOWN_COMMAND = 2

FIXTURES_HOWTO = {
    'go': 'register "load_fixtures": fixtures.Command(openPool) (github.com/grey0ne/go_utils/fixtures) in app.Main',
    'django': "add 'django_utils' to INSTALLED_APPS (django_utils with management/commands/load_fixtures.py)",
    'fastapi': 'FastAPI has no fixture loader yet',
}


def fixture_paths(args: list[str]) -> list[str]:
    """The files to load as the containers see them: all of fixtures/ or the named ones."""
    if not os.path.isdir(FIXTURES_DIR):
        raise UsageError(f'No fixtures directory: put the dev data into {FIXTURES_DIR}/*.json')
    if not args:
        if not any(name.endswith('.json') for name in os.listdir(FIXTURES_DIR)):
            raise UsageError(f'No fixture files (*.json) in {FIXTURES_DIR}')
        return [FIXTURES_MOUNT]
    paths = []
    for arg in args:
        name = os.path.relpath(os.path.abspath(arg), FIXTURES_DIR) if os.path.isabs(arg) or arg.startswith('fixtures/') else arg
        if name.startswith('..') or not os.path.isfile(os.path.join(FIXTURES_DIR, name)):
            raise UsageError(f'{arg}: not a file in {FIXTURES_DIR}')
        paths.append(f'{FIXTURES_MOUNT}/{name}')
    return paths


def _fixtures_run(backend: str, *command: str) -> list[str]:
    return dev_compose('run', '--rm', '-e', FIXTURES_ENV, '-v', f'{FIXTURES_DIR}:{FIXTURES_MOUNT}:ro', backend, *command)


def _run_captured(args: list[str]) -> tuple[int, str]:
    """Run, show the output and return it (to tell a missing command from a failure)."""
    result = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    print(result.stdout, end='')
    return result.returncode, result.stdout


def _load_fixtures_go(paths: list[str]) -> bool:
    main = get_deploy_config().go.main
    # A built binary keeps the exit status (go run turns every failure into 1).
    code, output = _run_captured(_fixtures_run('go', 'sh', '-c', f'go build -o /tmp/app {main} && /tmp/app load_fixtures {" ".join(paths)}'))
    # Before go_utils' ExitUnknownCommand an unknown command exited with 1.
    if code == GO_UNKNOWN_COMMAND or (code != 0 and 'unknown command' in output and 'load_fixtures' in output):
        return False
    if code != 0:
        raise subprocess.CalledProcessError(code, 'app load_fixtures')
    return True


def _load_fixtures_django(paths: list[str]) -> bool:
    probe = subprocess.run(dev_compose('run', '--rm', 'django', 'python', 'manage.py', 'help', 'load_fixtures'),
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if probe.returncode != 0:
        return False
    run(_fixtures_run('django', 'python', 'manage.py', 'load_fixtures', *paths))
    return True


def load_fixtures(args: list[str]) -> None:
    """`pc load_fixtures [file.json ...]`: fixtures/ (or the named files) through every backend
    that implements loading; says so for the ones that do not."""
    paths = fixture_paths(args)
    loaders = {'go': _load_fixtures_go, 'django': _load_fixtures_django}
    missing = []
    loaded = False
    for backend in get_deploy_config().backends:
        print_status(f'Loading fixtures with {backend}')
        loader = loaders.get(backend)
        if loader is not None and loader(paths):
            loaded = True
        else:
            missing.append(backend)
    hints = '; '.join(f'{backend}: {FIXTURES_HOWTO[backend]}' for backend in missing)
    if not loaded:
        raise UsageError(f'Loading fixtures is not implemented in this project ({hints})')
    if missing:
        print_warning(f'Fixtures not loaded by {", ".join(missing)}: not implemented ({hints})')


def test_command(backend: str, args: Sequence[str]) -> tuple[str, ...]:
    """The backend's test command; arguments replace Go's default `./...` (packages, -run, -v)."""
    if args and backend == 'go':
        return ('go', 'test', *args)
    return (*TEST_COMMANDS[backend], *args)


def test(args: list[str]) -> None:
    """The tests of every backend in its dev container, against the project's own test database
    `<name>_test` in the shared dev Postgres (TEST_DATABASE_URL), never its dev data."""
    config = get_deploy_config()
    env: list[str] = []
    if config.postgres_enabled:
        ensure_dev_shared(config)  # the test database of a project provisioned before it existed
        env = ['-e', f'TEST_DATABASE_URL={test_database_url(project_env.project_name)}']
    for backend in config.backends:
        # A developer's go.work names sibling checkouts the container does not mount (never committed)
        workspace = ['-e', 'GOWORK=off'] if backend == 'go' else []
        run(dev_compose('run', '--rm', *env, *workspace, backend, *test_command(backend, args)))


def testdb() -> None:
    """TEST_DATABASE_URL for tests on the host: `TEST_DATABASE_URL=$(pc testdb) go -C go_backend test ./...`."""
    if not get_deploy_config().postgres_enabled:
        raise UsageError('deploy.json dev.postgres is off: the project has no dev Postgres')
    print(ensure_test_database())


def go(args: list[str]) -> None:
    """``app <args>`` of the Go backend in the dev container (``go run <main> <args>``)."""
    run(dev_compose('run', '--rm', 'go', 'go', 'run', get_deploy_config().go.main, *args))


def shell(args: list[str]) -> None:
    if len(args) != 1:
        raise SystemExit('usage: pc sh <service>')
    run(dev_compose('exec', args[0], 'bash'))


def django(args: list[str]) -> None:
    run(dev_compose('run', '--rm', 'django', 'python', 'manage.py', *args))


def format_code(_args: list[str]) -> None:
    run(dev_compose('run', '--rm', 'django', 'sh', '-c', 'isort . && black .'))


def devsuperuser(args: list[str]) -> None:
    if len(args) != 1:
        raise SystemExit('usage: pc devsuperuser <username>')
    username = args[0]
    run(dev_compose(
        'run', '--rm', '-e', f'DJANGO_SUPERUSER_PASSWORD={DEV_SUPERUSER_PASSWORD}', 'django',
        'python', 'manage.py', 'createsuperuser', '--noinput',
        '--username', username, '--email', f'{username}@{username}.com',
    ))


def generatetypes(_args: list[str]) -> None:
    backend = get_deploy_config().nextjs.backend
    assert backend is not None
    url = f'{backend_internal_url(backend)}/api/openapi.json'
    run(dev_compose('exec', 'nextjs', 'npx', '-y', 'openapi-typescript', url, '--output', 'api/apiTypes.ts'))


def proxy(args: list[str]) -> None:
    run(balancer_compose(*args))


def shared(args: list[str]) -> None:
    """docker compose of the shared dev Postgres and MinIO (`pc shared logs postgres`)."""
    run(shared_compose(*args))


def updateproxy(_args: list[str]) -> None:
    update_dev_proxy()


def gencerts(_args: list[str]) -> None:
    generate_dev_certs()


def tmux(_args: list[str]) -> None:
    """tmux session with the logs of the balancer and of every component."""
    session = f'{project_env.project_name}dev'
    window = f'{session}:1'
    subprocess.run(['tmux', 'kill-session', '-t', session], stderr=subprocess.DEVNULL)
    run(['tmux', 'new-session', '-d', '-s', session])
    run(['tmux', 'new-window', '-t', window, '-n', 'Server'])
    run(['tmux', 'kill-window', '-t', f'{session}:0'])
    run(['tmux', 'send-keys', '-t', window, 'pc proxy logs proxy -f', 'C-m'])
    for component in get_deploy_config().dev_components:
        run(['tmux', 'split-window', '-v', '-t', window])
        run(['tmux', 'send-keys', '-t', window, f'pc logs {component} -f', 'C-m'])
    run(['tmux', 'select-layout', '-t', window, 'tiled'])
    run(['tmux', 'attach', '-t', session])


def _database(key: str) -> str:
    value = os.environ.get(key)
    if not value:
        raise SystemExit(f'{key} is not set in the environment files')
    return value


def dumpdev(_args: list[str]) -> None:
    os.makedirs(BACKUP_DIR, exist_ok=True)
    path = os.path.join(BACKUP_DIR, f'{project_env.project_name}dev.sql')
    print_status(f'Dumping the dev database to {path}')
    with open(path, 'w', encoding='utf-8') as out:
        name = project_env.project_name
        run(['docker', 'exec', '-e', f'PGPASSWORD={name}', DEV_POSTGRES_HOST, 'pg_dump', f'--username={name}', name], stdout=out)


def restoredev(_args: list[str]) -> None:
    path = os.path.join(BACKUP_DIR, f'{project_env.project_name}dev.sql')
    print_status(f'Restoring the dev database from {path}')
    with open(path, encoding='utf-8') as dump:
        run(
            [
                'docker', 'exec', '-i', '-e', f'PGPASSWORD={_database("DATABASE_PASSWORD")}', DEV_POSTGRES_HOST,
                'psql', '-U', _database('DATABASE_USER'), '-h', 'localhost', _database('DATABASE_NAME'),
            ],
            stdin=dump,
        )

