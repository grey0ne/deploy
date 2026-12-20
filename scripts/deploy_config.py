"""deploy.json: independent components (django, fastapi, go, nextjs, spa) and optional services.

Components are enabled by their section being present (unless ``"enabled": false``). Code
lives in fixed directories next to deploy/: django_backend/, fastapi_backend/ (default for
``fastapi.packages``), go_backend/, nextjs_frontend/; the spa client in ``spa.dir``
(web_frontend/ by default).
"""
import json
import os
import re
import warnings
from dataclasses import dataclass, field, replace
from typing import Literal

from scripts.constants import PROJECT_DIR, project_env
from scripts.printing import print_error

DEPLOY_CONFIG_FILE = os.path.join(PROJECT_DIR, 'deploy.json')

BackendName = Literal['django', 'fastapi', 'go']
GoTransport = Literal['http', 'node']
GO_TRANSPORTS: tuple[GoTransport, ...] = ('http', 'node')
BACKENDS: tuple[BackendName, ...] = ('django', 'fastapi', 'go')

DEFAULT_SERVICES = {
    'celery': False,
    'centrifugo': False,
}

DEFAULT_DJANGO_PATHS = ('admin', 'api', 'idp', 'login', 'complete', 'static', 's')
DEFAULT_FASTAPI_PATHS = ('api', 'ws', 'health', 'docs', 'openapi.json')
DEFAULT_FASTAPI_PACKAGES = ('fastapi_backend',)
DEFAULT_GO_PATHS = ('api', 'health')
DEFAULT_GO_MAIN = './cmd/server'
DEFAULT_SPA_DIR = 'web_frontend'
DEFAULT_SPA_PORT = 5173
# Backends that can embed the spa build into their production image
SPA_BACKENDS: tuple[BackendName, ...] = ('go',)
# Python of the Django images (python:<version>-slim); a project may pin another one in deploy.json
DEFAULT_DJANGO_PYTHON = '3.15.2'
# max_body_size of the application sites in the proxy: the largest request body (file uploads)
DEFAULT_MAX_BODY_SIZE = '50000k'
# Per project role; the pools of the apps stay well below it (django_utils: 3 per process).
DEFAULT_DATABASE_CONNECTION_LIMIT = 10

MIGRATION_HINT = 'See "Migrating to components" in deploy/README.md.'

_PACKAGE_RE = re.compile(r'^[A-Za-z0-9_.-]+(/[A-Za-z0-9_.-]+)*$')
_APP_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_.]*:[A-Za-z_][A-Za-z0-9_]*$')
_PATH_SEGMENT_RE = re.compile(r'^[A-Za-z0-9_.-]+$')
_PYTHON_VERSION_RE = re.compile(r'^3\.[0-9]+\.[0-9]+$')
_APT_PACKAGE_RE = re.compile(r'^[a-z0-9][a-z0-9+.-]*$')
_SIZE_RE = re.compile(r'^[1-9][0-9]*[kKmMgG]?$')
_GO_MAIN_RE = re.compile(r'^\./[A-Za-z0-9_./-]*$')
# A file name too (the app bundle and its executable): no slash, no quotes, no leading dot.
_TITLE_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9 ._()-]{0,62}[A-Za-z0-9)]$|^[A-Za-z0-9]$')
# Ports the application servers of the host project may not publish: the balancer owns them.
RESERVED_PORTS = (80, 443)


class DeployConfigError(Exception):
    """deploy.json is missing, invalid, or incomplete."""


@dataclass(frozen=True)
class DjangoConfig:
    enabled: bool = False
    worker_count: int = 2
    # First path segments the proxy routes to Django.
    paths: tuple[str, ...] = DEFAULT_DJANGO_PATHS
    # Exact Python version of the dev and production images, e.g. for dependencies that do not
    # support the default one yet.
    python: str = DEFAULT_DJANGO_PYTHON

    @property
    def python_image(self) -> str:
        return f'python:{self.python}-slim'


@dataclass(frozen=True)
class FastapiConfig:
    enabled: bool = False
    worker_count: int = 2
    # Directories (relative to the project root) with a pyproject.toml, installed into the image.
    packages: tuple[str, ...] = DEFAULT_FASTAPI_PACKAGES
    # uvicorn import string, e.g. "main:app" or "proxy.main:create_app".
    app: str = ''
    # Package directory used as uvicorn import root and working dir; defaults to the last package.
    app_dir: str = ''
    factory: bool = False
    # First path segments the proxy routes to FastAPI (streaming responses, WebSocket upgrade).
    paths: tuple[str, ...] = DEFAULT_FASTAPI_PATHS
    # Mount the Docker socket into the FastAPI container (apps that start containers).
    docker_socket: bool = False
    # Debian packages installed into the FastAPI image.
    apt_packages: tuple[str, ...] = ()
    # Shell command run in the FastAPI container by `pc migrate` and on production deploy.
    migrate_command: str = ''

    @property
    def effective_app_dir(self) -> str:
        return self.app_dir or self.packages[-1]


@dataclass(frozen=True)
class PortMapping:
    """A TCP port of a container published on the host (dev) or on the node (production)."""
    published: int
    target: int
    # With go.transport "node" the balancer serves the port (proxy `ports`): "tcp" or "smtp"
    # (the balancer greets and terminates STARTTLS); tls: the balancer terminates TLS with the
    # certificate of PROJECT_DOMAIN (from the first byte for tcp; always for smtp).
    protocol: str = 'tcp'
    tls: bool = False


