"""The message bus of the balancer (proxy/bus.go) for a project with deploy.json ``bus.enabled``.

The proxy listens on BUS_PORT of its networks (never published: prodnet in production, devnet in
dev, where it is the service / container ``proxy``). The project's backends get ``BUS_URL`` and
connect with ``BUS_TOKEN``: a random token generated once into the env file (env.dev / env.prod,
like the other secrets of the containers). The project's proxy config file gets the client
``PROJECT_NAME`` with the SHA-256 of the token only, allowed to publish and subscribe to its own
namespace ``PROJECT_NAME.*``: the proxy refuses any other channel, so the projects never see each
other's messages.
"""
import hashlib
import os
import secrets

BUS_HOST = 'proxy'
BUS_PORT = 7070
BUS_URL = f'ws://{BUS_HOST}:{BUS_PORT}/bus'
TOKEN_VAR = 'BUS_TOKEN'


def ensure_token(env_file: str) -> str:
    """BUS_TOKEN of the loaded environment, else of the env file itself; generated into the file
    only when the file has none. A token the file has is never replaced: the running containers
    and the balancer's config use it (a new one would lock them out until the next config upload)."""
    token = os.environ.get(TOKEN_VAR, '')
    if token:
        return token
    from scripts.env_files import parse_env_file
    if os.path.isfile(env_file):
        token = parse_env_file(env_file).get(TOKEN_VAR, '')
        if token:
            os.environ[TOKEN_VAR] = token
            return token
    from scripts.helpers import save_env_option
    from scripts.printing import print_status
    token = secrets.token_urlsafe(32)
    save_env_option(TOKEN_VAR, token, env_file=env_file, create=True)
    print_status(f'Generated {TOKEN_VAR} into {os.path.basename(env_file)} (the message bus of the balancer)')
    return token


def token_sha256(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def bus_section(project_name: str, token: str) -> dict:
    """The ``bus`` section of the project's proxy config file."""
    namespace = [f'{project_name}.*']
    return {'clients': [{
        'name': project_name,
        'token_sha256': token_sha256(token),
        'publish': namespace,
        'subscribe': namespace,
    }]}


def project_bus_section(env_file: str) -> dict | None:
    """The project's ``bus`` section (the token generated when missing), None without deploy.json bus."""
    from scripts.constants import project_env
    from scripts.deploy_config import get_deploy_config
    if not get_deploy_config().bus_enabled:
        return None
    return bus_section(project_env.project_name, ensure_token(env_file))


def bus_environment() -> dict[str, str]:
    """Environment of the backends of a project using the bus (the token comes from its env file)."""
    return {'BUS_URL': BUS_URL}
