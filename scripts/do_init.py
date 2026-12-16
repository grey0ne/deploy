import time

from scripts.do_utils import (
    get_or_create_droplet, get_or_create_project, get_public_address, list_droplets,
    ensure_a_record,
    get_or_create_pg_cluster, get_existing_pg_cluster,
    add_pg_firewall_rule,
    DOException
)
from scripts.helpers import save_env_option
from scripts.db_user import DatabaseUserError, setup_database_user
from scripts.infra_scripts import InfraScriptError, find_scripts, project_script_env, run_infra_scripts
from scripts.droplet_choice import NewDroplet, choose_droplet
from scripts.greyid_client import GreyIDClientError, ensure_project_client
from scripts.server_logs import ServerLogsError, setup_log_rotation
from scripts.spaces import SpacesError, ensure_project_spaces
from scripts.constants import (
    project_env, STATUS_CHECK_INTERVAL
)
from scripts.paths import DEPLOY_ENV_FILE


def _resolve(domain: str) -> str | None:
    """Where the domain points now, asked of public DNS: a local lookup of a domain without a record
    yet would make the local resolver cache "no such host" past the record's creation below."""
    from scripts.server import public_address
    return public_address(domain)


def _remote() -> bool:
    """deploy.json go.transport "remote": the project runs on a machine of its own (pc deployremote)."""
    from scripts.deploy_config import get_deploy_config
    return get_deploy_config().go_remote


def init_do_infra():
    REQUIRED_VARS: dict[str, str | None] = {
        'DO_TOKEN': project_env.do_token,
        'PROJECT_NAME': project_env.project_name,
        'PROJECT_DOMAIN': project_env.project_domain,
    }

    for var_name, value in REQUIRED_VARS.items():
        if not value:
            where = DEPLOY_ENV_FILE if var_name == 'DO_TOKEN' else 'environment/env.prod'
            print(f"{var_name} is not set (expected in {where})")
            return
    # A remote project (pc deployremote) needs only the domain at the balancer's server, its Spaces
    # and its Grey ID client: no droplet of its own, database, infrascripts or server settings.
    remote = _remote()
    # Asked before anything is created: an existing droplet or a new one from the template
    choice = choose_droplet(
        list_droplets(),
        NewDroplet(
            name=project_env.do_droplet_name,
            size=project_env.do_droplet_size or '',
            region=project_env.do_region or '',
            image=project_env.do_droplet_os_image or '',
        ),
        preferred_name=project_env.do_droplet_name,
        domain_address=_resolve(project_env.project_domain),
        allow_new=not remote,
    )
    if choice.droplet is None and not project_env.do_ssh_fingerprint:
        print("DO_KEY_FINGERPRINT is not set: a new droplet needs the SSH key to log in")
        return
    save_env_option('DO_DROPLET_NAME', choice.name, create=True)
    if remote:
        address = get_public_address(choice.droplet) if choice.droplet else None
        if address is None:
            raise DOException(f"Droplet {choice.name} doesn't have a public address, aborting")
        print(f"DNS record for the balancer's droplet {choice.name} with IP {address}")
        ensure_a_record(project_env.project_domain, address)
        _ensure_project_services()
        return
    project_data = get_or_create_project(project_env.project_name, project_env.project_description)
    print(f"Using DO project {project_env.project_name} with id {project_data['id']}")
    droplet_data = choice.droplet or get_or_create_droplet(choice.name, project_data["id"])
    public_address = get_public_address(droplet_data)
    if public_address is None:
        raise DOException(f"Active droplet {choice.name} doesn't have public address, aborting")
    print(f"DNS record for droplet {choice.name} with IP {public_address}")
    ensure_a_record(project_env.project_domain, public_address)
    pg_cluster = get_or_create_pg_cluster(project_env.pg_cluster_name, project_data["id"])
    cluster_status = pg_cluster['status']
    cluster_id = pg_cluster['id']
    while cluster_status == "creating":
        print(f"Postgres Cluster status is {cluster_status}. Cluster init could take up to 5 minutes")
        time.sleep(STATUS_CHECK_INTERVAL * 5)
        pg_cluster = get_existing_pg_cluster(project_env.pg_cluster_name)
        if pg_cluster is not None:
            cluster_status = pg_cluster['status']
    add_pg_firewall_rule(cluster_id, droplet_data['id'])
    # The project's own database user, granted in SQL from the droplet (the cluster admits only
    # droplets). Writes DATABASE_NAME/HOST/PORT/USER/PASSWORD into env.prod.
    try:
        setup_database_user(f'root@{public_address}', pg_cluster)
    except DatabaseUserError as e:
        print(f"Database user not set up: {e}")
        print("After fixing it run `pc dbuser` (a new droplet needs `pc initprod` first)")
    # The project's own preparation of the server (infrascripts/*.sh)
    if find_scripts():
        try:
            run_infra_scripts(f'root@{public_address}', project_script_env())
        except InfraScriptError as e:
            print(f"Infra scripts stopped: {e}")
            print("After fixing it run `pc infrascripts`")
    # Log size limits of the (shared) server: idempotent, restarts nothing but journald
    try:
        for line in setup_log_rotation(f'root@{public_address}'):
            print(f"Log rotation: {line}")
    except ServerLogsError as e:
        print(f"Log rotation not set up: {e}")
        print("After fixing it run `pc logrotation`")
    _ensure_project_services()


def _ensure_project_services() -> None:
    # Spaces buckets of the S3_*_BUCKET variables and the project's key (when env.prod has none)
    try:
        ensure_project_spaces(report=print)
    except SpacesError as e:
        print(f"Spaces not set up: {e}")
        print("After fixing it run `pc spaces`")
    # The OAuth client at Grey ID (projects that sign in with it and have no secret yet)
    try:
        print(ensure_project_client().message)
    except GreyIDClientError as e:
        print(f"Grey ID client not set up: {e}")
        print("After fixing it run `pc greyidclient`")