@dataclass(frozen=True)
class GoConfig:
    enabled: bool = False
    # First path segments the proxy routes to the Go HTTP server.
    paths: tuple[str, ...] = DEFAULT_GO_PATHS
    # Main package built into the binary, relative to go_backend/.
    main: str = DEFAULT_GO_MAIN
    # Raw TCP ports served by the binary itself (not HTTP through the proxy), e.g. SMTP or IMAP.
    ports: tuple[PortMapping, ...] = ()
    # Shell command run in the Go container by `pc migrate` and on production deploy.
    migrate_command: str = ''
    # Give the container the TLS certificate of PROJECT_DOMAIN: in dev the certificate files of
    # the dev balancer, in production the Let's Encrypt cache of the proxy (read-only).
    tls_certs: bool = False
    # How the balancer reaches the HTTP server: "http" (an upstream on the container's port) or
    # "node" (the service connects to the balancer itself, go_utils nodex: NODE_URL, no port;
    # proxy/NODES.md).
    transport: GoTransport = 'http'


@dataclass(frozen=True)
class RemoteConfig:
    """A program of the project run on a machine outside the server (deploy.json "remote"),
    installed by `pc deployremote`: e.g. the worker of a CI on a build machine. It reaches the
    project itself (over its public HTTPS); the server knows nothing of it. Its environment is
    environment/env.remote (with PROJECT_NAME and PROJECT_DOMAIN of env.base): nothing of env.prod."""
    enabled: bool = False
    # Its main package, relative to go_backend/.
    main: str = ''
    # What people see: the name of its macOS app bundle (the background item in the notification and
    # in Login Items) and of the systemd unit's Description; '' is the project's name.
    title: str = ''
    # An image of the project (SVG or PNG, project-relative) for the bundle's icon on macOS.
    icon: str = ''


# Names the generated compose files already use for their own services
RESERVED_CONTAINER_NAMES = ('django', 'fastapi', 'go', 'nextjs', 'spa', 'celery', 'centrifugo', 'redis')
_CONTAINER_NAME_RE = re.compile(r'^[a-z][a-z0-9-]{0,30}$')
_VOLUME_NAME_RE = re.compile(r'^[a-z][a-z0-9_-]{0,30}$')
_ENV_NAME_RE = re.compile(r'^[A-Z_][A-Z0-9_]*$')
# An image with an explicit tag or digest, never the floating default
_IMAGE_RE = re.compile(r'^[a-z0-9][a-z0-9._/-]*(:[A-Za-z0-9._-]+|@sha256:[0-9a-f]{64})$')
_DURATION_RE = re.compile(r'^[1-9][0-9]*(ms|s|m|h)$')


@dataclass(frozen=True)
class ContainerConfig:
    """An extra container of the project (``containers.<name>`` in deploy.json): a ready-made image
    run as configured, in dev and in production. deploy knows nothing about what it runs: every
    parameter comes from deploy.json. Host `<project>-<name>` on the project's networks (prodnet in
    production), never routed by the proxy."""
    name: str
    image: str
    # Arguments of the image's entrypoint (compose `command`), as a list
    command: tuple[str, ...] = ()
    environment: tuple[tuple[str, str], ...] = ()
    # The project's env files (env.base + env.dev / env.prod) as its environment: secrets included
    env_files: bool = False
    # Persistent data: volume name → path in the container. Dev: the docker volume
    # `<project>-<name>-<volume>`; production: the host directory /app/<project>/<name>/<volume>
    volumes: tuple[tuple[str, str], ...] = ()
    # Directories of the project mounted read-only: project-relative path → path in the container.
    # Dev mounts them directly; deployprod copies them to /app/<project>/<name>/files/<dir> (the
    # container does not restart: it must re-read them itself or be redeployed)
    files: tuple[tuple[str, str], ...] = ()
    # Internal HTTP port; with url_env the backends get `http://<project>-<name>:<port>` in that variable
    port: int | None = None
    url_env: str = ''
    # Time between SIGTERM and SIGKILL (compose duration: "30s")
    stop_grace_period: str = ''


@dataclass(frozen=True)
class NextjsConfig:
    enabled: bool = False
    # Backend for server-side requests from Next.js (BACKEND_INTERNAL_URL).
    backend: BackendName | None = None


@dataclass(frozen=True)
class SpaConfig:
    """A client-side web app (Vite, …): a Node dev server in its own container in dev; in
    production no service of its own: `npm run build` runs inside the backend's image build and
    the backend serves the files."""
    enabled: bool = False
    # Backend whose production image embeds the build.
    backend: BackendName | None = None
    # Directory of the client (package.json), relative to the project root.
    dir: str = DEFAULT_SPA_DIR
    # Where the build goes inside the backend directory before the backend is built, e.g.
    # "internal/web/dist" for a Go //go:embed.
    build_output: str = ''
    # Port of `npm run dev` in the dev container.
    port: int = DEFAULT_SPA_PORT

    @property
    def path(self) -> str:
        return os.path.join(PROJECT_DIR, self.dir)


# The callback of Grey ID sign-in in Django (social-auth), money and odaq; others set their own.
DEFAULT_GREYID_REDIRECT_PATHS: tuple[str, ...] = ('/complete/greyid/',)


@dataclass(frozen=True)
class BusBrowserConfig:
    """deploy.json ``bus.browser``: browsers subscribe to the project's channels at ``path`` of
    its sites (a WebSocket served by the balancer). ``public``: channels anybody may subscribe
    to, relative to the namespace (``main_page``, ``game.*``; ``*``: all); ``auth``: a path of the
    site the other subscriptions are checked with (GET ?channel=…, 2xx allows)."""
    path: str = '/_bus'
    public: tuple[str, ...] = ()
    auth: str | None = None


@dataclass(frozen=True)
class GreyIDConfig:
    # None: the project uses Grey ID when env.prod has a GREYID_CLIENT_ID line.
    enabled: bool | None = None
    # Paths of the redirect URIs registered for the production client (on PROJECT_DOMAIN).
    redirect_paths: tuple[str, ...] = DEFAULT_GREYID_REDIRECT_PATHS


# A bucket of deploy.json ``s3.buckets``: ``name`` (``media``) gives the bucket ``PROJECT_NAME-name`` and its
# variable ``S3_NAME_BUCKET`` handed to the backends; ``prod_bucket`` keeps an older production bucket
# of another name.
@dataclass(frozen=True)
class S3Bucket:
    name: str
    env: str
    dev_bucket: str
    prod_bucket: str


