"""`pc deployremote`: a project whose Go backend runs outside the server (deploy.json
``"go": {"transport": "remote"}``), on a machine of its own — greyci on a build machine.

The service is a node of the balancer (go_utils nodex) that connects over the public HTTPS
listener: ``NODE_URL=https://<PROJECT_DOMAIN>/_grey/node``, its bus client in the project's proxy
file with ``remote_nodes: true`` (proxy 0.9.0+). The server keeps only that file and the DNS
record of the domain (pointing at the balancer); no stack, no image.

The machine is ``NODE_MACHINE`` of env.prod: ``local`` (this computer) or ``user@host`` (ssh). In
``NODE_DIR`` (default ``~/grey/<project>``) it gets the binary ``app`` (built here for its
platform), ``env.sh`` — the environment of env.base and env.prod, the way the containers of other
projects get their env files, readable by the owner only — and ``logs/app.log``. The service runs
under the machine's own supervisor: a launchd agent on macOS, a systemd user unit on Linux; both
start ``/bin/sh -c '. ./env.sh && exec ./app'``, so no secret is in the agent's or unit's file and
SIGTERM reaches the app (it drains: the balancer holds new requests for the restarted node).

Steps: checks (gofmt, the components), the balancer at a version with remote nodes, the DNS
record, the proxy file, the build, migrations (go.migrate_command on the machine, ``app`` on its
PATH), the restart, then ``https://<domain>/health`` through the balancer. The version is the one
in environment/version: bumping and committing it is the change's own job (BEST_PRACTICES).
"""
import os
import plistlib
import shlex
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

from scripts import proxy_version
from scripts.bus import REMOTE_NODE_PATH, ensure_token as ensure_bus_token
from scripts.commands import (
    build_proxy_image, deployed_proxy_image, ensure_balancer, login_registry, plan_proxy_image, push_proxy_image,
)
from scripts.compose.services import prod_proxy_image
from scripts.constants import BASE_ENV_FILE, PROD_ENV_FILE, check_registry_config, project_env
from scripts.deploy_config import DeployConfig, get_deploy_config
from scripts.env_files import parse_env_file
from scripts.errors import EnvConfigError
from scripts.go_format import check_go_format
from scripts.paths import GO_DIR
from scripts.printing import print_status
from scripts.release import read_version
from scripts.secret_key import ensure_secret_key

MACHINE_VAR = 'NODE_MACHINE'
DIR_VAR = 'NODE_DIR'
LOCAL = 'local'
# The first proxy that accepts nodes over its HTTPS listener (remote_nodes).
REMOTE_NODES_PROXY = (0, 9, 0)
# launchd's and systemd's wait for the app to drain after SIGTERM (nodex drains within 25 s).
STOP_TIMEOUT = 30
HEALTH_TIMEOUT = 90
# launchd starts agents with a bare PATH: the tools a build machine runs (git, docker, go).
DEFAULT_PATH = '/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin'


@dataclass(frozen=True)
class Machine:
    """Where the service runs: this computer (target None) or ``user@host`` over ssh."""
    target: str | None

    @property
    def name(self) -> str:
        return self.target or 'this computer'

    def run(self, script: str, capture: bool = False) -> str:
        """A bash script on the machine (stdin, so secrets never appear in a command line)."""
        command = ['bash', '-s'] if self.target is None else ['ssh', self.target, 'bash -s']
        result = subprocess.run(command, input=script, encoding='utf-8', check=True,
                                stdout=subprocess.PIPE if capture else None)
        return result.stdout if capture else ''

    def copy(self, local: str, remote: str) -> None:
        """A file into place on the machine (remote: a path its shell expands, e.g. ``~/x``)."""
        if self.target is None:
            subprocess.run(['bash', '-c', f'cp {shlex.quote(local)} {remote}'], check=True)
        else:
            subprocess.run(['scp', '-q', local, f'{self.target}:{remote}'], check=True)


