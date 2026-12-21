import copy
import os

from scripts.constants import (
    COMPOSE_DIR,
    DEPLOY_DIR,
    DJANGO_DATA_DIR,
    DJANGO_DIR,
    FASTAPI_BUILD_CONTEXT,
    GO_DIR,
    NEXTJS_DIR,
    PROJECT_DIR,
    project_env,
)
from scripts.compose.fastapi_image import DEV_DOCKERFILE, FASTAPI_PORT, uvicorn_command
from scripts.compose.go_image import DEV_DOCKERFILE as GO_DEV_DOCKERFILE, DEV_SOURCE_DIR as GO_SOURCE_DIR, GO_PORT
from scripts.bus import BUS_PORT, bus_environment, node_environment, node_healthcheck
from scripts.deploy_config import BackendName, ContainerConfig, DeployConfig, PortMapping

DJANGO_PORT = 8000
NEXTJS_PORT = 3000
# Listen address of the spa dev server in its container (the proxy reaches it over devnet)
SPA_DEV_HOST = '0.0.0.0'
BACKEND_PORTS: dict[BackendName, int] = {'django': DJANGO_PORT, 'fastapi': FASTAPI_PORT, 'go': GO_PORT}

GENERATED_DIR = os.path.join(COMPOSE_DIR, 'generated')
DOCKER_SOCKET = '/var/run/docker.sock'

MINIO_IMAGE = 'minio/minio:RELEASE.2025-09-07T16-13-09Z'
POSTGRES_IMAGE = 'postgres:16.15-alpine'
REDIS_IMAGE = 'redis:8.10.3-alpine'
CENTRIFUGO_IMAGE = 'centrifugo/centrifugo:v6.10.2'

# The reverse proxy (deploy/proxy). Dev: built locally by `pc up` when the tag is missing.
# Production: built locally and pushed with the project images; the name has no project in it,
# so every project of the registry namespace refers to the same balancer image. Bump the version
# with every change of deploy/proxy: dev rebuilds only a missing tag, deployprod rolls out a new one.
PROXY_VERSION = '0.10.0'
DEV_PROXY_IMAGE = f'deploy-proxy:{PROXY_VERSION}'
# The balancer's metrics (GET /metrics, Prometheus text) on its networks only, never published:
# the metrics project scrapes `proxy:9090` over prodnet. Reserved for the nodes' ports (proxy/ports_config.go).
PROXY_METRICS_PORT = 9090
PROXY_DIR = os.path.join(DEPLOY_DIR, 'proxy')
PROD_BALANCER_DIR = '/app/balancer'
# Site files of all projects on the server, one per project
PROD_PROXY_SITES_DIR = f'{PROD_BALANCER_DIR}/sites'
# Let's Encrypt account and certificates
PROD_PROXY_ACME_DIR = f'{PROD_BALANCER_DIR}/acme'
# Where go.tls_certs mounts the certificates in the Go container
GO_CERTS_MOUNT = '/certs'


def _env_files_dev() -> list[str]:
    return [
        f'{PROJECT_DIR}/environment/env.base',
        f'{PROJECT_DIR}/environment/env.dev',
    ]


def _env_files_prod() -> list[str]:
    name = project_env.project_name
    return [
        f'/app/{name}/env.base',
        f'/app/{name}/env',
    ]


def dev_django_service(config: DeployConfig) -> dict:
    name = project_env.project_name
    service: dict = {
        'domainname': f'{name}-django',
        'image': f'{name}-django',
        'container_name': f'{name}-django',
        'build': {
            'context': DJANGO_DIR,
            'dockerfile': f'{PROJECT_DIR}/deploy/docker/Dockerfile.djangodev',
            'args': {'PYTHON_IMAGE': config.django.python_image},
        },
        'env_file': _env_files_dev(),
        'volumes': [
            f'{DJANGO_DIR}:/app/src',
            f'{DJANGO_DATA_DIR}:/app/backend_data',
        ],
        'networks': ['app', 'devnet'],
    }
    return service


