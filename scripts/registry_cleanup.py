"""Old versions of the project's images in the registry (GitHub Container Registry only).

Every deploy pushes a new ``latest`` and leaves the previous one there untagged, so the packages
grow without end. ``deployprod`` (after a converged update) and ``dc cleanregistry`` keep the
newest ``KEEP`` images of each repository of the project (``<project>-<component>``) — enough to
roll back — and delete the older versions through the GitHub API.

An image is a manifest index whose platform manifests and attestations are package versions of
their own: a kept image keeps them. The roots (versions no other version refers to) are what is
counted; their children are read from the registry (``/v2/…/manifests/<digest>``). If a manifest
cannot be read, nothing is deleted from that repository. Deleting needs a token with
``delete:packages`` (``REGISTRY_PASSWORD``, a classic personal access token): without it the
cleanup warns and changes nothing.
"""
import base64
import json
from concurrent.futures import ThreadPoolExecutor
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any

from scripts.constants import project_env
from scripts.deploy_config import get_deploy_config
from scripts.printing import print_status, print_warning

KEEP = 10
# Manifests read at once (one request each: hundreds for a repository never cleaned).
PARALLEL = 4
# Tries of a manifest read: ghcr.io may not answer one of many in time.
TRIES = 3
API = 'https://api.github.com'
MANIFEST_TYPES = ', '.join([
    'application/vnd.oci.image.index.v1+json',
    'application/vnd.docker.distribution.manifest.list.v2+json',
    'application/vnd.oci.image.manifest.v1+json',
    'application/vnd.docker.distribution.manifest.v2+json',
])


class CleanupError(Exception):
    pass


@dataclass
class Version:
    id: int
    digest: str
    created: str
    tags: list[str] = field(default_factory=list)


def plan(versions: list[Version], children: dict[str, list[str]], keep: int) -> list[Version]:
    """The versions to delete: all but the ``keep`` newest roots (and every tagged one), with the
    children of the kept ones. ``children``: digest → the digests its index refers to."""
    referenced = {c for kids in children.values() for c in kids}
    roots = sorted((v for v in versions if v.digest not in referenced), key=lambda v: v.created, reverse=True)
    kept: set[str] = set()

    def keep_tree(digest: str) -> None:
        if digest in kept:
            return
        kept.add(digest)
        for child in children.get(digest, []):
            keep_tree(child)

    for i, root in enumerate(roots):
        if i < keep or root.tags:
            keep_tree(root.digest)
    return [v for v in versions if v.digest not in kept]


def _api(token: str, method: str, path: str) -> tuple[Any, dict[str, str]]:
    req = urllib.request.Request(API + path, method=method, headers={
        'Authorization': f'Bearer {token}', 'Accept': 'application/vnd.github+json', 'X-GitHub-Api-Version': '2022-11-28',
    })
    with urllib.request.urlopen(req, timeout=30) as resp:
        body = resp.read()
        return (json.loads(body) if body else None), dict(resp.headers)


def _owner_path(token: str, owner: str) -> str:
    data, _ = _api(token, 'GET', f'/users/{urllib.parse.quote(owner)}')
    return ('orgs' if data.get('type') == 'Organization' else 'users') + '/' + urllib.parse.quote(owner)


def _versions(token: str, owner_path: str, package: str) -> list[Version]:
    out: list[Version] = []
    page = 1
    while True:
        data, _ = _api(token, 'GET', f'/{owner_path}/packages/container/{urllib.parse.quote(package)}/versions?per_page=100&page={page}')
        if not data:
            return out
        for v in data:
            tags = v.get('metadata', {}).get('container', {}).get('tags', []) or []
            out.append(Version(id=v['id'], digest=v['name'], created=v['created_at'], tags=list(tags)))
        page += 1


def _registry_token(host: str, repository: str, username: str, password: str) -> str:
    basic = base64.b64encode(f'{username}:{password}'.encode()).decode()
    req = urllib.request.Request(f'https://{host}/token?scope=repository:{repository}:pull&service={host}',
                                 headers={'Authorization': f'Basic {basic}'})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read())['token']


