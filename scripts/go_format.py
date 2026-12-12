"""gofmt before a production build of the Go backend.

`deployprod` refuses Go sources that gofmt would change, before the version bump (no side
effects). gofmt runs in the image the production binary is built with (GO_IMAGE): the same Go
version as the compiler, and no Go on the host is needed. Only the files under git are checked,
except vendor/ and testdata/ (vendored code and test inputs may be unformatted on purpose).
"""
import os
import subprocess

from scripts.compose.go_image import GO_IMAGE
from scripts.deploy_config import DeployConfigError

SKIPPED_DIRS = ('vendor', 'testdata')


def go_sources(listed: list[str]) -> list[str]:
    """The .go files of `git ls-files` worth checking."""
    return [
        path for path in listed
        if path.endswith('.go') and not any(part in SKIPPED_DIRS for part in path.split('/')[:-1])
    ]


def gofmt_command(go_dir: str, files: list[str]) -> list[str]:
    """gofmt -l of the files in the build image, the sources mounted read-only."""
    return ['docker', 'run', '--rm', '-v', f'{go_dir}:/src:ro', '-w', '/src', GO_IMAGE, 'gofmt', '-l', '--', *files]


def unformatted_message(files: list[str]) -> str:
    listed = '\n'.join(f'  {f}' for f in files)
    return (
        f'gofmt would change {len(files)} Go file(s) of go_backend/:\n{listed}\n'
        'Format them (cd go_backend && gofmt -w .) and commit, then deploy again.'
    )


def check_go_format(go_dir: str) -> None:
    """Raise DeployConfigError when gofmt would change a tracked Go file of go_dir."""
    listed = subprocess.run(
        ['git', '-C', go_dir, 'ls-files', '-z', '--', '.'], check=True, capture_output=True, text=True,
    ).stdout.split('\0')
    files = go_sources([f for f in listed if f])
    if not files:
        return
    result = subprocess.run(gofmt_command(os.path.abspath(go_dir), files), capture_output=True, text=True)
    if result.returncode != 0:
        # A syntax error: gofmt names it; the build would fail on it anyway.
        raise DeployConfigError(f'gofmt failed in go_backend/:\n{result.stderr.strip() or result.stdout.strip()}')
    unformatted = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if unformatted:
        raise DeployConfigError(unformatted_message(unformatted))