def dev_fastapi_service(config: DeployConfig) -> dict:
    name = project_env.project_name
    fastapi = config.fastapi
    volumes = [f'{PROJECT_DIR}/{package}:/deps/{package}' for package in fastapi.packages]
    if fastapi.docker_socket:
        volumes.append(f'{DOCKER_SOCKET}:{DOCKER_SOCKET}')
    return {
        'domainname': f'{name}-fastapi',
        'image': f'{name}-fastapi',
        'container_name': f'{name}-fastapi',
        'build': {
            'context': FASTAPI_BUILD_CONTEXT,
            'dockerfile': DEV_DOCKERFILE,
        },
        'env_file': _env_files_dev(),
        'volumes': volumes,
        # Services on the host (e.g. a local LLM server); built in on Docker Desktop, needed on Linux.
        'extra_hosts': ['host.docker.internal:host-gateway'],
        'networks': ['app', 'devnet'],
    }


def _go_tls_environment(dev: bool) -> dict:
    """Where the Go server finds the certificate of PROJECT_DOMAIN (go.tls_certs).

    Dev: the PEM files of the dev balancer. Production: the autocert cache of the proxy, a file
    named after the domain with the private key and the certificate chain (renewed by the proxy;
    the server rereads it).
    """
    if dev:
        name = project_env.project_name
        return {
            'TLS_CERT_FILE': f'{GO_CERTS_MOUNT}/{name}.crt',
            'TLS_KEY_FILE': f'{GO_CERTS_MOUNT}/{name}.key',
        }
    return {'TLS_ACME_CACHE_DIR': GO_CERTS_MOUNT, 'TLS_DOMAIN': project_env.project_domain}


def _dev_port(mapping: PortMapping) -> str:
    return f'{mapping.published}:{mapping.target}'


# A node's stop grace period (prod_go_service).
GO_NODE_STOP_GRACE = '30s'


def dev_go_service(config: DeployConfig) -> dict:
    name = project_env.project_name
    go = config.go
    service: dict = {
        'domainname': f'{name}-go',
        'image': f'{name}-go',
        'container_name': f'{name}-go',
        'build': {'context': GO_DIR, 'dockerfile': GO_DEV_DOCKERFILE},
        'env_file': _env_files_dev(),
        'volumes': [
            f'{GO_DIR}:{GO_SOURCE_DIR}',
            # Module and build caches survive container recreation
            'go-cache:/root/.cache',
            'go-mod:/go/pkg/mod',
        ],
        'networks': ['app', 'devnet'],
        # go_utils db.Service: dev has no migrate step, so `serve` applies the migrations itself
        # (production: deployprod runs go.migrate_command, serve refuses an outdated schema).
        'environment': {'DATABASE_MIGRATE_ON_START': 'true'},
    }
    if go.ports and not config.go_node:  # a node's ports are the balancer's
        service['ports'] = [_dev_port(mapping) for mapping in go.ports]
    if go.tls_certs:
        service['volumes'].append(f'{project_env.ssl_certs_dir}:{GO_CERTS_MOUNT}:ro')
        service['environment'].update(_go_tls_environment(dev=True))
    if config.go_node:
        service['environment'].update(node_environment())
    return service


def backend_internal_url(backend: BackendName) -> str:
    name = project_env.project_name
    return f'http://{name}-{backend}:{BACKEND_PORTS[backend]}'


def _nextjs_backend_environment(config: DeployConfig) -> dict:
    """Backend URL for server-side requests from Next.js; the frontend itself is backend-agnostic."""
    assert config.nextjs.backend is not None
    return {'BACKEND_INTERNAL_URL': backend_internal_url(config.nextjs.backend)}


def dev_nextjs_service(config: DeployConfig) -> dict:
    name = project_env.project_name
    service: dict = {
        'image': f'{name}-nextjs',
        'container_name': f'{name}-nextjs',
        'domainname': f'{name}-nextjs',
        'build': {
            'context': NEXTJS_DIR,
            'dockerfile': f'{PROJECT_DIR}/deploy/docker/Dockerfile.nextjsdev',
        },
        'env_file': _env_files_dev(),
        'volumes': [f'{NEXTJS_DIR}:/app'],
        'networks': ['app', 'devnet'],
    }
    service['environment'] = _nextjs_backend_environment(config)
    return service


def spa_dev_url(config: DeployConfig) -> str:
    return f'http://{project_env.project_name}-spa:{config.spa.port}'