def machine_from(values: dict[str, str]) -> Machine:
    target = values.get(MACHINE_VAR, '').strip()
    if not target:
        raise EnvConfigError(f'{MACHINE_VAR} is not set in env.prod: "{LOCAL}" or user@host of the machine the service runs on')
    return Machine(None if target == LOCAL else target)


def node_dir(values: dict[str, str]) -> str:
    """The directory on the machine, for its shell (``~`` expanded there)."""
    directory = values.get(DIR_VAR, '').strip() or f'~/grey/{project_env.project_name}'
    if any(c in directory for c in ' \'"$`\\'):
        raise EnvConfigError(f'{DIR_VAR}: a path without spaces, quotes or $ expected, got {directory!r}')
    return directory


def remote_node_url(domain: str) -> str:
    return f'https://{domain}{REMOTE_NODE_PATH}'


def service_label(project: str) -> str:
    return f'one.grey.{project}'


def check_remote_config(config: DeployConfig) -> None:
    """Only a Go backend runs on the machine: everything else would need the server's stack."""
    if not config.go_remote:
        raise EnvConfigError('pc deployremote is for deploy.json "go": {"transport": "remote"}; this project: pc deployprod')
    others = [name for name, enabled in (
        ('django', config.django.enabled), ('fastapi', config.fastapi.enabled), ('nextjs', config.nextjs.enabled),
        ('spa', config.spa.enabled), ('celery', config.celery_enabled), ('centrifugo', config.centrifugo_enabled),
        ('containers', bool(config.containers)),
    ) if enabled]
    if others:
        raise EnvConfigError(f'go.transport "remote": only the Go backend runs on the machine, not {", ".join(others)}')


def go_platform(uname: str) -> tuple[str, str]:
    """GOOS and GOARCH of ``uname -sm``."""
    parts = uname.split()
    if len(parts) != 2:
        raise EnvConfigError(f'unexpected uname -sm of the machine: {uname!r}')
    system, machine = parts
    goos = {'Darwin': 'darwin', 'Linux': 'linux'}.get(system)
    goarch = {'arm64': 'arm64', 'aarch64': 'arm64', 'x86_64': 'amd64', 'amd64': 'amd64'}.get(machine)
    if goos is None or goarch is None:
        raise EnvConfigError(f'the machine is {uname}: macOS or Linux on arm64 or x86_64 expected')
    return goos, goarch


def service_environment(values: dict[str, str], version: str) -> dict[str, str]:
    """The app's environment on the machine: the env files and how it reaches the balancer."""
    env = {k: v for k, v in values.items() if k not in (MACHINE_VAR, DIR_VAR)}
    env['NODE_URL'] = remote_node_url(project_env.project_domain)
    env['PROJECT_VERSION'] = version
    env.setdefault('PATH', DEFAULT_PATH)
    return env


def env_script(env: dict[str, str]) -> str:
    """``env.sh``: ``export NAME='value'`` lines, single-quoted, so any value stays literal."""
    lines = ['# Generated by deploy (pc deployremote); changes are overwritten.']
    for name in sorted(env):
        lines.append(f'export {name}={shlex.quote(env[name])}')
    return '\n'.join(lines) + '\n'


def start_command(directory: str) -> str:
    """The supervisor's command (``directory`` already absolute on the machine)."""
    return f'cd {shlex.quote(directory)} && . ./env.sh && exec ./app'


def launchd_plist(label: str, directory: str) -> bytes:
    return plistlib.dumps({
        'Label': label,
        'ProgramArguments': ['/bin/sh', '-c', start_command(directory)],
        'RunAtLoad': True,
        'KeepAlive': True,
        'ThrottleInterval': 5,
        'ExitTimeOut': STOP_TIMEOUT,
        'StandardOutPath': f'{directory}/logs/app.log',
        'StandardErrorPath': f'{directory}/logs/app.log',
    })


