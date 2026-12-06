"""Skip the production Next.js build when nothing that goes into the image has changed.

Every deploy bumps NEXT_PUBLIC_VERSION, which Next.js inlines into the bundle (Sentry release), so
docker's own layer cache can never reuse `npm run build`. Instead the inputs of the build are
fingerprinted — the files of the build context, the Dockerfile and its .dockerignore, the build
args and NEXT_PUBLIC_* values except the version — and stored as a label of the image. When the
local image already carries the current fingerprint it is pushed and deployed as is: same digest,
so the swarm does not even restart the service, and its Sentry release stays the version it was
built with (that release exists in Sentry, and its source maps were uploaded under it).

The context files are the ones git sees (tracked + untracked not ignored, submodules included)
plus `.env.*` files of the context root; the .dockerignore next to the Dockerfile leaves out the
ignored build artifacts (node_modules, .next), so the image is built from the fingerprinted files.
Without git the fingerprint is None and the image is always rebuilt.
"""
import hashlib
import json
import os
import subprocess
from collections.abc import Iterator, Mapping

FINGERPRINT_LABEL = 'deploy.source-fingerprint'
VERSION_LABEL = 'deploy.version'
# Changes every deploy and is the very thing that must not trigger a rebuild
VERSION_VARIABLE = 'NEXT_PUBLIC_VERSION'


def _git_files(directory: str) -> list[str] | None:
    """Paths (relative to directory) of tracked and untracked not ignored files, None outside git."""
    result = subprocess.run(
        ['git', '-C', directory, 'ls-files', '-z', '--cached', '--others', '--exclude-standard', '--deduplicate'],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    )
    if result.returncode != 0:
        return None
    files: list[str] = []
    for path in sorted(set(filter(None, result.stdout.decode('utf-8', 'surrogateescape').split('\0')))):
        full = os.path.join(directory, path)
        if os.path.isdir(full) and not os.path.islink(full):
            # A submodule (gitlink): its own files
            nested = _git_files(full)
            if nested is None:
                return None
            files.extend(os.path.join(path, sub) for sub in nested)
        else:
            files.append(path)
    return files


def _file_chunks(path: str) -> Iterator[bytes]:
    if os.path.islink(path):
        yield b'link:' + os.readlink(path).encode('utf-8', 'surrogateescape')
        return
    with open(path, 'rb') as f:
        while chunk := f.read(1 << 20):
            yield chunk


def source_fingerprint(context: str, dockerfile: str, inputs: Mapping[str, str]) -> str | None:
    """sha256 of everything the build depends on; None when the context is not in a git work tree."""
    files = _git_files(context)
    if files is None:
        return None
    # Ignored by git, but sent to the build and read by Next.js (.env.local, .env.production.local);
    # .env itself is written by the deploy and covered by the NEXT_PUBLIC_* inputs
    files = sorted(set(files) | {
        name for name in os.listdir(context) if name.startswith('.env.') and os.path.isfile(os.path.join(context, name))
    })
    digest = hashlib.sha256()
    digest.update(json.dumps(sorted(inputs.items())).encode())
    sources = [('Dockerfile', dockerfile), ('.dockerignore', f'{dockerfile}.dockerignore')]
    sources += [(f'context/{path}', os.path.join(context, path)) for path in files]
    for name, path in sources:
        if not os.path.lexists(path):
            continue  # tracked but deleted in the work tree
        digest.update(b'\0' + name.encode('utf-8', 'surrogateescape') + b'\0')
        file_digest = hashlib.sha256()
        for chunk in _file_chunks(path):
            file_digest.update(chunk)
        digest.update(file_digest.digest())
    return digest.hexdigest()


def build_inputs(build_args: Mapping[str, str], environ: Mapping[str, str], has_secret: bool) -> dict[str, str]:
    """Values besides the files that change the built image (the version excluded)."""
    inputs = {f'arg:{key}': value for key, value in build_args.items()}
    inputs |= {
        f'env:{key}': value for key, value in environ.items()
        if key.startswith('NEXT_PUBLIC_') and key != VERSION_VARIABLE
    }
    # Built without the token, the source maps were not uploaded: rebuild once it is configured
    inputs['secret:sentry_release_token'] = str(has_secret)
    return inputs


def image_labels(image: str) -> dict[str, str]:
    """Labels of a local image; empty when there is no such image."""
    result = subprocess.run(
        ['docker', 'image', 'inspect', '--format', '{{json .Config.Labels}}', image],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, encoding='utf-8',
    )
    if result.returncode != 0:
        return {}
    labels = json.loads(result.stdout.strip() or 'null')
    return labels if isinstance(labels, dict) else {}


def is_up_to_date(image: str, fingerprint: str | None) -> bool:
    return fingerprint is not None and image_labels(image).get(FINGERPRINT_LABEL) == fingerprint
