"""Project infrastructure scripts: `<project>/infrascripts/*.sh`, run as root on the production
server in name order by `initinfra` (on the chosen droplet) and by `dc infrascripts`.

They prepare the server for one project in ways the generic setup does not: e.g. a mail server
that publishes port 25 needs the host's own MTA off that port. The server is shared by every
project, so a script must touch only what its project needs and be idempotent (it runs again on
every initinfra / infrascripts). Each script is sent over ssh to `bash -s` with PROJECT_NAME and
PROJECT_DOMAIN exported; the first failing script stops the run. Docker may be missing on a new
droplet (initinfra runs before initprod).
"""
import os
import shlex
import subprocess
from collections.abc import Callable

from scripts.paths import INFRA_SCRIPTS_DIR


class InfraScriptError(Exception):
    pass


def find_scripts(directory: str = INFRA_SCRIPTS_DIR) -> list[str]:
    """Paths of the `*.sh` files of the directory in name order ([] without the directory)."""
    if not os.path.isdir(directory):
        return []
    names = sorted(name for name in os.listdir(directory)
                   if name.endswith('.sh') and os.path.isfile(os.path.join(directory, name)))
    return [os.path.join(directory, name) for name in names]


def script_input(script: str, env: dict[str, str]) -> str:
    """The script with the variables exported in front of it."""
    exports = ''.join(f'export {key}={shlex.quote(value)}\n' for key, value in env.items())
    return exports + script


def run_infra_scripts(ssh_target: str | None, env: dict[str, str], directory: str = INFRA_SCRIPTS_DIR,
                      run: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> int:
    """Runs the scripts on ssh_target (None: the production server); returns how many ran. Raises
    InfraScriptError on a failure."""
    from scripts.server import ssh_command

    scripts = find_scripts(directory)
    for path in scripts:
        name = os.path.relpath(path, os.path.dirname(directory))
        print(f'Infra script {name} on {ssh_command(ssh_target)[-1]}', flush=True)
        with open(path, encoding='utf-8') as f:
            script = f.read()
        # Output is not captured: the script reports its own progress
        result = run([*ssh_command(ssh_target), 'bash -s'], input=script_input(script, env), text=True)
        if result.returncode != 0:
            raise InfraScriptError(f'{name} failed with exit code {result.returncode}')
    return len(scripts)


def project_script_env() -> dict[str, str]:
    from scripts.constants import project_env
    return {'PROJECT_NAME': project_env.project_name, 'PROJECT_DOMAIN': project_env.project_domain}


def infrascripts() -> int | None:
    """`dc infrascripts`: run the project's infrastructure scripts on the production server."""
    from scripts.constants import project_env
    if not find_scripts():
        print(f'No infrastructure scripts: {INFRA_SCRIPTS_DIR}/*.sh')
        return None
    try:
        run_infra_scripts(None, project_script_env())
    except InfraScriptError as e:
        print(f'Infra scripts stopped: {e}')
        return 1
    return None
