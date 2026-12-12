"""Build and push the balancer image only when its sources changed.

The image `<registry>/<namespace>/deploy-proxy:<PROXY_VERSION>` is shared by every project and
server, and PROXY_VERSION is bumped with every change of proxy/: an image of a version, once
published, never needs to change. Its build inputs (the Dockerfile, go.mod, go.sum and the Go
sources, plus the target platform) are fingerprinted and stored as a label; before a deploy the
label of the published image is read from the registry:

- the same fingerprint: nothing to build or push;
- no such image, or one published before the label existed: build (reusing a local image that
  already carries the fingerprint) and push;
- another fingerprint under the same version: proxy/ changed without a PROXY_VERSION bump — stop,
  a push would silently replace the balancer of every server that pulls this tag;
- the registry cannot be asked: build and push, as before.
"""
import glob
import hashlib
import json
import os
import subprocess
from dataclasses import dataclass
from typing import Literal

from scripts.errors import EnvConfigError
from scripts.nextjs_image import FINGERPRINT_LABEL, image_labels

PLATFORM = 'linux/amd64'

RemoteState = Literal['found', 'missing', 'unknown']


def build_files(proxy_dir: str) -> list[str]:
    """The files the proxy Dockerfile copies (go.mod, go.sum, *.go) and the Dockerfile itself."""
    names = ['Dockerfile', 'go.mod', 'go.sum']
    names += sorted(os.path.basename(path) for path in glob.glob(os.path.join(proxy_dir, '*.go')))
    return names


def source_fingerprint(proxy_dir: str) -> str:
    digest = hashlib.sha256(f'platform:{PLATFORM}'.encode())
    for name in build_files(proxy_dir):
        path = os.path.join(proxy_dir, name)
        if not os.path.isfile(path):
            continue
        with open(path, 'rb') as f:
            content = f.read()
        digest.update(b'\0' + name.encode() + b'\0' + hashlib.sha256(content).digest())
    return digest.hexdigest()


def _labels_of(image_config: object) -> dict[str, str]:
    """Labels from `imagetools inspect --format '{{json .Image}}'`: one config, or one per platform."""
    if not isinstance(image_config, dict):
        return {}
    if 'config' not in image_config:
        image_config = image_config.get(PLATFORM, {})
        if not isinstance(image_config, dict):
            return {}
    labels = (image_config.get('config') or {}).get('Labels') or {}
    return labels if isinstance(labels, dict) else {}


def remote_labels(image: str) -> tuple[RemoteState, dict[str, str]]:
    """Labels of the published image; needs a registry login for private packages."""
    result = subprocess.run(
        ['docker', 'buildx', 'imagetools', 'inspect', image, '--format', '{{json .Image}}'],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding='utf-8',
    )
    if result.returncode != 0:
        if 'not found' in result.stderr.lower():
            return 'missing', {}
        return 'unknown', {}
    try:
        return 'found', _labels_of(json.loads(result.stdout or 'null'))
    except json.JSONDecodeError:
        return 'unknown', {}


@dataclass(frozen=True)
class ProxyPlan:
    image: str
    fingerprint: str
    # Build (or reuse the local image carrying the fingerprint) and push
    publish: bool
    reason: str


PROXY_SOURCES = ('deploy/proxy', 'PROXY_VERSION in deploy/scripts/compose/services.py')


def plan(image: str, fingerprint: str, state: RemoteState, labels: dict[str, str],
         sources: tuple[str, str] = PROXY_SOURCES) -> ProxyPlan:
    """sources: the directory of the image and where its version is set, for the error."""
    published = labels.get(FINGERPRINT_LABEL)
    if state == 'found' and published == fingerprint:
        return ProxyPlan(image, fingerprint, False, f'{image} is published and unchanged')
    if state == 'found' and published:
        raise EnvConfigError(
            f'{sources[0]} differs from the published {image}: bump {sources[1]} '
            '(the tag is shared by every server)'
        )
    reason = {
        'found': f'{image} was published without a source fingerprint',
        'missing': f'{image} is not in the registry yet',
        'unknown': f'the registry did not answer for {image}',
    }[state]
    return ProxyPlan(image, fingerprint, True, reason)


def plan_publish(image: str, proxy_dir: str, sources: tuple[str, str] = PROXY_SOURCES) -> ProxyPlan:
    return plan(image, source_fingerprint(proxy_dir), *remote_labels(image), sources=sources)


def local_image_is_current(proxy_plan: ProxyPlan) -> bool:
    return image_labels(proxy_plan.image).get(FINGERPRINT_LABEL) == proxy_plan.fingerprint
