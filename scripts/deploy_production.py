import os
import shlex
import subprocess
import tempfile

from scripts.shell_commands import get_init_swarm_script
from scripts.commands import (
    check_spa_sources, plan_proxy_image,
    copy_to_remote, get_image_hash, update_swarm, check_prod_https, ensure_balancer,
    collect_static, upload_images, login_registry, build_images, deployed_proxy_reference,
    deployed_proxy_image,
)
from scripts import balancer_ports, hostmetrics, proxy_version
from scripts.compose.services import (
    PROD_PROXY_SITES_DIR, prod_container_dir, prod_container_files_dir, prod_proxy_image,
)
from scripts.go_format import check_go_format
from scripts.registry_cleanup import clean_registry
from scripts.helpers import remote_command_output, run_command, run_remote_commands
from scripts.paths import GO_DIR
from scripts.errors import EnvConfigError, UsageError
from scripts.printing import print_status
from scripts.constants import (
    PROJECT_DIR, project_env, get_docker_image_prefix, check_registry_config, COMPOSE_DIR, BASE_ENV_FILE, PROD_ENV_FILE,
)
from scripts.deploy_config import DeployConfig, get_deploy_config
from scripts.release import keep_version, release_version, update_version
from scripts.docker_compose import render_production_compose_file
from scripts.bus import ensure_token as ensure_bus_token, project_bus_section
from scripts.proxy.configuration import config_file_name, ports_section, prod_sites, render_sites
from scripts.secret_key import ensure_secret_key


# proxy -check itself takes well under a second; the rest is a possible pull of the image
PROXY_CHECK_TIMEOUT = 300


def proxy_check_image(running_reference: str | None, current: str) -> str:
    """The image that validates the configs: the one that will read them.

    The running proxy (when not older than this deploy version) by its digest reference, which
    the server already has, so no registry pull is needed; otherwise the image of this version.
    """
    if running_reference is None:
        return current
    running = running_reference.split('@')[0]
    if proxy_version.needs_update(running, current):
        return current
    return running_reference


def update_prod_proxy():
    """Validate the project's proxy config together with the other projects' configs on the server
    (`proxy -check`), then move it into place; the proxy applies it without a restart."""
    print_status(f"Updating the proxy config on {project_env.project_domain}")
    check_image = proxy_check_image(deployed_proxy_reference(), prod_proxy_image())
    print_status(f"Validating the proxy configs with {check_image}")
    name = config_file_name()
    staged = f"{PROD_PROXY_SITES_DIR}/.{name}.new"
    with tempfile.TemporaryDirectory() as tmp:
        local = os.path.join(tmp, name)
        with open(local, 'w', encoding='utf-8') as f:
            f.write(render_sites(prod_sites(), project_bus_section(PROD_ENV_FILE), ports_section()))
        run_remote_commands([f"mkdir -p {PROD_PROXY_SITES_DIR}"], check=True)
        copy_to_remote(local, staged)
    run_remote_commands([f"""
        set -e
        CHECK_DIR=$(mktemp -d)
        trap 'rm -rf "$CHECK_DIR"' EXIT
        cp {PROD_PROXY_SITES_DIR}/*.yaml "$CHECK_DIR"/ 2>/dev/null || true
        cp {staged} "$CHECK_DIR"/{name}
        if ! timeout {PROXY_CHECK_TIMEOUT} docker run --rm -v "$CHECK_DIR":/config:ro {check_image} -check -config /config; then
            echo "proxy -check failed or did not finish in {PROXY_CHECK_TIMEOUT}s; {staged} is not applied" >&2
            exit 1
        fi
        mv {staged} {PROD_PROXY_SITES_DIR}/{name}
    """], check=True)


def prod_proxy_routes_nodes() -> bool:
    """Whether the project's file on the balancer already routes to its nodes."""
    path = f'{PROD_PROXY_SITES_DIR}/{config_file_name()}'
    marker = f'node: {project_env.project_name}'
    return remote_command_output(f'grep -qF {shlex.quote(marker)} {path} && echo yes || true').strip() == 'yes'


