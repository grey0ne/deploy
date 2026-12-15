"""`pc e2e [playwright test args]`: the project's browser tests (Playwright, ``<project>/e2e/``),
the same way in every project.

The tests run in a container of Playwright's image (the version pinned in ``e2e/package.json``,
nothing installed on the host) with NSS's certutil added (``docker/Dockerfile.playwright``, built
once per version as ``deploy-playwright:v<version>``, shared by the projects). The dev site is the
host's balancer, reached through ``host-gateway`` for every dev domain of the project; its
certificates (self-signed, made and trusted on the host by ``dev_balancer``) are trusted inside the
container too (``e2e/container.sh``): Chromium and WebKit check the dev site's certificate as the
host's browsers do, Node (the tests' own requests) through ``NODE_EXTRA_CA_CERTS``. Playwright's
Firefox reads no store but its own profile: a project keeps ``ignoreHTTPSErrors`` for it on dev.

``E2E_BASE_URL`` (default ``https://$PROJECT_DOMAIN``) chooses the site: a production URL runs the
same tests against production (``--grep @smoke``), without the dev hosts and certificates.

The project's own preparation (dev sessions, fixtures, a reset of the tests' data) is
``e2e/prepare.sh``, when it exists: run with bash from the project root before the tests, with
``E2E_BASE_URL`` and ``E2E_DEV`` (``1`` for the dev site) exported; every line it prints to stdout
is ``E2E_<NAME>=<value>``, a variable for the tests (its other output goes to stderr). The
``E2E_*`` variables of the environment (env.dev, the shell) reach the tests as well, and ``CI``.
The dependencies live in the docker volume ``<PROJECT_NAME>-e2e-node-modules``, installed again
when package.json or package-lock.json changes.
"""
import json
import os
import re
import subprocess
import sys
from urllib.parse import urlsplit

from scripts.constants import project_env
from scripts.dev_balancer import _cert_paths, dev_cert_targets
from scripts.errors import UsageError
from scripts.paths import PROJECT_DIR

DEPLOY_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
E2E_DIR = os.path.join(PROJECT_DIR, 'e2e')
PREPARE_SCRIPT = os.path.join(E2E_DIR, 'prepare.sh')
DOCKERFILE = os.path.join(DEPLOY_DIR, 'docker', 'Dockerfile.playwright')
CONTAINER_SCRIPT = os.path.join(DEPLOY_DIR, 'scripts', 'e2e', 'container.sh')
IMAGE = 'deploy-playwright'
# Where the container finds the certificates and its script.
CERTS_MOUNT = '/certs'
SCRIPT_MOUNT = '/deploy-e2e/container.sh'
NODE_CA_BUNDLE = '/etc/ssl/certs/ca-certificates.crt'

_VERSION = re.compile(r'^\d+\.\d+\.\d+$')
_VARIABLE = re.compile(r'^(E2E_[A-Z0-9_]+)=(.*)$')


def playwright_version(e2e_dir: str = E2E_DIR) -> str:
    """The exact version of @playwright/test in e2e/package.json: the image's tag."""
    path = os.path.join(e2e_dir, 'package.json')
    try:
        with open(path, encoding='utf-8') as handle:
            package = json.load(handle)
    except FileNotFoundError:
        raise UsageError(f'No {os.path.relpath(path, PROJECT_DIR)}: the project has no browser tests') from None
    version = ''
    for section in ('devDependencies', 'dependencies'):
        version = package.get(section, {}).get('@playwright/test', '') or version
    if not _VERSION.match(version):
        raise UsageError(f'e2e/package.json: @playwright/test must be an exact version (x.y.z), not {version!r}')
    return version


def base_url() -> str:
    return os.environ.get('E2E_BASE_URL') or f'https://{project_env.project_domain}'


def dev_domains() -> list[str]:
    return [domain for _, domain in dev_cert_targets()]


def dev_certificates() -> list[tuple[str, str]]:
    """(name, path) of the project's dev certificates that exist."""
    found = []
    for name, _ in dev_cert_targets():
        cert, _key = _cert_paths(name)
        if os.path.isfile(cert):
            found.append((name, cert))
    return found


def parse_prepared(output: str) -> dict[str, str]:
    """The variables e2e/prepare.sh printed: every non-empty line is E2E_<NAME>=<value>."""
    variables = {}
    for line in output.splitlines():
        if not line.strip():
            continue
        match = _VARIABLE.match(line)
        if not match:
            raise UsageError(f'e2e/prepare.sh printed {line!r}: stdout is for E2E_<NAME>=<value> lines only '
                             '(other output goes to stderr)')
        variables[match.group(1)] = match.group(2)
    return variables


def prepare(url: str, dev: bool) -> dict[str, str]:
    if not os.path.isfile(PREPARE_SCRIPT):
        return {}
    env = {**os.environ, 'E2E_BASE_URL': url, 'E2E_DEV': '1' if dev else '0'}
    result = subprocess.run(['bash', PREPARE_SCRIPT], cwd=PROJECT_DIR, env=env, check=True,
                            stdout=subprocess.PIPE, text=True)
    return parse_prepared(result.stdout)


def ensure_image(version: str) -> str:
    """deploy-playwright:v<version>: Playwright's image with certutil, built when missing."""
    image = f'{IMAGE}:v{version}'
    if subprocess.run(['docker', 'image', 'inspect', image], stdout=subprocess.DEVNULL,
                      stderr=subprocess.DEVNULL).returncode != 0:
        subprocess.run(['docker', 'build', '-q', '-t', image, '--build-arg', f'PLAYWRIGHT_VERSION={version}',
                        '-f', DOCKERFILE, os.path.dirname(DOCKERFILE)], check=True, stdout=subprocess.DEVNULL)
    return image


def docker_args(*, image: str, url: str, dev: bool, variables: dict[str, str], certificates: list[tuple[str, str]],
                domains: list[str], args: list[str], tty: bool) -> list[str]:
    """The docker run of the tests."""
    cmd = ['docker', 'run', '--rm', '--init', '--ipc=host']
    if tty:
        cmd.append('-t')
    cmd += ['-v', f'{E2E_DIR}:/e2e', '-v', f'{project_env.project_name}-e2e-node-modules:/e2e/node_modules',
            '-v', f'{CONTAINER_SCRIPT}:{SCRIPT_MOUNT}:ro', '-w', '/e2e']
    env = {'E2E_BASE_URL': url, 'E2E_DEV': '1' if dev else '0', 'NODE_EXTRA_CA_CERTS': NODE_CA_BUNDLE}
    if dev:
        for name, path in certificates:
            cmd += ['-v', f'{path}:{CERTS_MOUNT}/{name}.crt:ro']
        for domain in domains:
            cmd += ['--add-host', f'{domain}:host-gateway']
    passed = {k: v for k, v in os.environ.items() if k.startswith('E2E_') or k == 'CI'}
    for key, value in sorted({**passed, **variables, **env}.items()):
        cmd += ['-e', f'{key}={value}']
    return cmd + [image, 'bash', SCRIPT_MOUNT, *args]


def e2e(args: list[str]) -> None:
    version = playwright_version()
    url = base_url()
    host = urlsplit(url).hostname or ''
    domains = dev_domains()
    dev = host in domains
    variables = prepare(url, dev)
    image = ensure_image(version)
    subprocess.run(docker_args(image=image, url=url, dev=dev, variables=variables,
                               certificates=dev_certificates() if dev else [], domains=domains, args=args,
                               tty=sys.stdout.isatty()), check=True)
