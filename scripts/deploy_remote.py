"""`pc deployremote`: installs the project's program of deploy.json ``"remote"`` on a machine
outside the server — the worker of a CI on a build machine. The program reaches the project by
itself (over its public HTTPS, e.g. a duplex HTTP/2 channel through the balancer); the server is
not touched: no stack, no proxy file, no DNS.

The program has its own env file, environment/env.remote (``pc deployremote`` loads env.base +
env.remote, never env.prod): the machine is its ``REMOTE_MACHINE`` — ``local`` (this computer) or
``user@host`` (ssh). In ``REMOTE_DIR`` (default ``~/grey/<project>``) it gets the binary ``app``
(``remote.main``, built here for its platform), ``env.sh`` — every variable of env.remote but
those two, with PROJECT_NAME and PROJECT_DOMAIN of env.base and PROJECT_VERSION, readable by the
owner only: the server's secrets in env.prod are never read — and ``logs/app.log``. It runs under the machine's own supervisor: a launchd agent on
macOS, a systemd user unit on Linux; both start ``. ./env.sh && exec ./app``, so no secret is in the
agent's or unit's file and SIGTERM reaches the program. On macOS that command is the executable of an
app bundle ``<title>.app`` in ``REMOTE_DIR`` (remote.title, default the project's name; its icon of
remote.icon, made there with sips and iconutil; signed ad hoc): macOS names a background item after
its executable (the notification) and its bundle (Login Items), so people see the title, not "sh".

A machine may run several installations of the program (e.g. two nodes of different owners):
``pc deployremote <name>`` installs the one of environment/env.remote.<name> — the service
``one.grey.<project>.<name>``, the directory ``~/grey/<project>-<name>`` by default, the title
"<title> (<name>)" — next to the unnamed one of env.remote, which ``pc deployremote`` keeps
installing as before.

Steps: gofmt, the build, the files, the restart, then a check that the service still runs a few
seconds later. The version is the one in environment/version.
"""
import os
import plistlib
import re
import shlex
import subprocess
import tempfile
import time
from dataclasses import dataclass

from scripts.constants import BASE_ENV_FILE, project_env
from scripts.deploy_config import RemoteConfig, get_deploy_config
from scripts.env_files import parse_env_file
from scripts.errors import EnvConfigError
from scripts.go_format import check_go_format
from scripts.paths import GO_DIR, PROJECT_DIR, REMOTE_ENV_FILE
from scripts.printing import print_status
from scripts.release import read_version

MACHINE_VAR = 'REMOTE_MACHINE'
# The name of an installation (pc deployremote <name>): its env file's suffix, its service's.
NAME_RE = re.compile(r'^[a-z0-9][a-z0-9-]{0,31}$')
DIR_VAR = 'REMOTE_DIR'
LOCAL = 'local'
# launchd's and systemd's wait for the program to stop after SIGTERM (a CI worker stops its build).
STOP_TIMEOUT = 30
# launchd's removal of a booted-out agent: bootstrap retried this many times, a second apart.
BOOTSTRAP_TRIES = 10
# The service must still run this long after the restart (a bad env.sh exits at once).
SETTLE_SECONDS = 5
# Given to the program from env.base.
FROM_BASE = ('PROJECT_NAME', 'PROJECT_DOMAIN')
# launchd starts agents with a bare PATH: the tools a build machine runs (git, docker, go).
DEFAULT_PATH = '/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin'
LSREGISTER = '/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister'
# The app bundle being built on the machine (macOS), renamed to <title>.app when the binary is.
STAGED_BUNDLE = 'staged.app'
# The iconset of an icns: the sizes in points, each also @2x.
ICON_SIZES = (16, 32, 128, 256, 512)
# The icns as the custom icon of a file (Finder's way: com.apple.ResourceFork): an unsigned
# background item is shown in Login Items with its executable's icon, not its bundle's.
SET_FILE_ICON = ("function run(argv) { ObjC.import('AppKit'); "
                 "const image = $.NSImage.alloc.initWithContentsOfFile(argv[0]); "
                 "if (!$.NSWorkspace.sharedWorkspace.setIconForFileOptions(image, argv[1], 0)) throw new Error('not set') }")


@dataclass(frozen=True)
class Machine:
    """Where the program runs: this computer (target None) or ``user@host`` over ssh."""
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
        raise EnvConfigError(f'{MACHINE_VAR} is not set in env.remote: "{LOCAL}" or user@host of the machine the program runs on')
    return Machine(None if target == LOCAL else target)