def _children(host: str, repository: str, token: str, digest: str) -> list[str]:
    req = urllib.request.Request(f'https://{host}/v2/{repository}/manifests/{digest}',
                                 headers={'Authorization': f'Bearer {token}', 'Accept': MANIFEST_TYPES})
    with urllib.request.urlopen(req, timeout=30) as resp:
        manifest = json.loads(resp.read())
    return [m['digest'] for m in manifest.get('manifests', []) if isinstance(m, dict) and 'digest' in m]


def clean_package(package: str, keep: int = KEEP, dry_run: bool = False) -> int:
    """Deletes the old versions of one repository; how many (or would be, dry_run)."""
    host, owner = project_env.registry_hostname, project_env.registry_namespace
    token = project_env.registry_password or ''
    try:
        owner_path = _owner_path(token, owner)
        versions = _versions(token, owner_path, package)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return 0  # never pushed
        raise CleanupError(f'{package}: the versions are not listed (HTTP {e.code})') from e
    if len(versions) <= keep:
        return 0
    print_status(f'Registry: {package}: {len(versions)} versions, reading their manifests')
    repository = f'{owner}/{package}'
    registry_token = _registry_token(host, repository, project_env.registry_username or '', token)

    def read(v: Version) -> tuple[str, list[str]]:
        for attempt in range(TRIES):
            try:
                return v.digest, _children(host, repository, registry_token, v.digest)
            except (OSError, KeyError, ValueError) as e:  # URLError, timeouts, a bad answer
                if attempt == TRIES - 1:
                    raise CleanupError(f'{package}: the manifest {v.digest} is not read ({e}): nothing deleted') from e
        raise AssertionError('unreachable')

    with ThreadPoolExecutor(max_workers=PARALLEL) as pool:
        children = dict(pool.map(read, versions))
    doomed = plan(versions, children, keep)
    if dry_run:
        return len(doomed)
    if doomed:
        print_status(f'Registry: {package}: deleting {len(doomed)} old versions')
    deleted = 0
    for v in doomed:
        try:
            _api(token, 'DELETE', f'/{owner_path}/packages/container/{urllib.parse.quote(package)}/versions/{v.id}')
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                raise CleanupError(
                    f'{package}: deleting needs a token with delete:packages (REGISTRY_PASSWORD in env.deploy)') from e
            raise CleanupError(f'{package}: version {v.id} is not deleted (HTTP {e.code})') from e
        deleted += 1
    return deleted


def project_packages() -> list[str]:
    return [f'{project_env.project_name}-{component}' for component in get_deploy_config().components]


def clean_registry(keep: int = KEEP, dry_run: bool = False) -> None:
    """The cleanup of every repository of the project; problems are warnings (never fatal)."""
    if project_env.registry_hostname != 'ghcr.io':
        print_warning(f'Registry cleanup: only ghcr.io is supported, not {project_env.registry_hostname}')
        return
    for package in project_packages():
        try:
            n = clean_package(package, keep, dry_run)
        except Exception as e:  # never fatal: the deploy is done, the next one cleans up
            print_warning(f'Registry cleanup: {package}: {e}')
            continue
        if n:
            print_status(f'Registry: {package}: {n} old versions {"would be " if dry_run else ""}deleted (kept the newest {keep})')


def cleanregistry(args: list[str]) -> None:
    """dc cleanregistry [--dry-run] [--keep N]"""
    keep, dry_run = KEEP, False
    it = iter(args)
    for arg in it:
        if arg == '--dry-run':
            dry_run = True
        elif arg == '--keep':
            keep = int(next(it, '0'))
        else:
            raise SystemExit('usage: dc cleanregistry [--dry-run] [--keep N]')
    if keep < 1:
        raise SystemExit('--keep: at least 1')
    clean_registry(keep, dry_run)
