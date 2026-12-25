"""`dc` command line: one registry of commands, each with the environment it runs in.

A command declares:
- ``env``: which env files are loaded (``dev``: env.base + env.dev, ``prod``: env.base +
  env.prod, ``remote``: env.base + env.remote, ``None``: none) — production commands never see dev settings and vice versa;
- ``compose``: whether it uses the dev compose files, which are then regenerated first (only
  dev commands do; deploying production does not touch them);
- ``requires``: a component that must be enabled in deploy.json.

Handlers are ``module:function`` strings imported after the env files are loaded:
``scripts.constants`` reads the environment on import.
"""
import importlib
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from scripts import custom_scripts
from scripts.dev_env import ensure_dev_env_file
from scripts.env_files import EnvFileError, EnvKind, ensure_prod_env_file, load_environment
from scripts.errors import EnvConfigError, UsageError
from scripts.printing import print_error

Component = Literal['django', 'fastapi', 'go', 'nextjs']
Group = Literal['Development', 'Compose', 'Data', 'Production', 'Project']


@dataclass(frozen=True, slots=True, kw_only=True)
class Command:
    names: tuple[str, ...]
    description: str
    handler: str
    group: Group
    env: EnvKind | None
    compose: bool = False
    requires: Component | None = None
    # Plain functions take no arguments; the other handlers get the rest of argv.
    takes_args: bool = True
    # Writes production settings into env.prod: a missing one is created from env.prod.example first.
    creates_prod_env: bool = False
    # The handler gets the command's own name first (docker compose subcommands, custom scripts).
    passes_name: bool = False

    @property
    def name(self) -> str:
        return self.names[0]


def command(
    names: str,
    description: str,
    handler: str,
    *,
    group: Group = 'Development',
    env: EnvKind | None = 'dev',
    compose: bool = False,
    requires: Component | None = None,
    takes_args: bool = True,
    creates_prod_env: bool = False,
    passes_name: bool = False,
) -> Command:
    return Command(
        names=tuple(names.split()), description=description, handler=handler, group=group, env=env,
        compose=compose, requires=requires, takes_args=takes_args, creates_prod_env=creates_prod_env,
        passes_name=passes_name,
    )


DEV = 'scripts.dev_commands'
PROD = 'scripts.prod_tools'
OPS = 'scripts.commands'