def _run_in_prod_image(component: str, command: str) -> None:
    run_remote_commands([
        f"docker run --rm -i --env-file={project_env.prod_app_path}/env.base "
        f"--env-file={project_env.prod_app_path}/env {get_docker_image_prefix()}-{component} "
        f"{command}"
    ])


def run_backend_migrations(config: DeployConfig) -> None:
    """Migrations of every enabled backend, independently of each other."""
    if config.django.enabled:
        print_status("Update django image for migrations")
        run_remote_commands([f"docker pull {get_docker_image_prefix()}-django"])
        print_status("Perform django migrations")
        _run_in_prod_image("django", "python manage.py migrate")
    if config.fastapi.enabled:
        print_status("Update fastapi image")
        run_remote_commands([f"docker pull {get_docker_image_prefix()}-fastapi"])
        if config.fastapi.migrate_command:
            print_status("Perform fastapi migrations")
            _run_in_prod_image("fastapi", f"sh -c {shlex.quote(config.fastapi.migrate_command)}")
    if config.go.enabled:
        print_status("Update go image")
        run_remote_commands([f"docker pull {get_docker_image_prefix()}-go"])
        if config.go.migrate_command:
            print_status("Perform go migrations")
            _run_in_prod_image("go", f"sh -c {shlex.quote(config.go.migrate_command)}")


def container_remote_dirs(config: DeployConfig) -> list[str]:
    """Host directories of the extra containers' volumes: a bind mount of a missing directory
    fails the swarm task, so they are made before the stack is updated (never emptied)."""
    return [
        f'mkdir -p {shlex.quote(prod_container_dir(c) + "/" + volume)}'
        for c in config.containers for volume, _ in c.volumes
    ]


def container_files_commands(staged: str, target: str) -> list[str]:
    """Move a copied directory's files into place, keeping the target directory itself.

    The container bind-mounts the target directory: the mount holds that very directory, not its
    path, so replacing the directory (mv) would leave the running container with the old, deleted
    one. Instead every file is renamed into it (atomic per file: a reader sees the old or the new
    file, never a partial one), then what the new copy no longer has is removed.
    """
    t, n = shlex.quote(target), shlex.quote(staged)
    # Gone from the new copy, or a file there where a directory was (or the reverse).
    stale = ('for p; do if [ ! -e "$0/$p" ]; then rm -rf "$p"; '
             'elif [ -d "$0/$p" ]; then [ -d "$p" ] || rm -f "$p"; '
             'elif [ -d "$p" ]; then rm -rf "$p"; fi; done')
    return [
        'set -e',
        f'mkdir -p {t}',
        f'cd {t}',
        f"find . -depth -mindepth 1 -exec sh -c {shlex.quote(stale)} {n} {{}} +",
        f'cd {n}',
        f"find . -mindepth 1 -type d -exec sh -c 'for d; do mkdir -p \"$0/$d\"; done' {t} {{}} +",
        f"find . ! -type d -exec sh -c 'for f; do mv -f \"$f\" \"$0/$f\"; done' {t} {{}} +",
        'cd /',
        f'rm -rf {n}',
    ]


def check_container_files(config: DeployConfig) -> None:
    for c in config.containers:
        for source, _ in c.files:
            if not os.path.isdir(os.path.join(PROJECT_DIR, source)):
                raise SystemExit(f'deploy.json containers.{c.name}.files: no directory {source}/ in the project')


def copy_container_files(config: DeployConfig) -> None:
    """The `files` directories of the extra containers, mounted read-only from the host."""
    from scripts.server import scp_command
    for c in config.containers:
        for source, _ in c.files:
            target = prod_container_files_dir(c, source)
            staged = target + '.new'
            print_status(f'Copying {source}/ for {c.name}')
            run_remote_commands([f'mkdir -p {shlex.quote(os.path.dirname(target))}', f'rm -rf {shlex.quote(staged)}'], check=True)
            scp = scp_command(os.path.join(PROJECT_DIR, source), staged)
            subprocess.run([scp[0], '-r', *scp[1:]], check=True)
            run_remote_commands(container_files_commands(staged, target), check=True)


DEPLOY_USAGE = 'pc deployprod [--no-bump]'


