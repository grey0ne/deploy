"""The old versions of the images in ghcr.io (scripts/registry_cleanup.py).

Run from the project root: python3.15 -m unittest discover deploy/tests
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault('PROJECT_NAME', 'demo')
os.environ.setdefault('PROJECT_DOMAIN', 'demo.example.com')

from unittest import mock  # noqa: E402

from scripts import registry_cleanup  # noqa: E402
from scripts.registry_cleanup import Version, plan  # noqa: E402


def image(n: int, tags: list[str] | None = None) -> tuple[list[Version], dict[str, list[str]]]:
    """An index (deploy n) with its platform manifest and attestation, as ghcr lists them."""
    day = f'2026-12-{n:02d}T00:00:00Z'
    index, platform, attestation = f'sha256:i{n}', f'sha256:p{n}', f'sha256:a{n}'
    return ([Version(n * 10, index, day, tags or []), Version(n * 10 + 1, platform, day), Version(n * 10 + 2, attestation, day)],
            {index: [platform, attestation], platform: [], attestation: []})


class PlanTest(unittest.TestCase):
    def build(self, count: int) -> tuple[list[Version], dict[str, list[str]]]:
        versions: list[Version] = []
        children: dict[str, list[str]] = {}
        for n in range(1, count + 1):
            v, c = image(n, ['latest'] if n == count else None)
            versions += v
            children |= c
        return versions, children

    def test_keeps_the_newest_with_their_children(self) -> None:
        versions, children = self.build(5)
        doomed = {v.digest for v in plan(versions, children, keep=2)}
        self.assertEqual(doomed, {f'sha256:{k}{n}' for n in (1, 2, 3) for k in 'ipa'})

    def test_tagged_and_few_kept(self) -> None:
        versions, children = self.build(3)
        self.assertEqual(plan(versions, children, keep=5), [])
        # An old tagged image stays, whatever its age.
        versions[0].tags = ['v1']
        doomed = {v.digest for v in plan(versions, children, keep=1)}
        self.assertEqual(doomed, {'sha256:i2', 'sha256:p2', 'sha256:a2'})

    def test_single_manifests(self) -> None:
        versions = [Version(i, f'sha256:m{i}', f'2026-12-{i:02d}T00:00:00Z') for i in range(1, 6)]
        doomed = plan(versions, {v.digest: [] for v in versions}, keep=3)
        self.assertEqual([v.digest for v in doomed], ['sha256:m1', 'sha256:m2'])


class FailureTest(unittest.TestCase):
    def test_never_fatal(self) -> None:
        with mock.patch.object(registry_cleanup, 'project_packages', return_value=['demo-django', 'demo-nextjs']), \
                mock.patch.object(registry_cleanup.project_env, 'registry_hostname', 'ghcr.io'), \
                mock.patch.object(registry_cleanup, 'clean_package', side_effect=[TimeoutError('read timed out'), 3]) as clean, \
                mock.patch.object(registry_cleanup, 'print_warning') as warn:
            registry_cleanup.clean_registry()
        self.assertEqual(clean.call_count, 2)
        self.assertIn('read timed out', warn.call_args[0][0])

    def test_manifest_read_retried(self) -> None:
        versions = [Version(i, f'sha256:m{i}', f'2026-12-{i:02d}T00:00:00Z') for i in range(1, 13)]
        calls: list[str] = []

        def children(host: str, repo: str, token: str, digest: str) -> list[str]:
            calls.append(digest)
            if digest == 'sha256:m1' and calls.count(digest) < 3:
                raise TimeoutError('slow')
            return []

        with mock.patch.object(registry_cleanup, '_owner_path', return_value='users/x'), \
                mock.patch.object(registry_cleanup, '_versions', return_value=versions), \
                mock.patch.object(registry_cleanup, '_registry_token', return_value='t'), \
                mock.patch.object(registry_cleanup, '_children', side_effect=children), \
                mock.patch.object(registry_cleanup, 'print_status'):
            self.assertEqual(registry_cleanup.clean_package('demo-django', keep=10, dry_run=True), 2)
        self.assertEqual(calls.count('sha256:m1'), 3)


if __name__ == '__main__':
    unittest.main()