S3_BUCKET_SUFFIX = re.compile(r'^[a-z0-9][a-z0-9-]{0,40}[a-z0-9]$|^[a-z0-9]$')
S3_BUCKET_NAME = re.compile(r'^[a-z0-9][a-z0-9-]{1,61}[a-z0-9]$')


@dataclass
class DeployConfig:
    django: DjangoConfig = field(default_factory=DjangoConfig)
    fastapi: FastapiConfig = field(default_factory=FastapiConfig)
    go: GoConfig = field(default_factory=GoConfig)
    nextjs: NextjsConfig = field(default_factory=NextjsConfig)
    spa: SpaConfig = field(default_factory=SpaConfig)
    # Receives all traffic not matched by backend paths when Next.js is disabled
    # (and all traffic of extra domains).
    default_backend: BackendName | None = None
    celery_enabled: bool = False
    centrifugo_enabled: bool = False
    containers: tuple[ContainerConfig, ...] = ()
    postgres_enabled: bool = True
    minio_enabled: bool = True
    # The project's S3 buckets (deploy.json ``s3.buckets``): created by ``pc up`` (dev MinIO) and
    # ``pc spaces`` (production), their names handed to the backends.
    s3_buckets: tuple[S3Bucket, ...] = ()
    max_body_size: str = DEFAULT_MAX_BODY_SIZE
    # Connections the project's role may hold in the shared production cluster (CONNECTION LIMIT,
    # set by `pc dbuser`; -1: no limit), so one project cannot take every slot of its neighbours.
    database_connection_limit: int = DEFAULT_DATABASE_CONNECTION_LIMIT
    # The project's OAuth client at Grey ID (`pc greyidclient`, run by initinfra).
    greyid: GreyIDConfig = field(default_factory=GreyIDConfig)
    # The message bus of the balancer (scripts/bus.py): BUS_URL / BUS_TOKEN for the backends.
    bus_enabled: bool = False
    # Browsers subscribing to the bus (deploy.json bus.browser), None: none.
    bus_browser: BusBrowserConfig | None = None

    # A program on a machine outside the server (pc deployremote).
    remote: RemoteConfig = field(default_factory=RemoteConfig)

    @property
    def go_node(self) -> bool:
        """The Go backend is a node of the balancer (go.transport "node")."""
        return self.go.enabled and self.go.transport == 'node'

    @property
    def bus_client(self) -> bool:
        """The project has a client at the balancer (its token, BUS_TOKEN): for the bus or as a node."""
        return self.bus_enabled or self.go_node

    @property
    def backends(self) -> tuple[BackendName, ...]:
        return tuple(b for b in BACKENDS if self.backend_enabled(b))

    def backend_enabled(self, backend: BackendName) -> bool:
        return self.backend_config(backend).enabled

    def backend_config(self, backend: BackendName) -> DjangoConfig | FastapiConfig | GoConfig:
        return {'django': self.django, 'fastapi': self.fastapi, 'go': self.go}[backend]

    def backend_paths(self, backend: BackendName) -> tuple[str, ...]:
        return self.backend_config(backend).paths

    @property
    def django_worker_count(self) -> int:
        return self.django.worker_count

    @property
    def fastapi_worker_count(self) -> int:
        return self.fastapi.worker_count

    @property
    def components(self) -> tuple[str, ...]:
        """Enabled application services with a production image, as named in the compose files."""
        return self.backends + (('nextjs',) if self.nextjs.enabled else ())

    @property
    def dev_components(self) -> tuple[str, ...]:
        """Application services of the dev compose file: the spa dev server runs only in dev."""
        return self.components + (('spa',) if self.spa.enabled else ())

    def is_enabled(self, service: str) -> bool:
        return {
            'celery': self.celery_enabled,
            'centrifugo': self.centrifugo_enabled,
            'postgres': self.postgres_enabled,
            'minio': self.minio_enabled,
            'redis': self.needs_redis(),
        }.get(service, False)

    def needs_redis(self) -> bool:
        return self.celery_enabled or self.centrifugo_enabled

    def dev_includes_optional(self, service: str) -> bool:
        if service == 'redis':
            return self.needs_redis()
        return self.is_enabled(service)


_deploy_config: DeployConfig | None = None
# The environment _deploy_config was read for (components may depend on it).
_deploy_env: str | None = None


