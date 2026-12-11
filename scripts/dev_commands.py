"""Development commands: docker compose for the project and the shared balancer."""
import os
import subprocess
from collections.abc import Sequence
from typing import IO

from scripts.compose.services import DEV_POSTGRES_HOST, DEV_PROXY_IMAGE, backend_internal_url
from scripts.constants import project_env
from scripts.deploy_config import get_deploy_config
from scripts.dev_balancer import (
    dev_proxy_is_newer, ensure_dev_balancer, generate_dev_certs, running_dev_proxy_image, update_dev_proxy,
)
from scripts.dev_shared import ensure_dev_shared, shared_compose
from scripts.errors import UsageError
from scripts.paths import BACKUP_DIR, BASE_ENV_FILE, DEV_ENV_FILE, GENERATED_COMPOSE_DIR
from scripts.printing import print_status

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
    """Anything that is not a `dc` command goes to docker compose with the dev compose file."""
    run(dev_compose(*args))


UP_SKIP_CERTS = '--skip-certs'


def up(args: list[str]) -> None:
    # Certificates, /etc/hosts and the project's proxy config are created/updated only when
    # missing or outdated (sudo is asked only then; --skip-certs skips certificates and hosts,
    # so `dc up` never needs sudo); a changed config is validated first.
    # The running proxy picks up config and certificate changes without a restart.
    unknown = [arg for arg in args if arg != UP_SKIP_CERTS]
    if unknown:
        raise UsageError(f'dc up: unknown arguments {" ".join(unknown)} (supported: {UP_SKIP_CERTS})')
    ensure_dev_balancer(skip_certs=UP_SKIP_CERTS in args)
    if dev_proxy_is_newer():
        # Shared by every project: a project with an older deploy submodule must not downgrade it.
        print_status(f'The dev balancer runs {running_dev_proxy_image()}, newer than {DEV_PROXY_IMAGE}: kept')
    else:
        # --remove-orphans: the nginx container of the previous balancer holds the same ports.
        run(balancer_compose('up', '-d', '--remove-orphans'))
    # Shared Postgres/MinIO with the project's accounts, before the backends connect.
    ensure_dev_shared(get_deploy_config())
    # --remove-orphans: the former per-project postgres/minio containers (their volumes stay).
    run(dev_compose('up', '-d', '--remove-orphans'))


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


def test(_args: list[str]) -> None:
    config = get_deploy_config()
    for backend in config.backends:
        run(dev_compose('run', '--rm', backend, *TEST_COMMANDS[backend]))


def go(args: list[str]) -> None:
    """``app <args>`` of the Go backend in the dev container (``go run <main> <args>``)."""
    run(dev_compose('run', '--rm', 'go', 'go', 'run', get_deploy_config().go.main, *args))


def shell(args: list[str]) -> None:
    if len(args) != 1:
        raise SystemExit('usage: dc sh <service>')
    run(dev_compose('exec', args[0], 'bash'))


def django(args: list[str]) -> None:
    run(dev_compose('run', '--rm', 'django', 'python', 'manage.py', *args))


def format_code(_args: list[str]) -> None:
    run(dev_compose('run', '--rm', 'django', 'sh', '-c', 'isort . && black .'))


def devsuperuser(args: list[str]) -> None:
    if len(args) != 1:
        raise SystemExit('usage: dc devsuperuser <username>')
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
    """docker compose of the shared dev Postgres and MinIO (`dc shared logs postgres`)."""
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