def dev_spa_service(config: DeployConfig) -> dict:
    """The Node dev server of the spa client; production has no such service (the backend image
    embeds the build, see go_image.py)."""
    name = project_env.project_name
    spa = config.spa
    return {
        'image': f'{name}-spa',
        'container_name': f'{name}-spa',
        'domainname': f'{name}-spa',
        'build': {'context': spa.path, 'dockerfile': f'{PROJECT_DIR}/deploy/docker/Dockerfile.spadev'},
        # No env files: the client gets no server secrets.
        'environment': {
            'HOST': SPA_DEV_HOST,
            'PORT': str(spa.port),
            'PUBLIC_DOMAIN': project_env.project_domain,
        },
        'volumes': [f'{spa.path}:/app', 'spa-node-modules:/app/node_modules'],
        'networks': ['app', 'devnet'],
    }


# Dev Postgres and MinIO are shared by every project (like the balancer): one container each on
# devnet, compose project `devshared` (build_dev_shared_compose). `pc up` provisions the project's
# own role + databases (`<name>`, `<name>_test`) and MinIO user (scripts/dev_shared.py); the containers only get the
# superusers. Dev-only credentials, never used in production.
DEV_SHARED_PROJECT = 'devshared'
DEV_POSTGRES_HOST = 'dev-postgres'
DEV_POSTGRES_SUPERUSER = 'postgres'
DEV_POSTGRES_SUPERPASSWORD = 'devpostgres'
# Published on the loopback only, for tests run on the host (`go test` with TEST_DATABASE_URL)
DEV_POSTGRES_HOST_PORT = 55432
DEV_MINIO_HOST = 'dev-minio'
DEV_MINIO_ROOT_USER = 'devminio'
DEV_MINIO_ROOT_PASSWORD = 'devminio-secret'
DEV_MINIO_ENDPOINT = f'http://{DEV_MINIO_HOST}:9000'


def build_dev_shared_compose() -> dict:
    return {
        'name': DEV_SHARED_PROJECT,
        'services': {
            'postgres': {
                'image': POSTGRES_IMAGE,
                'container_name': DEV_POSTGRES_HOST,
                'environment': {
                    'POSTGRES_USER': DEV_POSTGRES_SUPERUSER,
                    'POSTGRES_PASSWORD': DEV_POSTGRES_SUPERPASSWORD,
                },
                'volumes': ['postgres-data:/var/lib/postgresql/data'],
                'ports': [f'127.0.0.1:{DEV_POSTGRES_HOST_PORT}:5432'],
                'networks': ['devnet'],
                'restart': 'unless-stopped',
            },
            'minio': {
                'image': MINIO_IMAGE,
                'container_name': DEV_MINIO_HOST,
                'command': 'server /data --console-address ":9001"',
                'environment': {
                    'MINIO_ROOT_USER': DEV_MINIO_ROOT_USER,
                    'MINIO_ROOT_PASSWORD': DEV_MINIO_ROOT_PASSWORD,
                },
                'volumes': ['minio-data:/data'],
                'networks': ['devnet'],
                'restart': 'unless-stopped',
            },
        },
        'volumes': {
            'postgres-data': {'driver': 'local', 'name': 'dev-postgres-data'},
            'minio-data': {'driver': 'local', 'name': 'dev-minio-data'},
        },
        'networks': {
            'devnet': {'name': 'devnet', 'external': True},
        },
    }


def dev_celery_service() -> dict:
    name = project_env.project_name
    return {
        'image': f'{name}-django',
        'domainname': f'{name}-celery',
        'container_name': f'{name}-celery',
        'command': 'celery --app application.celeryapp worker -E -l info',
        'volumes': [f'{DJANGO_DIR}:/app/src'],
        'env_file': _env_files_dev(),
        'networks': ['app', 'devnet'],
    }


def dev_centrifugo_service() -> dict:
    name = project_env.project_name
    return {
        'image': CENTRIFUGO_IMAGE,
        'container_name': f'{name}-centrifugo',
        'domainname': f'{name}-centrifugo',
        'command': 'centrifugo',
        'env_file': _env_files_dev(),
        'networks': ['app', 'devnet'],
    }


def dev_redis_service() -> dict:
    name = project_env.project_name
    return {
        'image': REDIS_IMAGE,
        'container_name': f'{name}-redis',
        'domainname': f'{name}-redis',
        'volumes': ['redis-data:/data'],
        'networks': ['app', 'devnet'],
    }


def prod_django_service(django_image: str, worker_count: int) -> dict:
    name = project_env.project_name
    return {
        f'{name}-django': {
            'image': django_image,
            'command': (
                f'gunicorn -w {worker_count} -b 0.0.0.0:8000 '
                '-k application.worker.CustomUvicornWorker application.asgi'
            ),
            'networks': ['prodnet'],
            'env_file': _env_files_prod(),
            'volumes': [f'/app/{name}/backend_data:/app/backend_data'],
        },
    }


