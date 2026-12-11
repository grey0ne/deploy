"""``greyidclient`` (also run by initinfra): the project's OAuth client at Grey ID.

Projects sign their users in with Grey ID (https://id.grey.one). A project that uses it (a
``GREYID_CLIENT_ID`` line in env.prod, or deploy.json ``greyid.enabled``) and has no
``GREYID_CLIENT_SECRET`` yet gets a confidential client ``PROJECT_NAME`` created through the
admin API of Grey ID (``POST /api/clients``, bearer token ``GREYID_ADMIN_TOKEN`` from
~/environment/env.deploy), with the redirect URIs ``https://PROJECT_DOMAIN`` + each of
deploy.json ``greyid.redirect_paths``. The client id and the secret (shown by Grey ID only once)
are written into env.prod; ``deployprod`` then hands them to the containers.

An existing client is never touched: its secret cannot be read back, only rotated by hand at
https://id.grey.one/admin/.
"""
import json
import os
import urllib.error
import urllib.request
from dataclasses import dataclass

from scripts.constants import project_env
from scripts.deploy_config import GreyIDConfig, get_deploy_config
from scripts.env_files import parse_env_file
from scripts.helpers import save_env_option
from scripts.paths import DEPLOY_ENV_FILE, PROD_ENV_FILE
from scripts.printing import print_error, print_status, print_warning

DEFAULT_API_URL = 'https://id.grey.one'


class GreyIDClientError(Exception):
    pass


@dataclass(frozen=True)
class Result:
    created: bool
    message: str


def uses_greyid(config: GreyIDConfig, prod_env: dict[str, str]) -> bool:
    if config.enabled is not None:
        return config.enabled
    return 'GREYID_CLIENT_ID' in prod_env


def client_request(project_name: str, domain: str, config: GreyIDConfig) -> dict:
    base = f'https://{domain}'
    return {
        'client_id': project_name,
        'name': project_name,
        'redirect_uris': [base + path for path in config.redirect_paths],
        'post_logout_redirect_uris': [base + '/'],
    }


def post_client(api_url: str, token: str, payload: dict, timeout: float = 30) -> tuple[int, dict]:
    """POST /api/clients; the JSON answer also for error statuses (their error_description)."""
    request = urllib.request.Request(
        api_url.rstrip('/') + '/api/clients',
        data=json.dumps(payload).encode(),
        headers={'Authorization': f'Bearer {token}', 'Content-Type': 'application/json', 'Accept': 'application/json'},
        method='POST',
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, json.loads(response.read() or b'{}')
    except urllib.error.HTTPError as e:
        try:
            body = json.loads(e.read() or b'{}')
        except json.JSONDecodeError:
            body = {}
        return e.code, body if isinstance(body, dict) else {}
    except (urllib.error.URLError, OSError) as e:
        raise GreyIDClientError(f'Grey ID is unreachable at {api_url}: {e}') from e


def ensure_client(
    *,
    project_name: str,
    domain: str,
    config: GreyIDConfig,
    prod_env: dict[str, str],
    token: str,
    api_url: str,
    save=save_env_option,
) -> Result:
    """Create the client unless the project does not use Grey ID or already has its secret."""
    if not uses_greyid(config, prod_env):
        return Result(False, 'The project does not use Grey ID (no GREYID_CLIENT_ID in env.prod): skipped')
    if prod_env.get('GREYID_CLIENT_SECRET'):
        return Result(False, 'GREYID_CLIENT_SECRET is already in env.prod: the Grey ID client is not touched')
    if not token:
        raise GreyIDClientError(
            f'GREYID_ADMIN_TOKEN is not set in {DEPLOY_ENV_FILE}. Create one in the greyid project: '
            '`pc execprod api-token create deploy`, then add GREYID_ADMIN_TOKEN=<token> to that file'
        )
    payload = client_request(project_name, domain, config)
    status, body = post_client(api_url, token, payload)
    if status == 201 and body.get('client_secret'):
        save('GREYID_CLIENT_ID', str(body.get('client_id') or project_name), create=True)
        save('GREYID_CLIENT_SECRET', str(body['client_secret']), create=True)
        return Result(True, f'Grey ID client {project_name} created (redirect URIs: '
                            f'{", ".join(payload["redirect_uris"])}); GREYID_CLIENT_ID and GREYID_CLIENT_SECRET written to env.prod')
    description = body.get('error_description') or body.get('error') or 'no details'
    if status == 409:
        raise GreyIDClientError(
            f'The Grey ID client {project_name} already exists and its secret cannot be read back. '
            f'Rotate the secret at {api_url.rstrip("/")}/admin/clients/{project_name} and put it into env.prod as '
            'GREYID_CLIENT_SECRET (GREYID_CLIENT_ID=' + project_name + ')'
        )
    if status == 401:
        raise GreyIDClientError(f'Grey ID rejected GREYID_ADMIN_TOKEN ({description}): create a new token with '
                                '`pc execprod api-token create <name>` in the greyid project')
    raise GreyIDClientError(f'Grey ID answered {status}: {description}')


def ensure_project_client() -> Result:
    """ensure_client for the current project (env files already loaded by dc)."""
    return ensure_client(
        project_name=project_env.project_name,
        domain=project_env.project_domain,
        config=get_deploy_config().greyid,
        prod_env=parse_env_file(PROD_ENV_FILE) if os.path.exists(PROD_ENV_FILE) else {},
        token=os.environ.get('GREYID_ADMIN_TOKEN', ''),
        api_url=os.environ.get('GREYID_API_URL') or DEFAULT_API_URL,
    )


def greyidclient() -> None:
    """dc greyidclient"""
    try:
        result = ensure_project_client()
    except GreyIDClientError as e:
        print_error(str(e))
        raise SystemExit(1) from e
    (print_status if result.created else print_warning)(result.message)