def parse_deploy_args(args: list[str] | None) -> bool:
    """Whether to bump the version: by default the last number of environment/version is raised and
    committed; --no-bump deploys the version as it is and commits nothing (greyci: the author of the
    change bumped it, and a build's checkout is thrown away)."""
    args = list(args or [])
    bump = True
    for arg in args:
        if arg == '--no-bump':
            bump = False
        else:
            raise UsageError(f'unknown argument {arg!r}: {DEPLOY_USAGE}')
    return bump


def deploy_production(args: list[str] | None = None):
    bump = parse_deploy_args(args)
    check_registry_config()
    config = get_deploy_config()
    if config.go_remote:
        raise EnvConfigError('go.transport "remote": the project runs outside the server, deploy it with pc deployremote')
    check_container_files(config)  # before the version bump: fail without side effects
    if config.spa.enabled:
        check_spa_sources(config.spa)  # before the version bump: fail without side effects
    if config.go.enabled:
        print_status('Checking the Go sources with gofmt')
        check_go_format(GO_DIR)  # before the version bump: fail without side effects
    if config.bus_client:
        # Into env.prod before it is copied: the containers connect with it
        ensure_bus_token(PROD_ENV_FILE)
    if config.go.enabled:
        # Into env.prod before it is copied: the Go backend derives its keys from it
        ensure_secret_key(PROD_ENV_FILE)
    # The registry is asked whether the balancer image must be rebuilt (also before the bump)
    login_registry()
    proxy_plan = plan_proxy_image()
    hostmetrics_plan = hostmetrics.plan_image()
    new_version = update_version() if bump else keep_version()

    build_images(proxy_plan)
    hostmetrics.build_image(hostmetrics_plan)
    upload_images(proxy_plan)
    hostmetrics.push_image(hostmetrics_plan)

    # Release version after build to avoid debug releases
    release_version(new_version, commit=bump)

    collect_static()
    images = {
        component: get_image_hash(f'{get_docker_image_prefix()}-{component}')
        for component in config.components
    }
    render_production_compose_file(
        django_image=images.get('django', ''),
        fastapi_image=images.get('fastapi', ''),
        go_image=images.get('go', ''),
        nextjs_image=images.get('nextjs', ''),
    )
    print_status(f"Deploying to {project_env.project_domain}")
    remote_dirs = [f"mkdir -p {project_env.prod_app_path}"]
    if config.django.enabled:
        remote_dirs.append(f"mkdir -p {project_env.prod_app_path}/backend_data")
    remote_dirs += container_remote_dirs(config)
    run_remote_commands(remote_dirs)
    copy_container_files(config)

    print_status(f"Copying compose files to {project_env.project_domain}")

    copy_to_remote(f'{COMPOSE_DIR}/prod.yml', f'{project_env.prod_app_path}/prod.yml')
    run_command(f"rm {COMPOSE_DIR}/prod.yml")

    print_status(f"Copying env files to {project_env.project_domain}")
    copy_to_remote(BASE_ENV_FILE, f"{project_env.prod_app_path}/env.base")
    copy_to_remote(PROD_ENV_FILE, f"{project_env.prod_app_path}/env")
    run_remote_commands([get_init_swarm_script()])
    ensure_balancer()
    hostmetrics.ensure()

    run_backend_migrations(config)
    if config.go_node and not prod_proxy_routes_nodes():
        # Switching to nodes: the balancer must know the project's nodes (its client and the
        # `node:` routes) before they start, or they are refused and never become healthy.
        # Requests wait for the first node (the proxy's hold) instead of reaching the old port.
        update_prod_proxy()

    # prune: a component dropped from deploy.json (e.g. the old backend after a rewrite) leaves the stack.
    update_swarm(f'{project_env.prod_app_path}/prod.yml', project_env.project_name, f'{get_docker_image_prefix()}-', prune=True)

    if deployed_proxy_image():
        # After the stack update: a container that published the ports itself has stopped.
        balancer_ports.register_prod(config)
    update_prod_proxy()
    check_prod_https()
    # The previous images stay in the registry: keep the newest few (never fatal).
    clean_registry()