def remote_dir(values: dict[str, str], name: str = '') -> str:
    """The directory on the machine, for its shell (``~`` expanded there)."""
    default = f'~/grey/{project_env.project_name}' + (f'-{name}' if name else '')
    directory = values.get(DIR_VAR, '').strip() or default
    if any(c in directory for c in ' \'"$`\\'):
        raise EnvConfigError(f'{DIR_VAR}: a path without spaces, quotes or $ expected, got {directory!r}')
    return directory


def service_label(project: str, name: str = '') -> str:
    return f'one.grey.{project}' + (f'.{name}' if name else '')


def title_of(remote: RemoteConfig, name: str = '') -> str:
    title = remote.title or project_env.project_name
    return f'{title} ({name})' if name else title


def env_file_of(name: str) -> str:
    """The env file of an installation: env.remote, or env.remote.<name>."""
    if not name:
        return REMOTE_ENV_FILE
    if not NAME_RE.match(name):
        raise EnvConfigError(f'pc deployremote <name>: lower-case letters, digits and hyphens, up to 32; got {name!r}')
    path = f'{REMOTE_ENV_FILE}.{name}'
    if not os.path.isfile(path):
        raise EnvConfigError(f'{path} is required for pc deployremote {name} '
                             f'(a copy of {os.path.basename(REMOTE_ENV_FILE)}.example to fill in)')
    return path


def check_remote_config(remote: RemoteConfig) -> None:
    if not remote.enabled:
        raise EnvConfigError('pc deployremote installs the program of deploy.json "remote" ({"main": "./cmd/…", "env": […]}); '
                             'this project has none')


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


def service_environment(base: dict[str, str], remote: dict[str, str], version: str) -> dict[str, str]:
    """The program's environment on the machine: env.remote but where to install it, the project's
    name and domain of env.base."""
    env = {k: base[k] for k in FROM_BASE if k in base}
    env.update({k: v for k, v in remote.items() if k not in (MACHINE_VAR, DIR_VAR)})
    env['PROJECT_VERSION'] = version
    env.setdefault('PATH', DEFAULT_PATH)
    return env


def env_script(env: dict[str, str]) -> str:
    """``env.sh``: ``export NAME='value'`` lines, single-quoted, so any value stays literal."""
    lines = ['# Generated by deploy (pc deployremote); changes are overwritten.']
    for name in sorted(env):
        lines.append(f'export {name}={shlex.quote(env[name])}')
    return '\n'.join(lines) + '\n'


def start_command(directory: str, title: str = '') -> str:
    """The supervisor's command (``directory`` already absolute on the machine): ./app, or on macOS
    (``title``) the bundle's copy of it."""
    program = shlex.quote(f'./{title}.app/Contents/MacOS/{title}') if title else './app'
    return f'cd {shlex.quote(directory)} && . ./env.sh && exec {program}'


def bundle_executable(directory: str, title: str) -> str:
    """The program inside the app bundle (its CFBundleExecutable, a copy of app): the running
    process is named ``title`` and Activity Monitor shows the bundle's name and icon for it."""
    return f'{directory}/{title}.app/Contents/MacOS/{title}'


def bundle_launcher(directory: str, title: str) -> str:
    """The launcher inside the app bundle (launchd's program: env.sh, then exec of the bundle's
    executable): macOS names the background item after its file name and its bundle's name."""
    return f'{directory}/{title}.app/Contents/Resources/{title}'


def launcher_script(directory: str, title: str) -> str:
    return '#!/bin/sh\n# Generated by deploy (pc deployremote); changes are overwritten.\n' + start_command(directory, title) + '\n'


def info_plist(label: str, title: str, version: str, icon: bool) -> bytes:
    """The bundle's Info.plist: a background app (no Dock icon) named ``title``."""
    info: dict[str, object] = {
        'CFBundleIdentifier': label,
        'CFBundleName': title,
        'CFBundleDisplayName': title,
        'CFBundleExecutable': title,
        'CFBundlePackageType': 'APPL',
        'CFBundleInfoDictionaryVersion': '6.0',
        'CFBundleShortVersionString': version,
        'CFBundleVersion': version,
        'LSUIElement': True,
    }
    if icon:
        info['CFBundleIconFile'] = 'icon'
    return plistlib.dumps(info)


