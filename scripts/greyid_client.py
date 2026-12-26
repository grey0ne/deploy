"""``greyidclient`` (also run by initinfra): the project's OAuth client at Grey ID.

Projects sign their users in with Grey ID (https://id.grey.one). A project that uses it (a
``GREYID_CLIENT_ID`` line in env.prod, or deploy.json ``greyid.enabled``) and has no
``GREYID_CLIENT_SECRET`` yet gets a confidential client ``PROJECT_NAME`` created through the
admin API of Grey ID (``POST /api/clients``, bearer token ``GREYID_ADMIN_TOKEN`` from
~/environment/env.deploy: a personal access token of an administrator, issued at
https://id.grey.one/tokens), with the redirect URIs ``https://PROJECT_DOMAIN`` + each of
deploy.json ``greyid.redirect_paths``. The client id and the secret (shown by Grey ID only once)
are written into env.prod; ``deployprod`` then hands them to the containers.

``greyiddevclient`` does the same for development: the client ``PROJECT_NAME_dev`` with the
redirect URIs on the dev domain (PROJECT_DOMAIN of env.dev), written into env.dev. The token is
read from ~/environment/env.deploy directly (dev commands never load it into the environment).

An existing client is not touched: its secret cannot be read back. ``--rotate`` (``pc greyidclient
--rotate``, ``pc greyiddevclient --rotate``) issues a new one (``POST /api/clients/<id>/secret``)
and writes it into the env file: for a leaked secret, or an env file that lost it. The old secret
stops working at once — in production the running containers fail sign-ins until ``deployprod``.
The secret is never printed.
"""
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

from scripts.constants import project_env
from scripts.deploy_config import GreyIDConfig, get_deploy_config
from scripts.env_files import parse_env_file
from scripts.helpers import save_env_option
from scripts.paths import DEPLOY_ENV_FILE, DEV_ENV_FILE, PROD_ENV_FILE
from scripts.printing import print_error, print_status, print_warning

DEFAULT_API_URL = 'https://id.grey.one'
# Where an administrator of Grey ID issues the token (GREYID_ADMIN_TOKEN).
TOKENS_PAGE = f'{DEFAULT_API_URL}/tokens'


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


def client_request(project_name: str, domain: str, config: GreyIDConfig, name: str | None = None) -> dict:
    base = f'https://{domain}'
    return {
        'client_id': project_name,
        'name': name or project_name,
        'redirect_uris': [base + path for path in config.redirect_paths],
        'post_logout_redirect_uris': [base + '/'],
    }


def post_client(api_url: str, token: str, payload: dict | None, timeout: float = 30,
                path: str = '/api/clients') -> tuple[int, dict]:
    """POST to the admin API (default: create a client); the JSON answer also for error statuses
    (their message: error_description of the older answers, message of go_utils apix)."""
    request = urllib.request.Request(
        api_url.rstrip('/') + path,
        data=json.dumps(payload if payload is not None else {}).encode(),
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
    client_name: str | None = None,
    env_name: str = 'env.prod',
    uses: bool | None = None,
) -> Result:
    """Create the client ``project_name`` unless the project does not use Grey ID or the env file
    (``prod_env``: the values of ``env_name``) already has its secret."""
    if not (uses if uses is not None else uses_greyid(config, prod_env)):
        return Result(False, f'The project does not use Grey ID (no GREYID_CLIENT_ID in {env_name}): skipped')
    if prod_env.get('GREYID_CLIENT_SECRET'):
        return Result(False, f'GREYID_CLIENT_SECRET is already in {env_name}: the Grey ID client is not touched')
    if not token:
        raise GreyIDClientError(
            f'GREYID_ADMIN_TOKEN is not set in {DEPLOY_ENV_FILE}. Create one at {TOKENS_PAGE} '
            '(signed in as an administrator of Grey ID), then add GREYID_ADMIN_TOKEN=<token> to that file'
        )
    payload = client_request(project_name, domain, config, client_name)
    status, body = post_client(api_url, token, payload)
    if status == 201 and body.get('client_secret'):
        save('GREYID_CLIENT_ID', str(body.get('client_id') or project_name), create=True)
        save('GREYID_CLIENT_SECRET', str(body['client_secret']), create=True)
        return Result(True, f'Grey ID client {project_name} created (redirect URIs: '
                            f'{", ".join(payload["redirect_uris"])}); GREYID_CLIENT_ID and GREYID_CLIENT_SECRET written to {env_name}')
    description = body.get('error_description') or body.get('message') or body.get('error') or 'no details'
    if status == 409:
        raise GreyIDClientError(
            f'The Grey ID client {project_name} already exists and its secret cannot be read back: '
            f'issue a new one with `{rotate_command(env_name)}` (the old secret stops working at once)'
        )
    raise _api_error(status, description)


def rotate_command(env_name: str) -> str:
    return 'pc greyiddevclient --rotate' if env_name == 'env.dev' else 'pc greyidclient --rotate'