COMMANDS: tuple[Command, ...] = (
    # Development
    command('up', 'Start the dev balancer and the project (certificates, hosts, proxy config first; '
            '--skip-certs: no certificates or /etc/hosts, so no sudo)',
            f'{DEV}:up', compose=True),
    command('rebuild', 'Rebuild images; Next.js: delete package-lock.json and node_modules, npm install',
            f'{DEV}:rebuild', compose=True),
    command('migrate', 'Django migrate, fastapi.migrate_command and/or go.migrate_command', f'{DEV}:migrate',
            compose=True),
    command('load_fixtures', 'Dev data from fixtures/*.json (or the named files) through the backends: pc load_fixtures [file.json ...]',
            f'{DEV}:load_fixtures', compose=True),
    command('greyiddevclient', "The dev OAuth client at Grey ID (PROJECT_NAME_dev on the dev domain, redirect URIs from "
            'deploy.json greyid) when env.dev has no GREYID_CLIENT_SECRET; writes GREYID_CLIENT_ID/SECRET into env.dev '
            '(never prints the secret); --rotate: a new secret of the existing client', 'scripts.greyid_client:greyiddevclient'),
    command('test', 'Tests in each backend container (pytest, go test ./...) against the project\'s test database '
            '<name>_test in the shared dev Postgres: pc test [args, e.g. ./internal/web -run TestX]', f'{DEV}:test', compose=True),
    command('testdb', 'Print TEST_DATABASE_URL of the project\'s test database <name>_test for tests on the host '
            '(created when missing): TEST_DATABASE_URL=$(pc testdb) go -C go_backend test ./...', f'{DEV}:testdb',
            takes_args=False),
    command('e2e', 'Browser tests of e2e/ (Playwright in its container, the dev certificates trusted there; '
            'e2e/prepare.sh first): pc e2e [playwright test args]; E2E_BASE_URL (default https://PROJECT_DOMAIN)',
            'scripts.e2e:e2e'),
    command('generatetypes', 'OpenAPI types into nextjs_frontend/api/apiTypes.ts', f'{DEV}:generatetypes',
            compose=True, requires='nextjs'),
    command('sh', 'bash in a running container: pc sh <service>', f'{DEV}:shell', compose=True),
    command('tmux', 'tmux session with the logs of the balancer and every component', f'{DEV}:tmux'),
    command('proxy', 'docker compose for the shared balancer: pc proxy logs -f proxy', f'{DEV}:proxy', compose=True),
    command('shared', 'docker compose for the shared dev Postgres and MinIO: pc shared logs -f postgres',
            f'{DEV}:shared', compose=True),
    command('updateproxy', 'Validate and write the balancer config (applied without a restart)',
            f'{DEV}:updateproxy', compose=True),
    command('gencerts', 'Regenerate and trust all dev certificates (+ /etc/hosts)', f'{DEV}:gencerts',
            compose=True),
    command('django', 'manage.py in the Django container: pc django <args>', f'{DEV}:django', compose=True,
            requires='django'),
    command('format', 'isort + black in the Django container', f'{DEV}:format_code', compose=True,
            requires='django'),
    command('go', 'The Go binary in the dev container (go run <main>): pc go <args>', f'{DEV}:go',
            compose=True, requires='go'),
    command('devsuperuser', 'Django superuser with password devpass: pc devsuperuser <name>',
            f'{DEV}:devsuperuser', compose=True, requires='django'),
    command('generate_compose', 'Generate the dev compose files from deploy.json',
            'scripts.compose.generate:generate_dev_compose_files', takes_args=False),
    command('updatesubmodules', 'git submodule update --init --recursive --remote', 'scripts.git_commands:updatesubmodules',
            env=None),
    # Data
    command('dumpdev', 'Dev Postgres to backup/<project>dev.sql', f'{DEV}:dumpdev', group='Data', compose=True),
    command('restoredev', 'Dev Postgres from backup/<project>dev.sql', f'{DEV}:restoredev', group='Data'),
    command('dumpprod', 'Production Postgres to backup/<project>.sql', f'{PROD}:dumpprod', group='Data', env='prod'),
    command('restoreprod', 'Production Postgres from a dump: pc restoreprod <database> <file>',
            f'{PROD}:restoreprod', group='Data', env='prod'),
    command('sqlprod', 'Read-only SQL in the production cluster as its admin (every role and database visible): '
            'pc sqlprod [--db <database>] [--csv] "<SQL>" or the SQL on stdin; default database: DATABASE_NAME',
            'scripts.cluster_sql:sqlprod', group='Data', env='prod'),
    command('dbconnections', "Who holds the production cluster's connection slots: max_connections, each role's "
            'connections against its CONNECTION LIMIT, long transactions, DigitalOcean pools [--csv]',
            'scripts.cluster_sql:dbconnections', group='Data', env='prod'),
    command('s3backupdev', 'Dev S3 files to a local directory', f'{OPS}:create_s3_dev_backup', group='Data',
            takes_args=False),
    command('s3restoredev', 'Local S3 backup to the dev S3', f'{OPS}:restore_s3_dev_backup', group='Data',
            takes_args=False),
    command('s3backupprod', 'Production S3 files to a local directory', f'{OPS}:create_s3_prod_backup',
            group='Data', env='prod', takes_args=False),
    command('s3restoreprod', 'Local S3 backup to the production S3', f'{OPS}:restore_s3_prod_backup',
            group='Data', env='prod', takes_args=False),
    command('s3createdevbucket', 'Create the dev S3 bucket', f'{OPS}:create_s3_dev_bucket', group='Data',
            takes_args=False),
    # Production
    command('deployprod deploy', 'Build, push and deploy the production stack (migrations, proxy config); the version of '
            'environment/version is bumped and committed first, --no-bump deploys it as it is and commits nothing (greyci)',
            'scripts.deploy_production:deploy_production', group='Production', env='prod'),
    command('deployremote', 'Install the program of deploy.json "remote" (e.g. a CI worker) on the machine REMOTE_MACHINE '
            'of env.remote ("local" or user@host; launchd or systemd --user, in REMOTE_DIR, default ~/grey/<project>) with '
            'env.remote as its environment (nothing of env.prod); the server is not touched. '
            'pc deployremote <name>: another installation, of env.remote.<name> (service one.grey.<project>.<name>)',
            'scripts.deploy_remote:deploy_remote', group='Production'),
    command('removeprod', 'Remove the project runtime from the server (stack, proxy sites, env files, images); '
            'keeps the database, S3 and backend_data: pc removeprod [--yes]',
            'scripts.remove_production:remove_production', group='Production', env='prod'),
    command('cleanregistry', 'Delete the old versions of the project\'s images in ghcr.io, keeping the newest 10 '
            '(deployprod does it too): pc cleanregistry [--dry-run] [--keep N]',
            'scripts.registry_cleanup:cleanregistry', group='Production', env='prod'),
    command('certprod','Check that the production domains serve valid certificates (the proxy issues them)',
            f'{OPS}:check_prod_https', group='Production', env='prod', takes_args=False),
    command('initprod prod_setup production_setup', 'Set up Docker and the balancer on the server',
            f'{OPS}:production_setup', group='Production', env='prod', takes_args=False),
    command('deploybalancer setup_balancer', 'Build and (re)start the production proxy', f'{OPS}:setup_balancer',
            group='Production', env='prod', takes_args=False),
    command('initinfra', 'DigitalOcean DNS, database and firewall, project infrascripts, log rotation, Spaces buckets and key, the Grey ID client; asks for the droplet (existing or new). A remote project (go.transport remote): only the balancer\'s droplet (existing), DNS, Spaces, Grey ID', 'scripts.do_init:init_do_infra',
            group='Production', env='prod', takes_args=False, creates_prod_env=True),
    command('infrascripts', 'Run the shell scripts of infrascripts/*.sh as root on the production server '
            '(also run by initinfra)', 'scripts.infra_scripts:infrascripts', group='Production', env='prod',
            takes_args=False),
    command('dbuser', "The project's own database user, owner of DATABASE_NAME (moves a project off the cluster admin); "
            'writes DATABASE_* into env.prod', 'scripts.db_user:dbuser', group='Production', env='prod',
            takes_args=False, creates_prod_env=True),
    command('greyidclient', "The project's OAuth client at Grey ID (PROJECT_NAME, redirect URIs from deploy.json greyid) "
            'when env.prod has no GREYID_CLIENT_SECRET; writes GREYID_CLIENT_ID/SECRET into env.prod (also run by initinfra); '
            '--rotate: a new secret of the existing client (deployprod then)',
            'scripts.greyid_client:greyidclient', group='Production', env='prod',
            creates_prod_env=True),
    command('spaces', "The project's DigitalOcean Spaces buckets (deploy.json s3, <PROJECT_NAME>-<name>, private) and "
            'its access key limited to them when env.prod has no S3_ACCESS_KEY_ID; writes S3_ACCESS_KEY_ID/S3_SECRET_KEY '
            'into env.prod (also run by initinfra)', 'scripts.spaces:spaces', group='Production', env='prod',
            takes_args=False),
    command('logrotation', 'Log size limits of the production server: journald, logrotate (btmp, wtmp), Docker '
            'defaults; idempotent, restarts nothing but journald (also run by initinfra)',
            'scripts.server_logs:logrotation', group='Production', env='prod', takes_args=False),
    command('execprod', 'A command in the production image of the backend (manage.py / the Go binary / the command itself): '
            'pc execprod [<backend>] <args>', f'{PROD}:execprod', group='Production', env='prod'),
    command('listprodcommands', 'The commands pc execprod runs in each backend', f'{PROD}:listprodcommands',
            group='Production', env='prod', takes_args=False),
    command('logsprod', 'Logs of a production service: pc logsprod <service>', f'{PROD}:logsprod',
            group='Production', env='prod'),
)

