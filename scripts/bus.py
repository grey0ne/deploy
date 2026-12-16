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
# A Go backend with go.transport "node" connects here with the same token (go_utils nodex).
NODE_URL = f'http://{BUS_HOST}:{BUS_PORT}/node'
# go.transport "remote" in production: a machine outside the server, over the public HTTPS listener
# of the project's domain (proxy RemoteNodePath).
REMOTE_NODE_PATH = '/_grey/node'
# nodex creates it once the node first served (NODE_READY_FILE): the container's healthcheck.
NODE_READY_FILE = '/tmp/node-ready'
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


def bus_section(project_name: str, token: str, remote_nodes: bool = False) -> dict:
    """The ``bus`` section of the project's proxy config file; ``remote_nodes``: its nodes may
    connect from another machine (go.transport "remote", proxy 0.9.0+)."""
    namespace = [f'{project_name}.*']
    client: dict = {
        'name': project_name,
        'token_sha256': token_sha256(token),
        'publish': namespace,
        'subscribe': namespace,
    }
    if remote_nodes:
        client['remote_nodes'] = True
    return {'clients': [client]}


def project_bus_section(env_file: str) -> dict | None:
    """The project's ``bus`` section (the token generated when missing), None when the project has
    no client at the balancer (neither deploy.json bus nor a Go node)."""
    from scripts.constants import project_env
    from scripts.deploy_config import get_deploy_config
    config = get_deploy_config()
    if not config.bus_client:
        return None
    return bus_section(project_env.project_name, ensure_token(env_file), remote_nodes=config.go_remote)


def bus_environment() -> dict[str, str]:
    """Environment of the backends of a project using the bus (the token comes from its env file)."""
    return {'BUS_URL': BUS_URL}


def node_environment() -> dict[str, str]:
    """Environment of a Go backend that is a node of the balancer (the token is BUS_TOKEN)."""
    return {'NODE_URL': NODE_URL, 'NODE_READY_FILE': NODE_READY_FILE}


def node_healthcheck() -> dict:
    """Healthy once the node first served: a rolling update starts the new task, waits for it to
    register at the balancer, then stops the old one (which drains). Every check is a process
    started in the container (Docker has no other kind), so they are frequent only while the
    task starts (start_interval, Docker 25+); afterwards the file never goes away and an hourly
    check costs nothing. A node that never registers stays unhealthy: the update pauses and the
    old task keeps serving."""
    return {
        'test': ['CMD', 'test', '-f', NODE_READY_FILE],
        'start_period': '60s',
        'start_interval': '1s',
        'interval': '1h',
        'timeout': '2s',
        'retries': 3,
    }