def _parse_bool(value, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.lower() in ('true', '1', 'yes')
    return default


def _service_enabled(data: dict, name: str, default: bool) -> bool:
    services = data.get('services', {})
    entry = services.get(name, {})
    if isinstance(entry, bool):
        return entry
    if isinstance(entry, dict):
        # A service of the old components during a rewrite: "environments" like a component's
        in_environment = _in_environments(entry, f'services.{name}')
        return _parse_bool(entry.get('enabled'), default) and in_environment
    return default


def _dev_enabled(data: dict, name: str, default: bool) -> bool:
    dev = data.get('dev', {})
    entry = dev.get(name, {})
    if isinstance(entry, bool):
        return entry
    if isinstance(entry, dict):
        return _parse_bool(entry.get('enabled'), default)
    return default


ENVIRONMENTS = ('dev', 'prod')


def current_environment() -> str:
    """The environment of the running command: DEPLOY_ENV, set by env_files.load_environment (dev
    for commands that load no environment)."""
    env = os.environ.get('DEPLOY_ENV', 'dev')
    return env if env in ENVIRONMENTS else 'dev'


def _section(data: dict, name: str) -> dict | None:
    """Component section, or None when absent / disabled (also by its ``environments``)."""
    if name not in data:
        return None
    section = data[name]
    if section is True:
        return {}
    if section is False or section is None:
        return None
    if not isinstance(section, dict):
        raise DeployConfigError(f'deploy.json field "{name}" must be an object')
    if not _parse_bool(section.get('enabled'), True):
        return None
    if not _in_environments(section, name):
        return None
    return section


def _in_environments(section: dict, field: str) -> bool:
    """The section's ``environments`` (absent: every environment) include the running one."""
    environments = section.get('environments')
    if environments is None:
        return True
    if (not isinstance(environments, list) or not environments
            or any(e not in ENVIRONMENTS for e in environments)):
        raise DeployConfigError(
            f'deploy.json field "{field}.environments" must be a non-empty list of {", ".join(map(repr, ENVIRONMENTS))}'
        )
    return current_environment() in environments


def _str_list(
    section: dict, prefix: str, key: str, pattern: re.Pattern[str], default: tuple[str, ...]
) -> tuple[str, ...]:
    value = section.get(key)
    if value is None:
        return default
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise DeployConfigError(f'deploy.json field "{prefix}.{key}" must be a list of strings')
    for item in value:
        # Paths stay inside the project: no "." / ".." segments.
        if not pattern.match(item) or any(part in ('.', '..') for part in item.split('/')):
            raise DeployConfigError(f'deploy.json field "{prefix}.{key}" has an invalid entry: {item!r}')
    return tuple(value)


def _worker_count(section: dict, prefix: str, env_var: str) -> int:
    value = section.get('worker_count')
    if value is None:
        try:
            return int(os.getenv(env_var, '2'))
        except ValueError:
            return 2
    if not isinstance(value, int) or value < 1:
        raise DeployConfigError(f'deploy.json field "{prefix}.worker_count" must be a positive integer')
    return value


def _parse_django(data: dict) -> DjangoConfig:
    section = _section(data, 'django')
    if section is None:
        return DjangoConfig()
    return DjangoConfig(
        enabled=True,
        worker_count=_worker_count(section, 'django', 'DJANGO_WORKER_COUNT'),
        paths=_str_list(section, 'django', 'paths', _PATH_SEGMENT_RE, DEFAULT_DJANGO_PATHS),
        python=_parse_python(section),
    )


def _parse_python(section: dict) -> str:
    value = section.get('python', DEFAULT_DJANGO_PYTHON)
    if not isinstance(value, str) or not _PYTHON_VERSION_RE.match(value):
        raise DeployConfigError(
            f'deploy.json field "django.python" must be an exact Python version like "3.13.12", got: {value!r}'
        )
    return value


def _parse_fastapi(data: dict) -> FastapiConfig:
    section = _section(data, 'fastapi')
    if section is None:
        return FastapiConfig()
    packages = _str_list(section, 'fastapi', 'packages', _PACKAGE_RE, DEFAULT_FASTAPI_PACKAGES)
    if not packages:
        raise DeployConfigError('deploy.json field "fastapi.packages" must not be empty')
    app = section.get('app', '')
    if not isinstance(app, str) or not _APP_RE.match(app):
        raise DeployConfigError(
            'deploy.json field "fastapi.app" is required: a uvicorn import string like "main:app"'
        )
    app_dir = section.get('app_dir', '')
    if not isinstance(app_dir, str) or (app_dir and app_dir not in packages):
        raise DeployConfigError('deploy.json field "fastapi.app_dir" must be one of "fastapi.packages"')
    migrate_command = section.get('migrate_command', '')
    if not isinstance(migrate_command, str):
        raise DeployConfigError('deploy.json field "fastapi.migrate_command" must be a string')
    return FastapiConfig(
        enabled=True,
        worker_count=_worker_count(section, 'fastapi', 'FASTAPI_WORKER_COUNT'),
        packages=packages,
        app=app,
        app_dir=app_dir,
        factory=_parse_bool(section.get('factory'), False),
        paths=_str_list(section, 'fastapi', 'paths', _PATH_SEGMENT_RE, DEFAULT_FASTAPI_PATHS),
        docker_socket=_parse_bool(section.get('docker_socket'), False),
        apt_packages=_str_list(section, 'fastapi', 'apt_packages', _APT_PACKAGE_RE, ()),
        migrate_command=migrate_command.strip(),
    )


def _parse_port(value, prefix: str) -> PortMapping:
    """``25``, ``"2525:25"`` (published:target) or, for the balancer's ports of a Go node,
    ``{"port": 25, "target": 25, "protocol": "smtp", "tls": true}``."""
    if isinstance(value, dict):
        unknown = set(value) - {'port', 'target', 'protocol', 'tls'}
        if unknown:
            raise DeployConfigError(f'deploy.json field "{prefix}" entry has unknown keys: {", ".join(sorted(unknown))}')
        mapping = _parse_port(value.get('port'), prefix)
        target = value.get('target', mapping.published)
        if isinstance(target, bool) or not isinstance(target, int) or not 1 <= target <= 65535:
            raise DeployConfigError(f'deploy.json field "{prefix}" has an invalid target: {target!r}')
        protocol = value.get('protocol', 'tcp')
        if protocol not in ('tcp', 'smtp'):
            raise DeployConfigError(f'deploy.json field "{prefix}" protocol must be "tcp" or "smtp", got: {protocol!r}')
        tls = value.get('tls', protocol == 'smtp')
        if not isinstance(tls, bool):
            raise DeployConfigError(f'deploy.json field "{prefix}" tls must be true or false')
        if protocol == 'smtp' and not tls:
            raise DeployConfigError(f'deploy.json field "{prefix}": protocol "smtp" means STARTTLS by the balancer (tls true)')
        return PortMapping(published=mapping.published, target=target, protocol=protocol, tls=tls)
    if isinstance(value, bool):
        raise DeployConfigError(f'deploy.json field "{prefix}" has an invalid port: {value!r}')
    if isinstance(value, int):
        published = target = value
    elif isinstance(value, str) and re.fullmatch(r'[0-9]+(:[0-9]+)?', value):
        published_str, _, target_str = value.partition(':')
        published, target = int(published_str), int(target_str or published_str)
    else:
        raise DeployConfigError(
            f'deploy.json field "{prefix}" entries must be a port like 25 or "2525:25", got: {value!r}'
        )
    for port in (published, target):
        if not 1 <= port <= 65535:
            raise DeployConfigError(f'deploy.json field "{prefix}" has a port out of range: {value!r}')
    if published in RESERVED_PORTS:
        raise DeployConfigError(
            f'deploy.json field "{prefix}" publishes port {published}, which belongs to the balancer: '
            'route HTTP through "paths" instead'
        )
    return PortMapping(published=published, target=target)


def _parse_go(data: dict) -> GoConfig:
    section = _section(data, 'go')
    if section is None:
        return GoConfig()
    main = section.get('main', DEFAULT_GO_MAIN)
    if not isinstance(main, str) or not _GO_MAIN_RE.match(main) or '..' in main.split('/'):
        raise DeployConfigError(
            f'deploy.json field "go.main" must be a package path inside go_backend/ like "./cmd/server", got: {main!r}'
        )
    raw_ports = section.get('ports', [])
    if not isinstance(raw_ports, list):
        raise DeployConfigError('deploy.json field "go.ports" must be a list')
    ports = tuple(_parse_port(value, 'go.ports') for value in raw_ports)
    published = [p.published for p in ports]
    if len(set(published)) != len(published):
        raise DeployConfigError('deploy.json field "go.ports" publishes the same port twice')
    migrate_command = section.get('migrate_command', '')
    if not isinstance(migrate_command, str):
        raise DeployConfigError('deploy.json field "go.migrate_command" must be a string')
    transport = section.get('transport', 'http')
    if transport not in GO_TRANSPORTS:
        raise DeployConfigError(f'deploy.json field "go.transport" must be "http" or "node", got: {transport!r}')
    if transport != 'node' and any(p.tls or p.protocol != 'tcp' for p in ports):
        raise DeployConfigError(
            'deploy.json field "go.ports": "tls" and "protocol" are served by the balancer, '
            'which needs "go.transport": "node"'
        )
    return GoConfig(
        enabled=True,
        paths=_str_list(section, 'go', 'paths', _PATH_SEGMENT_RE, DEFAULT_GO_PATHS),
        main=main,
        ports=ports,
        migrate_command=migrate_command.strip(),
        tls_certs=_parse_bool(section.get('tls_certs'), False),
        transport=transport,
    )


def _parse_remote(data: dict) -> RemoteConfig:
    section = _section(data, 'remote')
    if section is None:
        return RemoteConfig()
    if 'env' in section:
        raise DeployConfigError('deploy.json field "remote.env" is gone: the program gets environment/env.remote '
                                '(move its variables there from env.prod)')
    unknown = set(section) - {'main', 'title', 'icon', 'enabled', 'environments'}
    if unknown:
        raise DeployConfigError(f'deploy.json field "remote" has unknown keys: {", ".join(sorted(unknown))}')
    main = section.get('main')
    if not isinstance(main, str) or not _GO_MAIN_RE.match(main) or '..' in main.split('/'):
        raise DeployConfigError(
            f'deploy.json field "remote.main" must be a package path inside go_backend/ like "./cmd/worker", got: {main!r}'
        )
    title = section.get('title', '')
    if not isinstance(title, str) or (title and not _TITLE_RE.match(title)):
        raise DeployConfigError('deploy.json field "remote.title" must be a name like "Grey CI Worker" (letters, digits, '
                                f'spaces, . _ - ( ), at most 64), got: {title!r}')
    icon = section.get('icon', '')
    if (not isinstance(icon, str) or icon.startswith('/') or '..' in icon.split('/')
            or (icon and not icon.lower().endswith(('.svg', '.png')))):
        raise DeployConfigError(f'deploy.json field "remote.icon" must be a project-relative .svg or .png, got: {icon!r}')
    return RemoteConfig(enabled=True, main=main, title=title, icon=icon)


def _parse_spa(data: dict, backends: tuple[BackendName, ...]) -> SpaConfig:
    section = _section(data, 'spa')
    if section is None:
        return SpaConfig()
    embedding = tuple(b for b in backends if b in SPA_BACKENDS)
    backend = section.get('backend')
    if backend is None and len(embedding) == 1:
        backend = embedding[0]
    if backend not in embedding:
        raise DeployConfigError(
            'deploy.json "spa.backend" must be an enabled backend that embeds the build '
            f'({", ".join(SPA_BACKENDS)}), got: {backend!r}'
        )
    directory = section.get('dir', DEFAULT_SPA_DIR)
    if not isinstance(directory, str) or not _PACKAGE_RE.match(directory) or any(
        part in ('.', '..') for part in directory.split('/')
    ):
        raise DeployConfigError(f'deploy.json field "spa.dir" must be a directory of the project, got: {directory!r}')
    build_output = section.get('build_output')
    if not isinstance(build_output, str) or not _PACKAGE_RE.match(build_output) or any(
        part in ('.', '..') for part in build_output.split('/')
    ):
        raise DeployConfigError(
            'deploy.json field "spa.build_output" is required: the directory inside the backend that receives '
            f'the build, e.g. "internal/web/dist", got: {build_output!r}'
        )
    port = section.get('port', DEFAULT_SPA_PORT)
    if isinstance(port, bool) or not isinstance(port, int) or not 1024 <= port <= 65535:
        raise DeployConfigError(f'deploy.json field "spa.port" must be a port from 1024 to 65535, got: {port!r}')
    return SpaConfig(enabled=True, backend=backend, dir=directory, build_output=build_output, port=port)


def _parse_backend_name(value, field_name: str, backends: tuple[BackendName, ...]) -> BackendName | None:
    if value is None:
        return None
    if value not in backends:
        raise DeployConfigError(
            f'deploy.json field "{field_name}" must be an enabled backend '
            f'({", ".join(backends) or "none enabled"}), got: {value!r}'
        )
    return value


def _parse_max_body_size(data: dict) -> str:
    value = data.get('max_body_size', DEFAULT_MAX_BODY_SIZE)
    if not isinstance(value, str) or not _SIZE_RE.match(value):
        raise DeployConfigError(
            f'deploy.json field "max_body_size" must be a size like "100m" or "50000k", got: {value!r}'
        )
    return value


def _string_map(value, field_name: str, key_re: re.Pattern, what: str) -> tuple[tuple[str, str], ...]:
    if not isinstance(value, dict):
        raise DeployConfigError(f'deploy.json field "{field_name}" must be an object')
    for key, item in value.items():
        if not key_re.match(key):
            raise DeployConfigError(f'deploy.json field "{field_name}": invalid {what} {key!r}')
        if not isinstance(item, str):
            raise DeployConfigError(f'deploy.json field "{field_name}.{key}" must be a string, got: {item!r}')
    return tuple(value.items())


def _container_path(value: str, field_name: str) -> str:
    if not value.startswith('/') or '..' in value.split('/'):
        raise DeployConfigError(f'deploy.json field "{field_name}" must be an absolute path in the container, got: {value!r}')
    return value


def _parse_container(name: str, section) -> ContainerConfig:
    where = f'containers.{name}'
    if not _CONTAINER_NAME_RE.match(name) or name in RESERVED_CONTAINER_NAMES:
        raise DeployConfigError(
            f'deploy.json: invalid container name {name!r} (lowercase letters, digits and "-"; '
            f'not one of {", ".join(RESERVED_CONTAINER_NAMES)})'
        )
    if not isinstance(section, dict):
        raise DeployConfigError(f'deploy.json field "{where}" must be an object')
    known = {'image', 'command', 'environment', 'env_files', 'volumes', 'files', 'port', 'url_env', 'stop_grace_period'}
    unknown = set(section) - known
    if unknown:
        raise DeployConfigError(f'deploy.json field "{where}" has unknown keys: {", ".join(sorted(unknown))}')
    image = section.get('image')
    if not isinstance(image, str) or not _IMAGE_RE.match(image) or image.endswith(':latest'):
        raise DeployConfigError(f'deploy.json field "{where}.image" must be an image with a pinned tag, got: {image!r}')
    command = section.get('command', [])
    if not isinstance(command, list) or not all(isinstance(a, str) for a in command):
        raise DeployConfigError(f'deploy.json field "{where}.command" must be a list of strings')
    env_files = section.get('env_files', False)
    if not isinstance(env_files, bool):
        raise DeployConfigError(f'deploy.json field "{where}.env_files" must be true or false')
    volumes = _string_map(section.get('volumes', {}), f'{where}.volumes', _VOLUME_NAME_RE, 'volume name')
    for volume, path in volumes:
        _container_path(path, f'{where}.volumes.{volume}')
    files = []
    for source, path in _string_map(section.get('files', {}), f'{where}.files', re.compile(r'.+'), 'directory'):
        parts = source.split('/')
        if source.startswith('/') or '..' in parts or '.' in parts or not all(_PATH_SEGMENT_RE.match(p) for p in parts):
            raise DeployConfigError(f'deploy.json field "{where}.files": {source!r} must be a directory of the project, like "victoriametrics"')
        files.append((source, _container_path(path, f'{where}.files.{source}')))
    port = section.get('port')
    if port is not None and (isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535):
        raise DeployConfigError(f'deploy.json field "{where}.port" must be a TCP port, got: {port!r}')
    url_env = section.get('url_env', '')
    if url_env and (not isinstance(url_env, str) or not _ENV_NAME_RE.match(url_env)):
        raise DeployConfigError(f'deploy.json field "{where}.url_env" must be an environment variable name, got: {url_env!r}')
    if url_env and port is None:
        raise DeployConfigError(f'deploy.json field "{where}.url_env" needs "{where}.port"')
    grace = section.get('stop_grace_period', '')
    if grace and (not isinstance(grace, str) or not _DURATION_RE.match(grace)):
        raise DeployConfigError(f'deploy.json field "{where}.stop_grace_period" must be a duration like "30s", got: {grace!r}')
    return ContainerConfig(
        name=name, image=image, command=tuple(command),
        environment=_string_map(section.get('environment', {}), f'{where}.environment', _ENV_NAME_RE, 'variable name'),
        env_files=env_files, volumes=volumes, files=tuple(files), port=port, url_env=url_env,
        stop_grace_period=grace,
    )


def _parse_containers(data: dict) -> tuple[ContainerConfig, ...]:
    """``containers``: extra containers of the project, by name."""
    section = data.get('containers', {})
    if not isinstance(section, dict):
        raise DeployConfigError('deploy.json field "containers" must be an object')
    containers = tuple(_parse_container(name, entry) for name, entry in section.items())
    envs = [c.url_env for c in containers if c.url_env]
    if len(envs) != len(set(envs)):
        raise DeployConfigError('deploy.json: two containers set the same "url_env"')
    return containers


def _parse_database(data: dict) -> int:
    """``database.connection_limit``: a positive number, or -1 for no limit."""
    section = data.get('database', {})
    if not isinstance(section, dict):
        raise DeployConfigError('deploy.json field "database" must be an object')
    value = section.get('connection_limit', DEFAULT_DATABASE_CONNECTION_LIMIT)
    if isinstance(value, bool) or not isinstance(value, int) or (value < 1 and value != -1):
        raise DeployConfigError(
            f'deploy.json field "database.connection_limit" must be a positive integer or -1, got: {value!r}'
        )
    return value


_CHANNEL_PATTERN_RE = re.compile(r'^(\*|[a-z0-9_-]+(\.[a-z0-9_-]+)*(\.\*)?)$')


def _clean_path(value: object, field_name: str) -> str:
    if not isinstance(value, str) or not value.startswith('/') or os.path.normpath(value) != value or value == '/':
        raise DeployConfigError(f'deploy.json field "{field_name}" must be a clean absolute path like /_bus, got: {value!r}')
    return value


def _parse_bus(data: dict) -> tuple[bool, BusBrowserConfig | None]:
    """``bus``: ``enabled`` (bool, default false), ``browser`` (BusBrowserConfig fields)."""
    section = data.get('bus', {})
    if not isinstance(section, dict):
        raise DeployConfigError('deploy.json field "bus" must be an object')
    unknown = set(section) - {'enabled', 'browser'}
    if unknown:
        raise DeployConfigError(f'deploy.json field "bus" has unknown keys: {", ".join(sorted(unknown))}')
    enabled = section.get('enabled', False)
    if not isinstance(enabled, bool):
        raise DeployConfigError('deploy.json field "bus.enabled" must be true or false')
    browser_section = section.get('browser')
    if browser_section is None:
        return enabled, None
    if not enabled:
        raise DeployConfigError('deploy.json field "bus.browser" needs "bus.enabled": true')
    if not isinstance(browser_section, dict):
        raise DeployConfigError('deploy.json field "bus.browser" must be an object')
    unknown = set(browser_section) - {'path', 'public', 'auth'}
    if unknown:
        raise DeployConfigError(f'deploy.json field "bus.browser" has unknown keys: {", ".join(sorted(unknown))}')
    path = _clean_path(browser_section.get('path', '/_bus'), 'bus.browser.path')
    public = browser_section.get('public', [])
    if not isinstance(public, list) or not all(isinstance(p, str) and _CHANNEL_PATTERN_RE.match(p) for p in public):
        raise DeployConfigError(
            'deploy.json field "bus.browser.public" must be a list of channels relative to the project '
            '(dot-separated lowercase segments, optionally ending in .*; "*" for all)'
        )
    auth = browser_section.get('auth')
    if auth is not None:
        auth = _clean_path(auth, 'bus.browser.auth')
    if not public and auth is None:
        raise DeployConfigError('deploy.json field "bus.browser" needs "public" channels or an "auth" path')
    return enabled, BusBrowserConfig(path=path, public=tuple(public), auth=auth)


def _parse_s3(data: dict, project_name: str) -> tuple[S3Bucket, ...]:
    """``s3``: ``buckets``, a list of names (``"media"``) or objects ``{"name", "prod_bucket"}``."""
    section = data.get('s3')
    if section is None:
        return ()
    if not isinstance(section, dict):
        raise DeployConfigError('deploy.json field "s3" must be an object')
    unknown = set(section) - {'buckets'}
    if unknown:
        raise DeployConfigError(f'deploy.json field "s3" has unknown keys: {", ".join(sorted(unknown))}')
    entries = section.get('buckets', [])
    if not isinstance(entries, list) or not entries:
        raise DeployConfigError('deploy.json field "s3.buckets" must be a non-empty list like ["media"]')
    buckets: list[S3Bucket] = []
    for entry in entries:
        if isinstance(entry, str):
            entry = {'name': entry}
        if not isinstance(entry, dict) or set(entry) - {'name', 'prod_bucket'}:
            raise DeployConfigError(
                f'deploy.json "s3.buckets" entries are names or {{"name", "prod_bucket"}} objects, got: {entry!r}')
        name = entry.get('name')
        if not isinstance(name, str) or not S3_BUCKET_SUFFIX.match(name) or '--' in name:
            raise DeployConfigError(f'deploy.json "s3.buckets" name must be lowercase letters, digits and hyphens, got: {name!r}')
        dev_bucket = f'{project_name}-{name}'
        if not S3_BUCKET_NAME.match(dev_bucket):
            raise DeployConfigError(f'deploy.json "s3.buckets": the bucket {dev_bucket!r} is not a valid bucket name')
        prod_bucket = entry.get('prod_bucket', dev_bucket)
        if not isinstance(prod_bucket, str) or not S3_BUCKET_NAME.match(prod_bucket) or '--' in prod_bucket:
            raise DeployConfigError(f'deploy.json "s3.buckets" prod_bucket must be a bucket name, got: {prod_bucket!r}')
        env = f'S3_{name.upper().replace("-", "_")}_BUCKET'
        if any(b.env == env for b in buckets):
            raise DeployConfigError(f'deploy.json "s3.buckets" names {name!r} twice')
        buckets.append(S3Bucket(name=name, env=env, dev_bucket=dev_bucket, prod_bucket=prod_bucket))
    return tuple(buckets)


def _parse_greyid(data: dict) -> GreyIDConfig:
    """``greyid``: ``enabled`` (bool) and ``redirect_paths`` (absolute paths)."""
    section = data.get('greyid', {})
    if not isinstance(section, dict):
        raise DeployConfigError('deploy.json field "greyid" must be an object')
    unknown = set(section) - {'enabled', 'redirect_paths'}
    if unknown:
        raise DeployConfigError(f'deploy.json field "greyid" has unknown keys: {", ".join(sorted(unknown))}')
    enabled = section.get('enabled')
    if enabled is not None and not isinstance(enabled, bool):
        raise DeployConfigError(f'deploy.json field "greyid.enabled" must be true or false, got: {enabled!r}')
    paths = section.get('redirect_paths', list(DEFAULT_GREYID_REDIRECT_PATHS))
    if (not isinstance(paths, list) or not paths
            or not all(isinstance(p, str) and p.startswith('/') and not p.startswith('//') and '#' not in p for p in paths)):
        raise DeployConfigError(
            f'deploy.json field "greyid.redirect_paths" must be a non-empty list of paths like "/complete/greyid/", got: {paths!r}'
        )
    return GreyIDConfig(enabled=enabled, redirect_paths=tuple(paths))


def _validate_components(config: DeployConfig) -> None:
    backends = config.backends
    if not backends and not config.nextjs.enabled:
        raise DeployConfigError(
            'deploy.json enables no components: add a "django", "fastapi", "go" and/or "nextjs" section. '
            + MIGRATION_HINT
        )
    if config.nextjs.enabled and not backends:
        raise DeployConfigError('deploy.json "nextjs" needs a backend: enable "django", "fastapi" or "go"')
    if config.go_node and config.nextjs.enabled and config.nextjs.backend == 'go':
        raise DeployConfigError(
            'deploy.json "go.transport": "node" leaves the Go backend without a port, '
            'but "nextjs" calls it directly (BACKEND_INTERNAL_URL): keep "http" for now'
        )
    if len(backends) > 1:
        for i, first in enumerate(backends):
            for second in backends[i + 1:]:
                overlap = sorted(set(config.backend_paths(first)) & set(config.backend_paths(second)))
                if overlap:
                    raise DeployConfigError(
                        f'deploy.json "{first}.paths" and "{second}.paths" overlap '
                        f'({", ".join(overlap)}): set the paths so each prefix goes to one backend'
                    )
        enabled = ', '.join(backends)
        if config.nextjs.enabled and config.nextjs.backend is None:
            raise DeployConfigError(
                f'deploy.json "nextjs.backend" is required when several backends are enabled ({enabled})'
            )
        if config.default_backend is None:
            raise DeployConfigError(
                f'deploy.json "default_backend" is required when several backends are enabled ({enabled}) '
                '(it serves extra domains and, without nextjs, unmatched paths)'
            )
    if config.spa.enabled and config.nextjs.enabled:
        raise DeployConfigError('deploy.json "spa" and "nextjs" both serve the pages: enable one of them')
    if (config.celery_enabled) and not config.django.enabled:
        raise DeployConfigError('deploy.json "services.celery" requires the "django" component')


def _read_deploy_json() -> dict:
    if not os.path.isfile(DEPLOY_CONFIG_FILE):
        raise DeployConfigError(
            'deploy.json is required but was not found.\n'
            f'  Expected path: {DEPLOY_CONFIG_FILE}\n'
            '  Create deploy.json in the project root. See deploy/README.md for examples.'
        )
    try:
        with open(DEPLOY_CONFIG_FILE, encoding='utf-8') as f:
            data = json.load(f)
    except json.JSONDecodeError as exc:
        raise DeployConfigError(
            f'deploy.json contains invalid JSON ({DEPLOY_CONFIG_FILE}):\n'
            f'  {exc}'
        ) from exc
    if not isinstance(data, dict):
        raise DeployConfigError(
            f'deploy.json must be a JSON object, got {type(data).__name__}.'
        )
    return data


def _apply_compose_profiles_fallback(config: DeployConfig) -> DeployConfig:
    profiles = project_env.compose_profiles
    if not profiles:
        return config
    warnings.warn(
        'COMPOSE_PROFILES is deprecated; use deploy.json services.*.enabled instead.',
        DeprecationWarning,
        stacklevel=2,
    )
    return replace(
        config,
        celery_enabled=config.celery_enabled or 'celery' in profiles,
        centrifugo_enabled=config.centrifugo_enabled or 'centrifugo' in profiles,
    )


def load_deploy_config() -> DeployConfig:
    global _deploy_config, _deploy_env
    if _deploy_config is not None and _deploy_env == current_environment():
        return _deploy_config

    data = _read_deploy_json()
    if 'stack' in data:
        raise DeployConfigError(
            'deploy.json field "stack" is no longer supported: components are configured '
            'independently ("django", "fastapi", "nextjs" sections) and code moved to '
            'django_backend/, fastapi_backend/ and nextjs_frontend/. ' + MIGRATION_HINT
        )

    django = _parse_django(data)
    fastapi = _parse_fastapi(data)
    go = _parse_go(data)
    backends = tuple(b for b, c in (('django', django), ('fastapi', fastapi), ('go', go)) if c.enabled)

    nextjs = NextjsConfig()
    nextjs_section = _section(data, 'nextjs')
    if nextjs_section is not None:
        backend = _parse_backend_name(nextjs_section.get('backend'), 'nextjs.backend', backends)
        if backend is None and len(backends) == 1:
            backend = backends[0]
        nextjs = NextjsConfig(enabled=True, backend=backend)

    spa = _parse_spa(data, backends)

    default_backend = _parse_backend_name(data.get('default_backend'), 'default_backend', backends)
    if default_backend is None and len(backends) == 1:
        default_backend = backends[0]

    bus_enabled, bus_browser = _parse_bus(data)
    s3_buckets = _parse_s3(data, project_env.project_name)
    # Local postgres/minio default to the Django setup (minio also to deploy.json s3); FastAPI-only
    # projects opt in.
    config = DeployConfig(
        django=django,
        fastapi=fastapi,
        go=go,
        nextjs=nextjs,
        spa=spa,
        default_backend=default_backend,
        celery_enabled=_service_enabled(data, 'celery', DEFAULT_SERVICES['celery']),
        centrifugo_enabled=_service_enabled(data, 'centrifugo', DEFAULT_SERVICES['centrifugo']),
        containers=_parse_containers(data),
        postgres_enabled=_dev_enabled(data, 'postgres', django.enabled),
        minio_enabled=_dev_enabled(data, 'minio', django.enabled or bool(s3_buckets)),
        s3_buckets=s3_buckets,
        max_body_size=_parse_max_body_size(data),
        database_connection_limit=_parse_database(data),
        greyid=_parse_greyid(data),
        bus_enabled=bus_enabled,
        bus_browser=bus_browser,
        remote=_parse_remote(data),
    )
    config = _apply_compose_profiles_fallback(config)
    _validate_components(config)
    _deploy_config, _deploy_env = config, current_environment()
    return _deploy_config


def get_deploy_config() -> DeployConfig:
    return load_deploy_config()


def reset_deploy_config() -> None:
    global _deploy_config
    _deploy_config = None


def report_deploy_config_error(exc: DeployConfigError) -> None:
    print_error(str(exc))