# docker compose subcommands with the dev compose file: only these, never an unknown command
# (a typo must not reach docker compose).
COMPOSE_SUBCOMMANDS: tuple[tuple[str, str], ...] = (
    ('logs', 'Logs of the dev services: pc logs -f <service>'),
    ('ps', 'The dev containers and their state'),
    ('run', 'A one-off command in a new dev container: pc run --rm <service> <command>'),
    ('exec', 'A command in a running dev container: pc exec <service> <command>'),
    ('build', 'Build the dev images: pc build [service]'),
    ('restart', 'Restart dev services: pc restart [service]'),
    ('stop', 'Stop the dev services'),
    ('down', 'Stop and remove the dev containers (volumes stay)'),
    ('pull', 'Pull the dev images'),
)
COMMANDS = COMMANDS + tuple(
    command(name, description, f'{DEV}:compose', group='Compose', compose=True, passes_name=True)
    for name, description in COMPOSE_SUBCOMMANDS
)


def index_commands(commands: tuple[Command, ...]) -> dict[str, Command]:
    index: dict[str, Command] = {}
    for item in commands:
        for name in item.names:
            if name in index:
                raise ValueError(f'Duplicate command name: {name}')
            index[name] = item
    return index


COMMANDS_BY_NAME = index_commands(COMMANDS)