def systemd_unit(project: str, directory: str) -> str:
    return '\n'.join([
        '# Generated by deploy (pc deployremote); changes are overwritten.',
        '[Unit]',
        f'Description={project} (a remote node of the Grey balancer)',
        'After=network-online.target',
        '',
        '[Service]',
        f'ExecStart=/bin/sh -c {shlex.quote(start_command(directory))}',
        'Restart=always',
        'RestartSec=5',
        f'TimeoutStopSec={STOP_TIMEOUT}',
        f'StandardOutput=append:{directory}/logs/app.log',
        f'StandardError=append:{directory}/logs/app.log',
        '',
        '[Install]',
        'WantedBy=default.target',
        '',
    ])


def restart_script(goos: str, label: str, directory: str, service_file: str) -> str:
    """Install the staged service file and (re)start the service; the app was moved into place."""
    if goos == 'darwin':
        plist = f'$HOME/Library/LaunchAgents/{label}.plist'
        return '\n'.join([
            'set -e',
            'mkdir -p "$HOME/Library/LaunchAgents"',
            f'mv {service_file} "{plist}"',
            # bootout waits for the app to exit (ExitTimeOut): the old node drains first
            f'launchctl bootout "gui/$(id -u)/{label}" 2>/dev/null || true',
            f'launchctl bootstrap "gui/$(id -u)" "{plist}"',
        ])
    unit = f'$HOME/.config/systemd/user/{label}.service'
    return '\n'.join([
        'set -e',
        'mkdir -p "$HOME/.config/systemd/user"',
        f'mv {service_file} "{unit}"',
        'systemctl --user daemon-reload',
        f'systemctl --user enable {label}.service >/dev/null',
        f'systemctl --user restart {label}.service',
        # without lingering the user's services stop when the user logs out
        'loginctl show-user "$USER" -p Linger 2>/dev/null | grep -q yes || '
        'echo "warning: run sudo loginctl enable-linger $USER: else the service stops at logout" >&2',
    ])


def accepts_remote_nodes(image: str | None) -> bool:
    """The proxy image is a version with remote nodes."""
    version = proxy_version.image_version(image) if image else None
    return version is not None and version >= REMOTE_NODES_PROXY


def ensure_remote_balancer() -> None:
    """The balancer must accept remote nodes; deploy's own PROXY_VERSION is rolled out like
    deployprod does it (only upgrades)."""
    minimum = '.'.join(map(str, REMOTE_NODES_PROXY))
    if not accepts_remote_nodes(prod_proxy_image()):
        raise EnvConfigError(f'remote nodes need proxy {minimum}+: update the deploy submodule')
    login_registry()
    proxy_plan = plan_proxy_image()
    build_proxy_image(proxy_plan)
    push_proxy_image(proxy_plan)
    ensure_balancer()
    deployed = deployed_proxy_image()
    if not accepts_remote_nodes(deployed):
        raise EnvConfigError(f'the balancer runs {deployed or "no proxy"}: remote nodes need proxy {minimum}+')


DNS_WAIT = 180  # seconds for a new record to reach public DNS
DNS_POLL = 5


def ensure_dns(wait: float = DNS_WAIT, poll: float = DNS_POLL) -> None:
    """PROJECT_DOMAIN points at the balancer: kept when it resolves, else created at the address
    of the droplet DO_DROPLET_NAME (DigitalOcean DNS) and waited for in public DNS — the deploy
    reaches the server by that name (ssh, the https checks), so it runs before anything else
    touches the server."""
    from scripts.server import public_address
    domain = project_env.project_domain
    address = public_address(domain)
    if address:
        print_status(f'DNS: {domain} -> {address}')
        return
    from scripts.do_utils import ensure_a_record, get_existing_droplet, get_public_address
    droplet = get_existing_droplet(project_env.do_droplet_name)
    server = get_public_address(droplet) if droplet else None
    if server is None:
        raise EnvConfigError(f'{domain} has no A record and the droplet {project_env.do_droplet_name} (DO_DROPLET_NAME) '
                             'was not found: point the domain at the balancer\'s server')
    if not ensure_a_record(domain, server):
        raise EnvConfigError(f'{domain} has no A record pointing at the balancer ({server})')
    print_status(f'DNS: {domain} -> {server} created, waiting for public DNS')
    deadline = time.monotonic() + wait
    while public_address(domain) != server:
        if time.monotonic() >= deadline:
            raise EnvConfigError(f'{domain} -> {server} is not in public DNS after {wait:.0f} s: run the deploy again later')
        time.sleep(poll)


