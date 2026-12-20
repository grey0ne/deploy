"""``spaces`` (also run by initinfra): the project's DigitalOcean Spaces buckets and access key.

The buckets of a project are those of deploy.json ``s3.buckets`` (``"media"``: ``PROJECT_NAME-media``),
and the values of ``S3_*_BUCKET`` variables an older env.prod still has (e.g.
``S3_MEDIA_BUCKET=money-media``); each must start with ``PROJECT_NAME-``, so a project never touches
another one's buckets (a ``prod_bucket`` of another name is used, never managed, here). The region
comes from ``S3_ENDPOINT_URL`` when env.prod sets one (``https://<region>.digitaloceanspaces.com``),
else it is the default of the backends (``DEFAULT_ENDPOINT``, go_utils blobx).

The DigitalOcean API manages Spaces access keys (``/v2/spaces/keys``, ``DO_TOKEN``) but not
buckets: those are created through the S3 API. So a temporary full-access key
(``deploy-tmp-<project>``) is created, the missing buckets are created with it (private: public
objects get their ACL per object, ``S3_ACL``), and the key is deleted again, also after a failure
(a leftover of an interrupted run is deleted by the next one).

When env.prod has no ``S3_ACCESS_KEY_ID`` / ``S3_SECRET_KEY``, the project's own key ``<project>``
is created with ``readwrite`` on its buckets only, and both are written into env.prod (the secret
is shown by DigitalOcean only once). An existing key is never changed (the API cannot change
grants): when it misses a bucket, the run says so.

Stdlib only: the S3 requests are signed here (AWS Signature Version 4).
"""
import hashlib
import hmac
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone

DO_API_URL = 'https://api.digitalocean.com'
TEMP_KEY_PREFIX = 'deploy-tmp-'
BUCKET_VARIABLE = re.compile(r'^S3_[A-Z0-9_]*BUCKET$')
BUCKET_NAME = re.compile(r'^[a-z0-9][a-z0-9-]{1,61}[a-z0-9]$')
# The endpoint of the backends' buckets when env.prod names none (go_utils blobx.DefaultEndpoint).
DEFAULT_ENDPOINT = 'https://ams3.digitaloceanspaces.com'
SPACES_ENDPOINT = re.compile(r'^https://([a-z0-9]+)\.digitaloceanspaces\.com/?$')
EMPTY_SHA256 = hashlib.sha256(b'').hexdigest()
# A new key may take a few seconds to work in the S3 API.
KEY_PROPAGATION_TIMEOUT = 60


class SpacesError(Exception):
    pass


@dataclass
class Result:
    created_buckets: list[str] = field(default_factory=list)
    key_created: bool = False


def project_buckets(project_name: str, prod_env: dict[str, str], configured: tuple[str, ...] = ()) -> list[str]:
    """The bucket names of deploy.json (``configured``) and of the S3_*_BUCKET variables (sorted,
    without duplicates)."""
    names = sorted({*configured, *(v.strip() for k, v in prod_env.items() if BUCKET_VARIABLE.match(k) and v.strip())})
    for name in names:
        if not BUCKET_NAME.match(name) or '--' in name:
            raise SpacesError(f'Invalid bucket name {name!r}: 3–63 lowercase letters, digits and hyphens')
        if not name.startswith(f'{project_name}-'):
            raise SpacesError(f'Bucket {name!r} does not start with {project_name}-: '
                              'a project manages only buckets named after it')
    return names


def spaces_region(endpoint_url: str) -> str:
    m = SPACES_ENDPOINT.match(endpoint_url.strip())
    if not m:
        raise SpacesError(f'S3_ENDPOINT_URL must be a Spaces endpoint like https://ams3.digitaloceanspaces.com, '
                          f'got {endpoint_url!r}')
    return m.group(1)


# ── S3 requests (Signature Version 4) ────────────────────────────────────────

def _hmac(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode(), hashlib.sha256).digest()