def prod_fastapi_service(config: DeployConfig, fastapi_image: str) -> dict:
    name = project_env.project_name
    service: dict = {
        'image': fastapi_image,
        'command': ' '.join(
            uvicorn_command(config.fastapi, dev=False, workers=config.fastapi_worker_count)
        ),
        'networks': ['prodnet'],
        'env_file': _env_files_prod(),
    }
    if config.fastapi.docker_socket:
        service['volumes'] = [f'{DOCKER_SOCKET}:{DOCKER_SOCKET}']
    return {f'{name}-fastapi': service}


def prod_go_service(config: DeployConfig, go_image: str) -> dict:
    name = project_env.project_name
    service: dict = {
        'image': go_image,
        'networks': ['prodnet'],
        'env_file': _env_files_prod(),
    }
    if config.go.ports and not config.go_node:  # a node's ports are the balancer's
        service['ports'] = [_node_port(mapping.published, mapping.target) for mapping in config.go.ports]
    if config.go.tls_certs:
        service['volumes'] = [f'{PROD_PROXY_ACME_DIR}:{GO_CERTS_MOUNT}:ro']
        service['environment'] = _go_tls_environment(dev=False)
    if config.go_node:
        service['environment'] = {**service.get('environment', {}), **node_environment()}
        service['healthcheck'] = node_healthcheck()
        # Longer than nodex's drain (25 s): the balancer finishes the node's requests first.
        service['stop_grace_period'] = GO_NODE_STOP_GRACE
        # The new node registers (healthy) before the old one stops and drains: no request is
        # lost (its TCP ports are the balancer's, so two tasks never bind the same port).
        service['deploy'] = {'update_config': {'order': 'start-first'}}
    return {f'{name}-go': service}


def prod_nextjs_service(config: DeployConfig, nextjs_image: str) -> dict:
    name = project_env.project_name
    service: dict = {
        'image': nextjs_image,
        'networks': ['prodnet'],
        'env_file': _env_files_prod(),
    }
    service['environment'] = _nextjs_backend_environment(config)
    return {f'{name}-nextjs': service}


def prod_celery_service(django_image: str) -> dict:
    name = project_env.project_name
    return {
        f'{name}-celery': {
            'image': django_image,
            'command': 'celery --app application.celeryapp worker -E -l info',
            'volumes': [f'/app/{name}/backend_data:/app/backend_data'],
            'env_file': _env_files_prod(),
            'networks': ['prodnet'],
        },
    }


def prod_centrifugo_service() -> dict:
    name = project_env.project_name
    return {
        f'{name}-centrifugo': {
            'image': CENTRIFUGO_IMAGE,
            'command': 'centrifugo',
            'env_file': _env_files_prod(),
            'depends_on': [f'{name}-redis'],
            'networks': ['prodnet'],
        },
    }


def prod_redis_service() -> dict:
    name = project_env.project_name
    return {
        f'{name}-redis': {
            'image': REDIS_IMAGE,
            'networks': ['prodnet'],
        },
    }


# Extra containers of deploy.json `containers` (ContainerConfig): ready-made images, configured
# entirely there. Host `<project>-<name>` in dev and production alike.
def container_host(container: ContainerConfig) -> str:
    return f'{project_env.project_name}-{container.name}'


def container_url_environment(config: DeployConfig) -> dict[str, str]:
    """The `url_env` variables of the containers, for the backends (and celery)."""
    return {c.url_env: f'http://{container_host(c)}:{c.port}' for c in config.containers if c.url_env}


def prod_container_dir(container: ContainerConfig) -> str:
    return f'{project_env.prod_app_path}/{container.name}'


def prod_container_files_dir(container: ContainerConfig, source: str) -> str:
    return f'{prod_container_dir(container)}/files/{source}'


def _literal(value: str) -> str:
    # compose interpolates $VAR in the file: deploy.json values are literal
    return value.replace('$', '$$')


def _container_base(container: ContainerConfig) -> dict:
    service: dict = {'image': container.image}
    if container.command:
        service['command'] = [_literal(a) for a in container.command]
    if container.environment:
        service['environment'] = {k: _literal(v) for k, v in container.environment}
    if container.stop_grace_period:
        service['stop_grace_period'] = container.stop_grace_period
    return service


