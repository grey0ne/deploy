"""``logrotation`` (also run by initinfra): log size limits of the production server.

Idempotent: a file is written only when its content differs, and a service is restarted only
when its settings changed. The server is shared by every project, so nothing here restarts
Docker or the projects' containers.

- journald: ``SystemMaxUse`` (a drop-in in /etc/systemd/journald.conf.d), journald restarted.
- logrotate: installed when missing (Debian images may lack it: /var/log then grows forever);
  ``maxsize`` for btmp and wtmp, which grow quickly under ssh brute force (monthly rotation only).
- Docker: the default json-file rotation in /etc/docker/daemon.json (merged into the existing
  settings, checked with ``dockerd --validate``). It applies to containers created after the next
  restart of Docker; the projects' services already get rotation from their compose files
  (services.PROD_LOGGING).
"""
import subprocess

from scripts.printing import print_error, print_status

JOURNALD_MAX_USE = '500M'
LOGIN_LOG_MAX_SIZE = '100M'
DOCKER_LOG_OPTS = {'max-size': '50m', 'max-file': '3'}

# Runs on the server as root with its python3 (stdlib only).
SERVER_SCRIPT = r'''
import json, os, shutil, subprocess, sys

JOURNALD = "[Journal]\nSystemMaxUse=__JOURNALD_MAX_USE__\n"
MAXSIZE = "__LOGIN_LOG_MAX_SIZE__"
DOCKER_LOG_OPTS = json.loads('__DOCKER_LOG_OPTS__')
ROOT = os.environ.get("DEPLOY_SERVER_ROOT", "")  # tests run the script on a scratch directory
changes = []


def read(path):
    try:
        with open(ROOT + path) as f:
            return f.read()
    except FileNotFoundError:
        return None


def write(path, content):
    """Write atomically when the content differs; True when it was written."""
    if read(path) == content:
        return False
    os.makedirs(os.path.dirname(ROOT + path), exist_ok=True)
    tmp = ROOT + path + ".deploy-tmp"
    with open(tmp, "w") as f:
        f.write(content)
    os.chmod(tmp, 0o644)
    os.replace(tmp, ROOT + path)
    return True


# journald
if write("/etc/systemd/journald.conf.d/90-deploy.conf", JOURNALD):
    subprocess.run(["systemctl", "restart", "systemd-journald"], check=True)
    changes.append("journald: SystemMaxUse=" + "__JOURNALD_MAX_USE__")

# logrotate, with size limits for the login records
if shutil.which("logrotate") is None:
    subprocess.run(["apt-get", "update", "-qq"], check=True, stdout=subprocess.DEVNULL)
    subprocess.run(["apt-get", "install", "-y", "-qq", "logrotate"], check=True, stdout=subprocess.DEVNULL,
                   env={**os.environ, "DEBIAN_FRONTEND": "noninteractive"})
    changes.append("logrotate installed")
for name in ("btmp", "wtmp"):
    path = "/etc/logrotate.d/" + name
    text = read(path)
    if text is None or "maxsize" in text or "{" not in text:
        continue
    write(path, text.replace("{", "{\n    maxsize " + MAXSIZE, 1))
    if subprocess.run(["logrotate", "--debug", ROOT + path], capture_output=True).returncode != 0:
        write(path, text)
        sys.exit("logrotate rejected " + path + " with maxsize: restored")
    changes.append("logrotate: " + name + " maxsize " + MAXSIZE)

# Docker default log rotation (no restart); a server without Docker yet (initinfra before
# initprod) gets it at the next run
path = "/etc/docker/daemon.json"
text = read(path)
config = json.loads(text) if text and text.strip() else {}
if shutil.which("dockerd") is None:
    changes.append("docker: not installed yet, run `pc logrotation` after `pc initprod`")
elif config.get("log-driver", "json-file") == "json-file":
    wanted = dict(config)
    wanted["log-driver"] = "json-file"
    wanted["log-opts"] = {**DOCKER_LOG_OPTS, **config.get("log-opts", {})}
    if wanted != config:
        content = json.dumps(wanted, indent=2) + "\n"
        tmp = ROOT + path + ".deploy-check"
        with open(tmp, "w") as f:
            f.write(content)
        check = subprocess.run(["dockerd", "--validate", "--config-file", tmp], capture_output=True, text=True)
        os.remove(tmp)
        if check.returncode != 0:
            sys.exit("dockerd rejected the log settings: " + (check.stderr or check.stdout).strip())
        write(path, content)
        changes.append("docker: json-file " + json.dumps(wanted["log-opts"]) +
                       " for containers created after the next Docker restart (not restarted now)")

for change in changes:
    print(change)
if not changes:
    print("already set up")
'''


def server_script() -> str:
    import json
    return (SERVER_SCRIPT
            .replace('__JOURNALD_MAX_USE__', JOURNALD_MAX_USE)
            .replace('__LOGIN_LOG_MAX_SIZE__', LOGIN_LOG_MAX_SIZE)
            .replace('__DOCKER_LOG_OPTS__', json.dumps(DOCKER_LOG_OPTS)))


class ServerLogsError(Exception):
    pass


def setup_log_rotation(ssh_target: str | None = None) -> list[str]:
    """Apply the settings on ssh_target (None: the production server); returns what changed."""
    from scripts.server import ssh_command

    result = subprocess.run([*ssh_command(ssh_target), 'python3 -'], input=server_script(), text=True,
                            capture_output=True)
    if result.returncode != 0:
        raise ServerLogsError((result.stderr or result.stdout).strip() or f'exit code {result.returncode}')
    return [line for line in result.stdout.splitlines() if line.strip()]


def logrotation() -> None:
    """dc logrotation"""
    try:
        lines = setup_log_rotation()
    except ServerLogsError as e:
        print_error(f'Log rotation not set up: {e}')
        raise SystemExit(1) from e
    for line in lines:
        print_status(f'Log rotation: {line}')