def print_help() -> None:
    print('usage: pc <command> [args...]')
    for group in ('Development', 'Compose', 'Data', 'Production'):
        print(f'\n{group}:')
        for item in COMMANDS:
            if item.group == group:
                print(f'  {item.name:<18} {item.description}')
    scripts = custom_scripts.discover()
    if scripts:
        print('\nProject (custom_scripts/):')
        for script in scripts:
            note = ''
            if script.name in COMMANDS_BY_NAME:
                note = f'  [not runnable: "{script.name}" is a command of this module]'
            elif script.problem:
                note = f'  [not runnable: {script.problem}]'
            print(f'  {script.name:<18} {script.description}{note}')


def custom_command(name: str) -> Command | None:
    """The dc command of custom_scripts/<name>.*; its handler gets the name first."""
    script = custom_scripts.find(name)
    if script is None:
        return None
    return command(name, script.description, 'scripts.custom_scripts:run', group='Project', env=script.env,
                   passes_name=True)


def _resolve(handler: str) -> Callable[..., None]:
    module_name, _, function = handler.partition(':')
    return getattr(importlib.import_module(module_name), function)


def execute(item: Command, args: list[str]) -> None:
    if item.creates_prod_env:
        ensure_prod_env_file()
    if item.env == 'dev':
        ensure_dev_env_file()
    if item.env is not None:
        load_environment(item.env)
        from scripts.deploy_config import get_deploy_config

        config = get_deploy_config()  # validates deploy.json for every project command
        if item.requires is not None and not getattr(config, item.requires).enabled:
            raise SystemExit(f"'{item.requires}' is not enabled in deploy.json")
    if item.compose:
        from scripts.compose.generate import generate_dev_compose_files

        generate_dev_compose_files()
    handler = _resolve(item.handler)
    if item.takes_args:
        handler(args)
    elif args:
        raise SystemExit(f'dc {item.name} takes no arguments')
    else:
        handler()


def _report(exc: Exception) -> int | None:
    """Exit code for errors shown as a message; ``None`` for bugs (traceback)."""
    if isinstance(exc, subprocess.CalledProcessError):
        # The failed command has printed its own error.
        return exc.returncode or 1
    if isinstance(exc, (EnvFileError, EnvConfigError, UsageError)):
        print_error(str(exc))
        return 1
    # Imported here: these modules need the environment.
    from scripts.deploy_config import DeployConfigError
    from scripts.dev_balancer import ProxyConfigError

    if isinstance(exc, DeployConfigError):
        print_error(str(exc))
        return 1
    if isinstance(exc, ProxyConfigError):
        print_error(f'New proxy config is invalid, the balancer was not touched: {exc}')
        return 1
    return None


def main(argv: list[str]) -> int:
    if not argv or argv[0] in ('help', '-h', '--help'):
        print_help()
        return 0
    item = COMMANDS_BY_NAME.get(argv[0]) or custom_command(argv[0])
    if item is None:
        print_error(f'Unknown command: {argv[0]} (pc help lists the commands; docker compose only through '
                    f'{", ".join(name for name, _ in COMPOSE_SUBCOMMANDS)})')
        return 1
    args = argv if item.passes_name else argv[1:]
    try:
        execute(item, args)
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        code = _report(exc)
        if code is None:
            raise
        return code
    return 0