def dev_container_volume(container: ContainerConfig, volume: str) -> str:
    return f'{container_host(container)}-{volume}'


def dev_container_service(container: ContainerConfig) -> dict:
    service = _container_base(container)
    service['container_name'] = container_host(container)
    if container.env_files:
        service['env_file'] = _env_files_dev()
    mounts = [f'{dev_container_volume(container, v)}:{path}' for v, path in container.volumes]
    mounts += [f'{PROJECT_DIR}/{source}:{path}:ro' for source, path in container.files]
    if mounts:
        service['volumes'] = mounts
    service['networks'] = ['app', 'devnet']
    service['restart'] = 'unless-stopped'
    return service


def prod_container_service(container: ContainerConfig) -> dict:
    service = _container_base(container)
    if container.env_files:
        service['env_file'] = _env_files_prod()
    mounts = [f'{prod_container_dir(container)}/{v}:{path}' for v, path in container.volumes]
    mounts += [f'{prod_container_files_dir(container, source)}:{path}:ro' for source, path in container.files]
    if mounts:
        service['volumes'] = mounts
    service['networks'] = ['prodnet']
    return {container_host(container): service}


def s3_environment(config: DeployConfig, dev: bool) -> dict[str, str]:
    """deploy.json ``s3``: the bucket of each ``S3_*_BUCKET``; in dev also the shared MinIO and the
    project's account there (``pc up`` makes it). In production the endpoint is the default of the
    backends (go_utils blobx: Spaces ams3) and the keys are env.prod's (``pc spaces``)."""
    if not config.s3_buckets:
        return {}
    env = {b.env: b.dev_bucket if dev else b.prod_bucket for b in config.s3_buckets}
    if dev and config.minio_enabled:
        key = f'{project_env.project_name}_minio'
        env |= {'S3_ENDPOINT_URL': DEV_MINIO_ENDPOINT, 'S3_ACCESS_KEY_ID': key, 'S3_SECRET_KEY': key}
    return env


def _with_container_urls(service: dict, config: DeployConfig, dev: bool) -> dict:
    urls = container_url_environment(config)
    if config.bus_enabled:
        urls = {**urls, **bus_environment()}
    urls = {**urls, **s3_environment(config, dev)}
    if urls:
        service['environment'] = {**service.get('environment', {}), **urls}
    return service


def _build_dev_optional_services(config: DeployConfig, services: dict) -> None:
    # postgres and minio are shared (build_dev_shared_compose), started by `pc up` before the project.
    if config.dev_includes_optional('celery'):
        services['celery'] = dev_celery_service()

    if config.dev_includes_optional('centrifugo'):
        services['centrifugo'] = dev_centrifugo_service()

    if config.dev_includes_optional('redis'):
        services['redis'] = dev_redis_service()


def build_dev_compose(config: DeployConfig) -> dict:
    name = project_env.project_name

    services: dict = {}
    if config.django.enabled:
        services['django'] = dev_django_service(config)
    if config.fastapi.enabled:
        services['fastapi'] = dev_fastapi_service(config)
    if config.go.enabled:
        services['go'] = dev_go_service(config)
    if config.nextjs.enabled:
        services['nextjs'] = dev_nextjs_service(config)
    if config.spa.enabled:
        services['spa'] = dev_spa_service(config)

    _build_dev_optional_services(config, services)
    for key in list(services):
        if key in config.backends or key == 'celery':
            _with_container_urls(services[key], config, dev=True)
    for container in config.containers:
        services[container.name] = dev_container_service(container)

    volumes: dict = {}
    for container in config.containers:
        for volume, _ in container.volumes:
            volumes[dev_container_volume(container, volume)] = {
                'driver': 'local', 'name': dev_container_volume(container, volume),
            }
    if config.needs_redis():
        volumes['redis-data'] = {
            'driver': 'local',
            'name': f'{name}-redis-data',
        }
    if config.go.enabled:
        volumes['go-cache'] = {'driver': 'local', 'name': f'{name}-go-cache'}
        volumes['go-mod'] = {'driver': 'local', 'name': f'{name}-go-mod'}
    if config.spa.enabled:
        volumes['spa-node-modules'] = {'driver': 'local', 'name': f'{name}-spa-node-modules'}

    return {
        'name': name,
        'services': services,
        'volumes': volumes,
        'networks': {
            'app': {'name': name},
            'devnet': {'name': 'devnet', 'external': True},
        },
    }


