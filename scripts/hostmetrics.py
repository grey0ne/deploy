"""hostmetrics: the metrics of the server and of its containers (deploy/hostmetrics, a Go program in
place of node_exporter + cAdvisor), one per node and shared by every project like the balancer.

It reads the host's /proc, cgroups, filesystems and the containers' config.v2.json read-only (no
Docker socket) and serves the Prometheus text format on port 9100 of the shared network — never
routed by the proxy. The metrics project's VictoriaMetrics scrapes `hostmetrics:9100`; the metrics
project's app reads the containers' logs from `POST hostmetrics:9100/logs` (its cursor kept there).

Like the balancer: the image `<registry>/<namespace>/deploy-hostmetrics:<HOSTMETRICS_VERSION>` is
built and pushed once per version (its sources are fingerprinted, proxy_image.py), and `deployprod`
of any project rolls it out (the stack `hostmetrics`, global mode) only when the server runs no
hostmetrics or an older version: a project with an older deploy submodule never downgrades it.
Production only: dev machines have no metrics worth keeping. Bump HOSTMETRICS_VERSION with every
change of deploy/hostmetrics.
"""
import os

from scripts import proxy_image, proxy_version
from scripts.compose.services import PROD_LOGGING
from scripts.compose.yaml_dump import dump_yaml
from scripts.constants import DEPLOY_DIR, project_env
from scripts.paths import GENERATED_COMPOSE_DIR
from scripts.printing import print_status

HOSTMETRICS_VERSION = '0.2.0'
HOSTMETRICS_DIR = os.path.join(DEPLOY_DIR, 'hostmetrics')
HOSTMETRICS_PORT = 9100
# The service's name on prodnet: the scrape target is `hostmetrics:9100`
HOSTMETRICS_HOST = 'hostmetrics'
STACK = 'hostmetrics'
PROD_DIR = '/app/hostmetrics'
SOURCES = ('deploy/hostmetrics', 'HOSTMETRICS_VERSION in deploy/scripts/hostmetrics.py')


def _bind(source: str, target: str, propagation: str = '') -> dict:
    mount: dict = {'type': 'bind', 'source': source, 'target': target, 'read_only': True}
    if propagation:
        mount['bind'] = {'propagation': propagation}
    return mount


# Read-only views of the host; / with rslave so filesystems mounted later are seen too
MOUNTS = (
    _bind('/proc', '/host/proc'),
    _bind('/sys', '/host/sys'),
    _bind('/', '/host/root', 'rslave'),
    _bind('/var/lib/docker/containers', '/host/docker/containers'),
)


def prod_image() -> str:
    return f'{project_env.registry_hostname}/{project_env.registry_namespace}/deploy-hostmetrics:{HOSTMETRICS_VERSION}'


def build_prod_compose() -> dict:
    return {
        'services': {
            HOSTMETRICS_HOST: {
                'image': prod_image(),
                'volumes': [dict(m) for m in MOUNTS],
                'networks': ['prodnet'],
                'deploy': {'mode': 'global'},
                'logging': dict(PROD_LOGGING),
            },
        },
        'networks': {'prodnet': {'name': 'prodnet', 'external': True}},
    }


def _write(filename: str, data: dict) -> str:
    os.makedirs(GENERATED_COMPOSE_DIR, exist_ok=True)
    path = os.path.join(GENERATED_COMPOSE_DIR, filename)
    with open(path, 'w', encoding='utf-8') as f:
        f.write(dump_yaml(data))
    return path


# --- production


def plan_image() -> proxy_image.ProxyPlan:
    """Whether the image of HOSTMETRICS_VERSION must be built and pushed (after the registry login)."""
    plan = proxy_image.plan_publish(prod_image(), HOSTMETRICS_DIR, SOURCES)
    print_status(f'hostmetrics image: {plan.reason}' + ('' if plan.publish else ', not rebuilt'))
    return plan


def build_image(plan: proxy_image.ProxyPlan) -> None:
    from scripts.commands import build_image as build
    from scripts.nextjs_image import FINGERPRINT_LABEL
    if not plan.publish:
        return
    if proxy_image.local_image_is_current(plan):
        print_status(f'Reusing the local {plan.image} built from the same sources')
        return
    build('hostmetrics', f'{HOSTMETRICS_DIR}/Dockerfile', HOSTMETRICS_DIR, image=plan.image,
          extra_args=['--label', f'{FINGERPRINT_LABEL}={plan.fingerprint}',
                      '--build-arg', f'VERSION={HOSTMETRICS_VERSION}'])


def push_image(plan: proxy_image.ProxyPlan) -> None:
    from scripts.helpers import run_command
    if plan.publish:
        run_command(f'docker push {plan.image}')


def deployed_image() -> str | None:
    """Image of the running hostmetrics service without its digest; None when there is none."""
    from scripts.helpers import remote_command_output
    output = remote_command_output(
        f"docker service inspect {STACK}_{HOSTMETRICS_HOST} --format '{{{{.Spec.TaskTemplate.ContainerSpec.Image}}}}' "
        "2>/dev/null || true"
    ).strip()
    return output.split('@')[0] if output else None


def ensure() -> None:
    """Roll out HOSTMETRICS_VERSION when the server runs none or an older one (never downgrades)."""
    from scripts.commands import copy_to_remote, update_swarm
    from scripts.helpers import run_remote_commands
    deployed = deployed_image()
    if proxy_version.is_newer(deployed, prod_image()):
        print_status(f'hostmetrics runs {deployed}, newer than {prod_image()} of this deploy version: kept')
        return
    if not proxy_version.needs_update(deployed, prod_image()):
        return
    print_status(f'Starting hostmetrics {prod_image()}' + (f' (was {deployed})' if deployed else ''))
    path = _write('prod_hostmetrics.yml', build_prod_compose())
    run_remote_commands([f'mkdir -p {PROD_DIR}'], check=True)
    copy_to_remote(path, f'{PROD_DIR}/compose.yml')
    update_swarm(f'{PROD_DIR}/compose.yml', STACK, prod_image().rsplit(':', 1)[0], prune=True)