def _api_error(status: int, description: str) -> GreyIDClientError:
    if status == 401:
        return GreyIDClientError(f'Grey ID rejected GREYID_ADMIN_TOKEN ({description}): create a new token at '
                                 f'{TOKENS_PAGE} (signed in as an administrator of Grey ID)')
    if status == 403:
        return GreyIDClientError(f'Grey ID refused GREYID_ADMIN_TOKEN ({description}): its owner is no longer an '
                                 f'administrator of Grey ID; create a token at {TOKENS_PAGE} as one')
    return GreyIDClientError(f'Grey ID answered {status}: {description}')


def rotate_secret(*, client_id: str, token: str, api_url: str, save=save_env_option, env_name: str = 'env.prod') -> Result:
    """A new secret of the client (the old one stops working at once), written into the env file."""
    if not token:
        raise GreyIDClientError(f'GREYID_ADMIN_TOKEN is not set in {DEPLOY_ENV_FILE}')
    status, body = post_client(api_url, token, None, path=f'/api/clients/{urllib.parse.quote(client_id)}/secret')
    if status == 200 and body.get('client_secret'):
        save('GREYID_CLIENT_ID', client_id, create=True)
        save('GREYID_CLIENT_SECRET', str(body['client_secret']), create=True)
        return Result(True, f'A new secret of the Grey ID client {client_id} is in {env_name} (the old one no longer works)')
    description = body.get('error_description') or body.get('message') or body.get('error') or 'no details'
    if status == 404:
        raise GreyIDClientError(f'There is no Grey ID client {client_id}: create it without --rotate')
    raise _api_error(status, description)


def dev_client_id(project_name: str) -> str:
    return f'{project_name}_dev'


def ensure_project_client(rotate: bool = False) -> Result:
    """ensure_client for the current project (env files already loaded by dc); rotate: a new secret
    of the existing client."""
    if rotate:
        return rotate_secret(client_id=project_env.project_name, token=os.environ.get('GREYID_ADMIN_TOKEN', ''),
                             api_url=os.environ.get('GREYID_API_URL') or DEFAULT_API_URL,
                             save=lambda key, value, create=False: save_env_option(key, value, PROD_ENV_FILE, create=create))
    return ensure_client(
        project_name=project_env.project_name,
        domain=project_env.project_domain,
        config=get_deploy_config().greyid,
        prod_env=parse_env_file(PROD_ENV_FILE) if os.path.exists(PROD_ENV_FILE) else {},
        token=os.environ.get('GREYID_ADMIN_TOKEN', ''),
        api_url=os.environ.get('GREYID_API_URL') or DEFAULT_API_URL,
    )


def _env_values(path: str) -> dict[str, str]:
    return parse_env_file(path) if os.path.exists(path) else {}


def ensure_dev_client(rotate: bool = False) -> Result:
    """ensure_client for development: `<name>_dev` on the dev domain, written into env.dev. The
    project uses Grey ID when deploy.json says so or env.dev or env.prod has GREYID_CLIENT_ID.
    rotate: a new secret of the existing dev client."""
    dev_save = lambda key, value, create=False: save_env_option(key, value, DEV_ENV_FILE, create=create)  # noqa: E731
    if rotate:
        return rotate_secret(client_id=dev_client_id(project_env.project_name),
                             token=_env_values(DEPLOY_ENV_FILE).get('GREYID_ADMIN_TOKEN', ''),
                             api_url=os.environ.get('GREYID_API_URL') or DEFAULT_API_URL, save=dev_save, env_name='env.dev')
    config = get_deploy_config().greyid
    dev_env = _env_values(DEV_ENV_FILE)
    uses = config.enabled if config.enabled is not None else (
        'GREYID_CLIENT_ID' in dev_env or 'GREYID_CLIENT_ID' in _env_values(PROD_ENV_FILE))
    name = project_env.project_name
    return ensure_client(
        project_name=dev_client_id(name),
        client_name=f'{name} (dev)',
        domain=project_env.project_domain,
        config=config,
        prod_env=dev_env,
        token=_env_values(DEPLOY_ENV_FILE).get('GREYID_ADMIN_TOKEN', ''),
        api_url=os.environ.get('GREYID_API_URL') or DEFAULT_API_URL,
        save=dev_save,
        env_name='env.dev',
        uses=uses,
    )


def _run(ensure) -> None:
    try:
        result = ensure()
    except GreyIDClientError as e:
        print_error(str(e))
        raise SystemExit(1) from e
    (print_status if result.created else print_warning)(result.message)


def _rotate_flag(args: list[str], command: str) -> bool:
    if args not in ([], ['--rotate']):
        raise SystemExit(f'usage: pc {command} [--rotate]')
    return args == ['--rotate']


def greyiddevclient(args: list[str]) -> None:
    """pc greyiddevclient [--rotate]"""
    rotate = _rotate_flag(args, 'greyiddevclient')
    _run(lambda: ensure_dev_client(rotate))


def greyidclient(args: list[str]) -> None:
    """pc greyidclient [--rotate]"""
    rotate = _rotate_flag(args, 'greyidclient')
    _run(lambda: ensure_project_client(rotate))
    if rotate:
        print_warning('Production still runs with the old secret: sign-ins fail until `pc deployprod`')