def bundle_script(directory: str, title: str, icon_ext: str) -> str:
    """Completes the staged bundle on the machine: the program (a copy of app.new) and the launcher,
    both named ``title``, the icns of the copied image (``icon_ext``: '' without one), an ad hoc
    signature."""
    q = shlex.quote(directory)
    t = shlex.quote(title)
    lines = [
        'set -e',
        f'cd {q}/{STAGED_BUNDLE}/Contents',
        f'mv MacOS/launcher Resources/{t}',
        f'chmod 755 Resources/{t}',
        f'cp {q}/app.new MacOS/{t}',
        f'chmod 755 MacOS/{t}',
    ]
    if icon_ext:
        source = f'Resources/source{icon_ext}'
        lines.append('mkdir Resources/icon.iconset')
        for size in ICON_SIZES:
            for scale, suffix in ((1, ''), (2, '@2x')):
                px = size * scale
                lines.append(f'sips -s format png -z {px} {px} {source} --out Resources/icon.iconset/icon_{size}x{size}{suffix}.png >/dev/null')
        lines += ['iconutil -c icns Resources/icon.iconset -o Resources/icon.icns', f'rm -rf Resources/icon.iconset {source}']
    # unsigned works too; a signature keeps the bundle whole in the system's eyes
    lines.append(f'codesign --force --sign - {q}/{STAGED_BUNDLE} >/dev/null 2>&1 || true')
    if icon_ext:
        # after the signature: codesign refuses a file with a resource fork. The path is the final one's
        # sibling now; the fork moves with the file.
        icns = shlex.quote(f'{directory}/{STAGED_BUNDLE}/Contents/Resources/icon.icns')
        launcher = shlex.quote(f'{directory}/{STAGED_BUNDLE}/Contents/Resources/{title}')
        lines.append(f'osascript -l JavaScript -e {shlex.quote(SET_FILE_ICON)} {icns} {launcher} >/dev/null || '
                     'echo "warning: the launcher has no icon (Login Items shows a terminal)" >&2')
    return '\n'.join(lines)


def install_bundle_script(directory: str, title: str) -> str:
    """The staged bundle in place of the old one (any other title's too)."""
    return '\n'.join([
        f'cd {shlex.quote(directory)}',
        f'for b in *.app; do [ "$b" = {STAGED_BUNDLE} ] || [ ! -e "$b" ] || rm -rf "$b"; done',
        f'mv {STAGED_BUNDLE} {shlex.quote(title + ".app")}',
        # known to LaunchServices at once: Activity Monitor and Login Items show its name and icon
        f'{LSREGISTER} -f {shlex.quote(title + ".app")} >/dev/null 2>&1 || true',
    ])


def launchd_plist(label: str, directory: str, title: str) -> bytes:
    return plistlib.dumps({
        'Label': label,
        'ProgramArguments': [bundle_launcher(directory, title)],
        'AssociatedBundleIdentifiers': [label],
        'RunAtLoad': True,
        'KeepAlive': True,
        'ThrottleInterval': 5,
        'ExitTimeOut': STOP_TIMEOUT,
        'StandardOutPath': f'{directory}/logs/app.log',
        'StandardErrorPath': f'{directory}/logs/app.log',
    })