# Rotation of the containers' logs (json-file): without it Docker keeps every line forever.
# Set per service so it applies on the next deploy, without restarting the shared Docker daemon.
PROD_LOGGING = {'driver': 'json-file', 'options': {'max-size': '50m', 'max-file': '3'}}


def with_prod_logging(services: dict) -> dict:
    for service in services.values():
        service.setdefault('logging', copy.deepcopy(PROD_LOGGING))
    return services


def build_prod_compose(
    config: DeployConfig,
    django_image: str = '',
    nextjs_image: str = '',
    fastapi_image: str = '',
    go_image: str = '',
) -> dict:
    services: dict = {}
    if config.django.enabled:
        services.update(prod_django_service(django_image, config.django_worker_count))
    if config.fastapi.enabled:
        services.update(prod_fastapi_service(config, fastapi_image))
    if config.go.enabled:
        services.update(prod_go_service(config, go_image))
    if config.nextjs.enabled:
        services.update(prod_nextjs_service(config, nextjs_image))

    if config.celery_enabled:
        services.update(prod_celery_service(django_image))
    if config.centrifugo_enabled:
        services.update(prod_centrifugo_service())
    if config.needs_redis():
        services.update(prod_redis_service())
    name = project_env.project_name
    for backend in (*config.backends, 'celery'):
        if f'{name}-{backend}' in services:
            _with_container_urls(services[f'{name}-{backend}'], config, dev=False)
    for container in config.containers:
        services.update(prod_container_service(container))

    return {
        'services': with_prod_logging(services),
        'networks': {
            'prodnet': {'name': 'prodnet', 'external': True},
        },
    }


def build_dev_balancer_compose(extra_ports: tuple[int, ...] = ()) -> dict:
    """``extra_ports``: the TCP ports of the projects' nodes (scripts/balancer_ports.py)."""
    return {
        'name': 'balancer',
        'services': {
            'proxy': {
                'image': DEV_PROXY_IMAGE,
                'build': {'context': PROXY_DIR},
                'container_name': 'proxy',
                'command': ['-config', '/config', '-bus', f':{BUS_PORT}', '-metrics', f':{PROXY_METRICS_PORT}'],
                'volumes': [
                    f'{project_env.proxy_config_dir}:/config:ro',
                    f'{project_env.ssl_certs_dir}:/app/ssl:ro',
                ],
                'ports': ['80:80', '443:443', *(f'{port}:{port}' for port in extra_ports)],
                'networks': ['devnet'],
                'restart': 'unless-stopped',
            },
        },
        'networks': {
            'devnet': {'name': 'devnet', 'external': True},
        },
    }


def _node_port(published: int, target: int) -> dict:
    # Host mode instead of the swarm routing mesh: the server sees the real client addresses
    # (the proxy for logs, a mail server for SPF and abuse checks).
    return {'target': target, 'published': published, 'protocol': 'tcp', 'mode': 'host'}


def _host_port(port: int) -> dict:
    return _node_port(port, port)


def prod_proxy_image() -> str:
    return f'{project_env.registry_hostname}/{project_env.registry_namespace}/deploy-proxy:{PROXY_VERSION}'


def build_prod_balancer_compose(extra_ports: tuple[int, ...] = ()) -> dict:
    """``extra_ports``: the TCP ports of the projects' nodes (scripts/balancer_ports.py)."""
    # Logging applies when the balancer is redeployed (a new PROXY_VERSION), never on its own.
    compose = {
        'services': {
            'proxy': {
                'image': prod_proxy_image(),
                'command': [
                    '-config', '/config',
                    '-acme-cache', '/acme',
                    '-acme-email', project_env.acme_email,
                    # The message bus and the metrics on prodnet only: the ports are not published.
                    '-bus', f':{BUS_PORT}',
                    '-metrics', f':{PROXY_METRICS_PORT}',
                ],
                'volumes': [
                    f'{PROD_PROXY_SITES_DIR}:/config:ro',
                    f'{PROD_PROXY_ACME_DIR}:/acme',
                ],
                'ports': [_host_port(80), _host_port(443), *(_host_port(port) for port in extra_ports)],
                'networks': ['prodnet'],
            },
        },
        'networks': {
            'prodnet': {'name': 'prodnet', 'external': True},
        },
    }
    with_prod_logging(compose['services'])
    return compose
