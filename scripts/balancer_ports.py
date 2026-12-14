"""The TCP ports the balancer publishes for the projects' nodes (deploy.json go.ports with
go.transport "node"; proxy `ports`, proxy/ports.go).

The balancer is shared, so its published ports are those of every project. Each project
registers its ports in a file next to its proxy file: ``<sites dir>/<project>.ports``, one port
per line (the proxy reads only *.yaml). The balancer's compose file and, in production, its
running service publish 80, 443 and the union of the registered ports. Changing them restarts
the balancer (a few seconds for every site), so it happens only when the set changes.
"""
import os
import shlex

from scripts.compose.services import PROD_PROXY_SITES_DIR
from scripts.constants import project_env
from scripts.deploy_config import DeployConfig

SUFFIX = '.ports'
BALANCER_SERVICE = 'balancer_proxy'
OWN_PORTS = (80, 443)


def file_name() -> str:
    return project_env.project_name + SUFFIX


def project_ports(config: DeployConfig) -> list[int]:
    """The ports the balancer serves for this project."""
    if not config.go_node:
        return []
    return sorted(mapping.published for mapping in config.go.ports)


def file_content(ports: list[int]) -> str:
    return ''.join(f'{port}\n' for port in ports)


def parse(text: str) -> set[int]:
    """Ports of registry files (concatenated); anything else is ignored."""
    ports = set()
    for word in text.split():
        if word.isdigit() and 1 <= int(word) <= 65535 and int(word) not in OWN_PORTS:
            ports.add(int(word))
    return ports


# Dev: the files in the local proxy config directory.

def register_dev(config: DeployConfig) -> None:
    path = os.path.join(project_env.proxy_config_dir, file_name())
    ports = project_ports(config)
    if ports:
        os.makedirs(project_env.proxy_config_dir, exist_ok=True)
        with open(path, 'w', encoding='utf-8') as f:
            f.write(file_content(ports))
    elif os.path.exists(path):
        os.remove(path)


def registered_dev() -> tuple[int, ...]:
    directory = project_env.proxy_config_dir
    if not os.path.isdir(directory):
        return ()
    text = ''
    for name in sorted(os.listdir(directory)):
        if name.endswith(SUFFIX) and not name.startswith('.'):
            with open(os.path.join(directory, name), encoding='utf-8') as f:
                text += f.read() + '\n'
    return tuple(sorted(parse(text)))


# Production: the files on the server, the published ports of the running service.

def registered_prod() -> tuple[int, ...]:
    from scripts.helpers import remote_command_output
    return tuple(sorted(parse(remote_command_output(f'cat {PROD_PROXY_SITES_DIR}/*{SUFFIX} 2>/dev/null || true'))))


def published_prod() -> set[int]:
    from scripts.helpers import remote_command_output
    output = remote_command_output(
        f"docker service inspect {BALANCER_SERVICE} "
        "--format '{{range .Endpoint.Spec.Ports}}{{.PublishedPort}} {{end}}' 2>/dev/null || true"
    )
    return parse(output)


def update_flags(published: set[int], wanted: set[int]) -> list[str]:
    """`docker service update` flags that make the published ports the wanted ones."""
    flags = [f'--publish-add published={port},target={port},protocol=tcp,mode=host' for port in sorted(wanted - published)]
    flags += [f'--publish-rm {port}' for port in sorted(published - wanted)]
    return flags


def register_prod(config: DeployConfig) -> None:
    """Writes this project's ports file on the server and publishes the union of the registered
    ports on the running balancer (removing the ports nobody registers any more)."""
    from scripts.helpers import run_remote_commands
    from scripts.printing import print_status
    path = shlex.quote(f'{PROD_PROXY_SITES_DIR}/{file_name()}')
    ports = project_ports(config)
    if ports:
        run_remote_commands([f'mkdir -p {PROD_PROXY_SITES_DIR}', f'printf %s {shlex.quote(file_content(ports))} > {path}'], check=True)
    else:
        run_remote_commands([f'rm -f {path}'], check=True)
    flags = update_flags(published_prod(), set(registered_prod()))
    if not flags:
        return
    print_status(f'Publishing the balancer ports of the nodes (the balancer restarts): {" ".join(flags)}')
    run_remote_commands([f'docker service update --quiet --detach=false {" ".join(flags)} {BALANCER_SERVICE}'], check=True)
