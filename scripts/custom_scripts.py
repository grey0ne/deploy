"""Project commands: the scripts of ``<project>/custom_scripts/``, run as ``dc <name> [args...]``.

Every regular file whose name does not start with ``.`` or ``_`` is a command named after the file
without its extension (``custom_scripts/protocol.py`` → ``dc protocol``). The first lines of the
file may declare, as comments (``#``, ``//`` or ``--``):

    # dc-description: One line for `dc help`
    # dc-env: dev | prod | none      (env files loaded before the run; default none)

``.py`` files run with the interpreter of ``dc`` (python3.15, standard library), ``.sh`` files with
bash, anything else must be executable (shebang). The script runs from the project root, gets the
remaining arguments and, with ``dc-env``, the variables of that environment (``prod`` includes the
deploy credentials of ``~/environment/env.deploy``, like every production command). Its exit code
is the exit code of ``dc``. A script cannot replace a command of this module: the name is refused.
"""
import os
import re
import subprocess
import sys
from dataclasses import dataclass

from scripts.env_files import EnvKind
from scripts.errors import UsageError
from scripts.paths import PROJECT_DIR

CUSTOM_SCRIPTS_DIR = os.path.join(PROJECT_DIR, 'custom_scripts')

# Metadata is read from the first lines only: a script's body never changes its command.
HEADER_LINES = 30
_META = re.compile(r'^\s*(?:#|//|--)\s*dc-(description|env)\s*:\s*(.*?)\s*$')
_NAME = re.compile(r'^[a-z][a-z0-9_-]*$')
_ENVS: dict[str, EnvKind | None] = {'dev': 'dev', 'prod': 'prod', 'none': None}


@dataclass(frozen=True, slots=True)
class CustomScript:
    name: str
    path: str
    description: str
    env: EnvKind | None
    # Why the script cannot run (bad name or metadata); shown by help, raised on use.
    problem: str = ''

    def argv(self) -> list[str]:
        if self.path.endswith('.py'):
            return [sys.executable, self.path]
        if self.path.endswith('.sh'):
            return ['bash', self.path]
        return [self.path]


def _read_header(path: str) -> dict[str, str]:
    meta: dict[str, str] = {}
    try:
        with open(path, encoding='utf-8', errors='replace') as handle:
            for _, line in zip(range(HEADER_LINES), handle):
                match = _META.match(line)
                if match and match.group(1) not in meta:
                    meta[match.group(1)] = match.group(2)
    except OSError as exc:
        meta['error'] = str(exc)
    return meta


def parse_script(path: str) -> CustomScript:
    filename = os.path.basename(path)
    name = os.path.splitext(filename)[0]
    meta = _read_header(path)
    problems = []
    if 'error' in meta:
        problems.append(f'unreadable: {meta["error"]}')
    if not _NAME.match(name):
        problems.append('the name must match [a-z][a-z0-9_-]*')
    env_value = meta.get('env', 'none').lower()
    if env_value not in _ENVS:
        problems.append(f'dc-env must be dev, prod or none, not {env_value!r}')
    if not filename.endswith(('.py', '.sh')) and not os.access(path, os.X_OK):
        problems.append('not executable (chmod +x, with a shebang) and not .py/.sh')
    return CustomScript(
        name=name,
        path=path,
        description=meta.get('description') or '(no description: add a "dc-description:" comment)',
        env=_ENVS.get(env_value),
        problem='; '.join(problems),
    )


def discover(directory: str = CUSTOM_SCRIPTS_DIR) -> list[CustomScript]:
    """The project's scripts, sorted by name; an absent directory means none."""
    if not os.path.isdir(directory):
        return []
    scripts = []
    seen: set[str] = set()
    for filename in sorted(os.listdir(directory)):
        path = os.path.join(directory, filename)
        if filename.startswith(('.', '_')) or not os.path.isfile(path):
            continue
        script = parse_script(path)
        if script.name in seen:
            script = CustomScript(script.name, path, script.description, script.env,
                                  problem='another file has the same name')
        seen.add(script.name)
        scripts.append(script)
    return scripts


def find(name: str, directory: str = CUSTOM_SCRIPTS_DIR) -> CustomScript | None:
    for script in discover(directory):
        if script.name == name:
            return script
    return None


def run(args: list[str]) -> None:
    """Handler of the dc command: ``args`` is the script name and its arguments."""
    name, rest = args[0], args[1:]
    script = find(name)
    if script is None:
        raise UsageError(f'No script custom_scripts/{name}.*')
    if script.problem:
        raise UsageError(f'custom_scripts/{os.path.basename(script.path)}: {script.problem}')
    subprocess.run(script.argv() + rest, cwd=PROJECT_DIR, check=True)