def sign_v4(method: str, url: str, headers: dict[str, str], payload_hash: str, access_key: str, secret_key: str,
            region: str, now: datetime) -> str:
    """The Authorization header of an S3 request; headers must hold every header to sign
    (host, x-amz-date, x-amz-content-sha256 and any other)."""
    u = urllib.parse.urlsplit(url)
    canonical_uri = urllib.parse.quote(u.path or '/', safe='/~')
    query = sorted(urllib.parse.parse_qsl(u.query, keep_blank_values=True))
    canonical_query = '&'.join(f"{urllib.parse.quote(k, safe='-_.~')}={urllib.parse.quote(v, safe='-_.~')}"
                               for k, v in query)
    lowered = sorted((k.lower(), ' '.join(v.split())) for k, v in headers.items())
    canonical_headers = ''.join(f'{k}:{v}\n' for k, v in lowered)
    signed_headers = ';'.join(k for k, _ in lowered)
    canonical_request = '\n'.join([method, canonical_uri, canonical_query, canonical_headers, signed_headers,
                                   payload_hash])
    date = now.strftime('%Y%m%d')
    scope = f'{date}/{region}/s3/aws4_request'
    string_to_sign = '\n'.join(['AWS4-HMAC-SHA256', now.strftime('%Y%m%dT%H%M%SZ'), scope,
                                hashlib.sha256(canonical_request.encode()).hexdigest()])
    key = _hmac(_hmac(_hmac(_hmac(f'AWS4{secret_key}'.encode(), date), region), 's3'), 'aws4_request')
    signature = hmac.new(key, string_to_sign.encode(), hashlib.sha256).hexdigest()
    return f'AWS4-HMAC-SHA256 Credential={access_key}/{scope}, SignedHeaders={signed_headers}, Signature={signature}'


def _error_code(body: bytes) -> str:
    m = re.search(rb'<Code>([^<]+)</Code>', body)
    return m.group(1).decode() if m else ''


@dataclass
class S3:
    endpoint: str  # e.g. https://ams3.digitaloceanspaces.com (path-style requests)
    region: str
    access_key: str
    secret_key: str
    clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)

    def request(self, method: str, path: str) -> tuple[int, str]:
        """(status, S3 error code or '') of a request without a body."""
        url = self.endpoint.rstrip('/') + path
        now = self.clock()
        headers = {
            'host': urllib.parse.urlsplit(url).netloc,
            'x-amz-date': now.strftime('%Y%m%dT%H%M%SZ'),
            'x-amz-content-sha256': EMPTY_SHA256,
        }
        headers['Authorization'] = sign_v4(method, url, headers, EMPTY_SHA256, self.access_key, self.secret_key,
                                           self.region, now)
        del headers['host']  # urllib sets it (the same value)
        req = urllib.request.Request(url, method=method, headers=headers, data=b'' if method == 'PUT' else None)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                resp.read()
                return resp.status, ''
        except urllib.error.HTTPError as e:
            with e:
                return e.code, _error_code(e.read() or b'')
        except (urllib.error.URLError, OSError) as e:
            raise SpacesError(f'Spaces is unreachable at {self.endpoint}: {e}') from e


def bucket_state(s3: S3, bucket: str, sleep: Callable[[float], None] = time.sleep,
                 timeout: float = KEY_PROPAGATION_TIMEOUT, report: Callable[[str], None] = lambda _: None) -> str:
    """'owned', 'missing' or 'foreign' (the name belongs to another account)."""
    waited = 0.0
    while True:
        status, code = s3.request('GET', f'/{bucket}?location')
        if code == 'InvalidAccessKeyId' and waited < timeout:  # the new key is not active yet
            if waited == 0:
                report(f'  the new key is not active in Spaces yet: waiting (up to {int(timeout)} s)…')
            sleep(2)
            waited += 2
            continue
        if status == 200:
            return 'owned'
        if status == 404 or code == 'NoSuchBucket':
            return 'missing'
        if status == 403 and code in ('AccessDenied', ''):
            return 'foreign'
        raise SpacesError(f'Spaces answered {status} {code} for bucket {bucket}')


def create_bucket(s3: S3, bucket: str) -> None:
    status, code = s3.request('PUT', f'/{bucket}')
    if status == 200 or code == 'BucketAlreadyOwnedByYou':
        return
    if code == 'BucketAlreadyExists':
        raise SpacesError(f'The bucket name {bucket} is taken by another account: choose another name')
    raise SpacesError(f'Spaces refused to create bucket {bucket}: {status} {code}')