def systemd_unit(title: str, directory: str) -> str:
    return '\n'.join([
        '# Generated by deploy (pc deployremote); changes are overwritten.',
        '[Unit]',
        f'Description={title}',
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
            # bootout waits for the program to exit (ExitTimeOut), but launchd may still be
            # removing the service: bootstrap then fails (5: Input/output error) — wait for it
            f'launchctl bootout "gui/$(id -u)/{label}" 2>/dev/null || true',
            f'for i in $(seq {BOOTSTRAP_TRIES}); do',
            f'  launchctl print "gui/$(id -u)/{label}" >/dev/null 2>&1 || break',
            '  sleep 1',
            'done',
            f'for i in $(seq {BOOTSTRAP_TRIES}); do',
            f'  launchctl bootstrap "gui/$(id -u)" "{plist}" && exit 0',
            '  sleep 1',
            'done',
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


def build_binary(goos: str, goarch: str, main: str, out: str) -> None:
    print_status(f'Building {main} for {goos}/{goarch}')
    env = {**os.environ, 'CGO_ENABLED': '0', 'GOOS': goos, 'GOARCH': goarch}
    subprocess.run(['go', 'build', '-trimpath', '-ldflags=-s -w', '-o', out, main], cwd=GO_DIR, env=env, check=True)


def status_script(goos: str, label: str) -> str:
    """Exits 0 while the service runs."""
    if goos == 'darwin':
        # launchctl print shows "state = running" and the pid of a running agent
        return f'launchctl print "gui/$(id -u)/{label}" | grep -q "state = running"'
    return f'systemctl --user is-active --quiet {label}.service'


def check_running(machine: Machine, goos: str, label: str, directory: str, settle: float = SETTLE_SECONDS) -> None:
    time.sleep(settle)
    try:
        machine.run(status_script(goos, label))
    except subprocess.CalledProcessError:
        log = machine.run(f'tail -n 20 {shlex.quote(directory)}/logs/app.log 2>/dev/null || true', capture=True)
        raise EnvConfigError(f'{label} does not run on {machine.name}; the end of {directory}/logs/app.log:\n{log}')


def deploy_remote(args: list[str] | None = None) -> None:
    args = args or []
    if len(args) > 1:
        raise EnvConfigError('usage: pc deployremote [name]')
    name = args[0] if args else ''
    env_file = env_file_of(name)
    base = parse_env_file(BASE_ENV_FILE)
    values = parse_env_file(env_file, base)
    # the program's environment for this process too (the build); it belongs to production:
    # deploy.json sections limited to prod stay on
    os.environ.update({**base, **values})
    os.environ['DEPLOY_ENV'] = 'prod'
    config = get_deploy_config()
    check_remote_config(config.remote)
    print_status('Checking the Go sources with gofmt')
    check_go_format(GO_DIR)
    icon = os.path.join(PROJECT_DIR, config.remote.icon) if config.remote.icon else ''
    if icon and not os.path.isfile(icon):
        raise EnvConfigError(f'deploy.json remote.icon: {config.remote.icon} is not a file of the project')
    machine = machine_from(values)
    where = remote_dir(values, name)
    directory = machine.run(f'mkdir -p {where}/logs && cd {where} && pwd', capture=True).strip()
    goos, goarch = go_platform(machine.run('uname -sm', capture=True).strip())
    version = read_version()
    project = project_env.project_name
    label = service_label(project, name)
    title = title_of(config.remote, name)
    print_status(f'Installing {project} {config.remote.main} {version} on {machine.name}: {directory}')

    q = shlex.quote(directory)
    with tempfile.TemporaryDirectory() as tmp:
        binary = os.path.join(tmp, 'app')
        build_binary(goos, goarch, config.remote.main, binary)
        env_path = os.path.join(tmp, 'env.sh')
        fd = os.open(env_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(env_script(service_environment(base, values, version)))
        service_path = os.path.join(tmp, 'service')
        with open(service_path, 'wb') as f:
            f.write(launchd_plist(label, directory, title) if goos == 'darwin' else systemd_unit(title, directory).encode())
        print_status(f'Copying the binary and env.sh to {machine.name}')
        machine.copy(binary, f'{q}/app.new')
        machine.copy(env_path, f'{q}/env.sh.new')
        machine.copy(service_path, f'{q}/service.new')
        icon_ext = ''
        if goos == 'darwin':
            # the files under fixed names (scp's remote paths are not quoted), named by bundle_script
            contents = f'{q}/{STAGED_BUNDLE}/Contents'
            machine.run(f'set -e\nrm -rf {q}/{STAGED_BUNDLE}\nmkdir -p {contents}/MacOS {contents}/Resources')
            info_path, launcher_path = os.path.join(tmp, 'Info.plist'), os.path.join(tmp, 'launcher')
            with open(info_path, 'wb') as f:
                f.write(info_plist(label, title, version, bool(icon)))
            with open(launcher_path, 'w', encoding='utf-8') as f:
                f.write(launcher_script(directory, title))
            machine.copy(info_path, f'{contents}/Info.plist')
            machine.copy(launcher_path, f'{contents}/MacOS/launcher')
            if icon:
                icon_ext = os.path.splitext(icon)[1].lower()
                machine.copy(icon, f'{contents}/Resources/source{icon_ext}')
    machine.run(f'set -e\ncd {q}\nchmod 600 env.sh.new && mv env.sh.new env.sh\nchmod 755 app.new')
    if goos == 'darwin':
        print_status(f'Making {title}.app')
        machine.run(bundle_script(directory, title, icon_ext))
    print_status(f'Restarting {label}')
    bundle = install_bundle_script(directory, title) + '\n' if goos == 'darwin' else ''
    machine.run(f'set -e\ncd {q}\nmv app.new app\n' + bundle + restart_script(goos, label, directory, f'{q}/service.new'))
    check_running(machine, goos, label, directory)
    print_status(f'{title} {version} runs on {machine.name} ({label}; logs: {directory}/logs/app.log)')