def build_binary(goos: str, goarch: str, main: str, out: str) -> None:
    print_status(f'Building {main} for {goos}/{goarch}')
    env = {**os.environ, 'CGO_ENABLED': '0', 'GOOS': goos, 'GOARCH': goarch}
    subprocess.run(['go', 'build', '-trimpath', '-ldflags=-s -w', '-o', out, main], cwd=GO_DIR, env=env, check=True)


def wait_healthy(url: str, timeout: float = HEALTH_TIMEOUT) -> None:
    deadline = time.monotonic() + timeout
    last = ''
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=10) as response:
                if response.status == 200:
                    print_status(f'{url}: 200')
                    return
                last = str(response.status)
        except urllib.error.HTTPError as e:
            last = str(e.code)
        except OSError as e:
            last = str(e)
        time.sleep(2)
    raise EnvConfigError(f'{url} did not answer 200 within {timeout:.0f} s (last: {last}); see logs/app.log on the machine')


def deploy_remote() -> None:
    from scripts.deploy_production import update_prod_proxy
    check_registry_config()
    config = get_deploy_config()
    check_remote_config(config)
    print_status('Checking the Go sources with gofmt')
    check_go_format(GO_DIR)
    ensure_bus_token(PROD_ENV_FILE)
    ensure_secret_key(PROD_ENV_FILE)
    values = {**parse_env_file(BASE_ENV_FILE), **parse_env_file(PROD_ENV_FILE)}
    machine = machine_from(values)
    directory = machine.run(f'mkdir -p {node_dir(values)}/logs && cd {node_dir(values)} && pwd', capture=True).strip()
    goos, goarch = go_platform(machine.run('uname -sm', capture=True).strip())
    version = read_version()
    project = project_env.project_name
    label = service_label(project)
    print_status(f'Deploying {project} {version} to {machine.name}: {directory}')

    ensure_dns()  # first: the server is reached by PROJECT_DOMAIN (scripts/server.py)
    ensure_remote_balancer()
    update_prod_proxy()  # the client with remote_nodes before the node connects

    q = shlex.quote(directory)
    with tempfile.TemporaryDirectory() as tmp:
        binary = os.path.join(tmp, 'app')
        build_binary(goos, goarch, config.go.main, binary)
        env_path = os.path.join(tmp, 'env.sh')
        fd = os.open(env_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(env_script(service_environment(values, version)))
        service_path = os.path.join(tmp, 'service')
        with open(service_path, 'wb') as f:
            f.write(launchd_plist(label, directory) if goos == 'darwin' else systemd_unit(project, directory).encode())
        print_status(f'Copying the binary and env.sh to {machine.name}')
        machine.copy(binary, f'{q}/app.new')
        machine.copy(env_path, f'{q}/env.sh.new')
        machine.copy(service_path, f'{q}/service.new')
    machine.run(f'set -e\ncd {q}\nchmod 600 env.sh.new && mv env.sh.new env.sh\nchmod 755 app.new')
    if config.go.migrate_command:
        print_status('Migrations')
        machine.run(f'set -e\ncd {q}\n. ./env.sh\nPATH={q}/.migrate:$PATH\nmkdir -p .migrate && ln -sf {q}/app.new .migrate/app\n'
                    f'{config.go.migrate_command}')
    print_status(f'Restarting {label}')
    machine.run(f'set -e\ncd {q}\nmv app.new app\n' + restart_script(goos, label, directory, f'{q}/service.new'))
    wait_healthy(f'https://{project_env.project_domain}/health')
    print_status(f'{project} {version} serves at https://{project_env.project_domain} from {machine.name}')