# ── DigitalOcean API: Spaces keys ────────────────────────────────────────────

@dataclass
class SpacesKeys:
    token: str
    api_url: str = DO_API_URL

    def call(self, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
        req = urllib.request.Request(
            self.api_url.rstrip('/') + path, method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={'Authorization': f'Bearer {self.token}', 'Content-Type': 'application/json',
                     'Accept': 'application/json'},
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read()
                return resp.status, json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            with e:
                raw = e.read() or b'{}'
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                data = {}
            return e.code, data if isinstance(data, dict) else {}
        except (urllib.error.URLError, OSError) as e:
            raise SpacesError(f'The DigitalOcean API is unreachable: {e}') from e

    def _fail(self, what: str, status: int, data: dict) -> SpacesError:
        hint = ' (DO_TOKEN needs the spaces_key scopes)' if status in (401, 403) else ''
        return SpacesError(f'{what}: DigitalOcean answered {status} {data.get("message", "")}{hint}'.rstrip())

    def create(self, name: str, grants: list[dict[str, str]]) -> dict:
        status, data = self.call('POST', '/v2/spaces/keys', {'name': name, 'grants': grants})
        key = data.get('key') or {}
        if status not in (200, 201) or not key.get('access_key') or not key.get('secret_key'):
            raise self._fail(f'Spaces key {name} not created', status, data)
        return key

    def delete(self, access_key: str) -> None:
        status, data = self.call('DELETE', f'/v2/spaces/keys/{urllib.parse.quote(access_key, safe="")}')
        if status not in (200, 202, 204, 404):
            raise self._fail(f'Spaces key {access_key} not deleted', status, data)

    def get(self, access_key: str) -> dict | None:
        status, data = self.call('GET', f'/v2/spaces/keys/{urllib.parse.quote(access_key, safe="")}')
        if status == 404:
            return None
        if status != 200:
            raise self._fail(f'Spaces key {access_key} not read', status, data)
        key = data.get('key')
        if key is None and isinstance(data.get('keys'), list) and data['keys']:
            key = data['keys'][0]
        return key

    def named(self, name: str) -> list[dict]:
        out: list[dict] = []
        page = 1
        while True:
            q = urllib.parse.urlencode({'name': name, 'per_page': 200, 'page': page})
            status, data = self.call('GET', f'/v2/spaces/keys?{q}')
            if status != 200:
                raise self._fail('Spaces keys not listed', status, data)
            keys = data.get('keys') or []
            out.extend(k for k in keys if k.get('name') == name)
            if not (data.get('links') or {}).get('pages', {}).get('next') or not keys:
                return out
            page += 1


# ── the command ──────────────────────────────────────────────────────────────

def ensure_spaces(
    *,
    project_name: str,
    prod_env: dict[str, str],
    token: str,
    configured: tuple[str, ...] = (),
    foreign: tuple[str, ...] = (),
    api_url: str = DO_API_URL,
    s3_endpoint: str | None = None,
    save: Callable[..., None],
    sleep: Callable[[float], None] = time.sleep,
    report: Callable[[str], None] = print,
) -> Result:
    """Create the missing buckets and, without S3 credentials in env.prod, the project's key.
    Every step is reported as it happens (secrets never)."""
    result = Result()
    for bucket in foreign:
        report(f'{bucket} (deploy.json prod_bucket) is not named after {project_name}: used as it is, never managed here')
    buckets = project_buckets(project_name, prod_env, configured)
    if not buckets:
        report('No buckets in deploy.json s3 (nor S3_*_BUCKET in env.prod): no Spaces buckets to set up')
        return result
    if not token:
        raise SpacesError('DO_TOKEN is not set (expected in ~/environment/env.deploy)')
    region = spaces_region(prod_env.get('S3_ENDPOINT_URL', '').strip() or DEFAULT_ENDPOINT)
    endpoint = s3_endpoint or f'https://{region}.digitaloceanspaces.com'
    keys = SpacesKeys(token, api_url)
    report(f'Spaces of {project_name}: buckets {", ".join(buckets)} in {region} (deploy.json s3)')

    temp_name = f'{TEMP_KEY_PREFIX}{project_name}'
    report(f'1. Temporary full-access key {temp_name} (buckets are created through the S3 API)')
    for stale in keys.named(temp_name):
        report(f'  deleting the leftover of an interrupted run ({stale["access_key"]})…')
        keys.delete(stale['access_key'])
    report('  creating…')
    temp = keys.create(temp_name, [{'bucket': '', 'permission': 'fullaccess'}])
    report(f'  created: {temp["access_key"]}')
    try:
        report('2. Buckets')
        s3 = S3(endpoint, region, temp['access_key'], temp['secret_key'])
        for bucket in buckets:
            report(f'  {bucket}: checking…')
            state = bucket_state(s3, bucket, sleep=sleep, report=report)
            if state == 'foreign':
                raise SpacesError(f'The bucket name {bucket} is taken by another account: choose another name')
            if state == 'missing':
                report(f'  {bucket}: missing, creating (private)…')
                create_bucket(s3, bucket)
                result.created_buckets.append(bucket)
                report(f'  {bucket}: created')
            else:
                report(f'  {bucket}: exists, kept as is')
    finally:
        report(f'3. Deleting the temporary key {temp["access_key"]}…')
        keys.delete(temp['access_key'])
        report('  deleted')

    report("4. The project's key")
    access_key = prod_env.get('S3_ACCESS_KEY_ID', '').strip()
    if access_key and prod_env.get('S3_SECRET_KEY', '').strip():
        report(f'  env.prod has S3_ACCESS_KEY_ID {access_key}: checking its grants…')
        existing = keys.get(access_key)
        if existing is None:
            report(f'  {access_key} is not a Spaces key of this DigitalOcean account: remove S3_ACCESS_KEY_ID and '
                   'S3_SECRET_KEY from env.prod and run `pc spaces` again to create one')
            return result
        granted = {g.get('bucket') for g in existing.get('grants') or [] if g.get('permission') in ('readwrite', 'fullaccess')}
        missing = [b for b in buckets if b not in granted and '' not in granted]
        if missing:
            report(f'  the key has no write access to {", ".join(missing)} and the API cannot change grants: remove '
                   'S3_ACCESS_KEY_ID and S3_SECRET_KEY from env.prod, run `pc spaces` again, then delete the old key '
                   f'({access_key}) in the DigitalOcean console')
        else:
            report('  it can write to every bucket: kept')
        return result

    report(f'  env.prod has no key: creating {project_name} with readwrite on {", ".join(buckets)}…')
    key = keys.create(project_name, [{'bucket': b, 'permission': 'readwrite'} for b in buckets])
    save('S3_ACCESS_KEY_ID', key['access_key'], create=True)
    save('S3_SECRET_KEY', key['secret_key'], create=True)
    result.key_created = True
    report(f'  created: {key["access_key"]}; S3_ACCESS_KEY_ID and S3_SECRET_KEY written to env.prod '
           '(the secret is not shown again: `pc deployprod` hands it to the containers)')
    return result


def ensure_project_spaces(report: Callable[[str], None] = print) -> Result:
    """ensure_spaces for the current project (env files already loaded by dc)."""
    from scripts.constants import project_env
    from scripts.deploy_config import get_deploy_config
    from scripts.env_files import parse_env_file
    from scripts.helpers import save_env_option
    from scripts.paths import PROD_ENV_FILE
    name = project_env.project_name
    buckets = [b.prod_bucket for b in get_deploy_config().s3_buckets]
    return ensure_spaces(
        project_name=name,
        prod_env=parse_env_file(PROD_ENV_FILE) if os.path.exists(PROD_ENV_FILE) else {},
        token=project_env.do_token or '',
        configured=tuple(b for b in buckets if b.startswith(f'{name}-')),
        foreign=tuple(b for b in buckets if not b.startswith(f'{name}-')),
        save=save_env_option,
        report=report,
    )


def spaces() -> None:
    """pc spaces"""
    from scripts.printing import print_error, print_status
    try:
        result = ensure_project_spaces(report=print)
    except SpacesError as e:
        print_error(str(e))
        raise SystemExit(1) from e
    created = ', '.join(result.created_buckets) or 'none'
    print_status(f'Spaces ready: buckets created: {created}; new key: {"yes" if result.key_created else "no"}')
