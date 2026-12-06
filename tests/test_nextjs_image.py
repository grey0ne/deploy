"""The production Next.js image is rebuilt only when its sources or build inputs change.

Run from the project root: python3.15 -m unittest discover deploy/tests
"""
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# scripts.constants reads the environment on import
os.environ.setdefault('PROJECT_NAME', 'demo')
os.environ.setdefault('PROJECT_DOMAIN', 'demo.example.com')

from scripts import commands, nextjs_image  # noqa: E402


def git(directory: str, *args: str) -> None:
    subprocess.run(
        ['git', '-C', directory, '-c', 'user.email=t@t', '-c', 'user.name=t', '-c', 'protocol.file.allow=always', *args],
        check=True, capture_output=True,
    )


def write(path: str, content: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w', encoding='utf-8') as f:
        f.write(content)


class FingerprintTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        self.app = os.path.join(self.root, 'app')
        self.dockerfile = os.path.join(self.root, 'Dockerfile')
        write(self.dockerfile, 'FROM node\n')
        write(os.path.join(self.app, 'page.tsx'), 'export default 1\n')
        write(os.path.join(self.app, '.gitignore'), '/node_modules\n/.next\n.env*\n')
        git(self.app, 'init', '-q')
        git(self.app, 'add', '.')
        git(self.app, 'commit', '-qm', 'init')

    def fingerprint(self, inputs: dict[str, str] | None = None) -> str | None:
        return nextjs_image.source_fingerprint(self.app, self.dockerfile, inputs or {})

    def test_stable_without_changes(self):
        self.assertIsNotNone(self.fingerprint())
        self.assertEqual(self.fingerprint(), self.fingerprint())

    def test_changes_with_tracked_and_new_files(self):
        before = self.fingerprint()
        write(os.path.join(self.app, 'page.tsx'), 'export default 2\n')
        changed = self.fingerprint()
        self.assertNotEqual(before, changed)
        write(os.path.join(self.app, 'components', 'new.tsx'), 'x\n')  # untracked, not ignored
        self.assertNotEqual(changed, self.fingerprint())

    def test_deleted_file_changes_it(self):
        before = self.fingerprint()
        os.remove(os.path.join(self.app, 'page.tsx'))
        self.assertNotEqual(before, self.fingerprint())

    def test_ignored_artifacts_and_generated_env_do_not_matter(self):
        before = self.fingerprint()
        write(os.path.join(self.app, 'node_modules', 'pkg', 'index.js'), 'x\n')
        write(os.path.join(self.app, '.next', 'cache'), 'x\n')
        write(os.path.join(self.app, '.env'), 'NEXT_PUBLIC_VERSION=1.2.3\n')
        self.assertEqual(before, self.fingerprint())

    def test_local_env_files_matter(self):
        before = self.fingerprint()
        write(os.path.join(self.app, '.env.production.local'), 'NEXT_PUBLIC_X=1\n')
        self.assertNotEqual(before, self.fingerprint())

    def test_dockerfile_and_dockerignore_matter(self):
        before = self.fingerprint()
        write(f'{self.dockerfile}.dockerignore', 'node_modules\n')
        with_ignore = self.fingerprint()
        self.assertNotEqual(before, with_ignore)
        write(self.dockerfile, 'FROM node:2\n')
        self.assertNotEqual(with_ignore, self.fingerprint())

    def test_inputs_matter(self):
        self.assertNotEqual(self.fingerprint({'a': '1'}), self.fingerprint({'a': '2'}))

    def test_submodule_files_are_included(self):
        lib = os.path.join(self.root, 'lib')
        write(os.path.join(lib, 'util.ts'), 'v1\n')
        git(lib, 'init', '-q')
        git(lib, 'add', '.')
        git(lib, 'commit', '-qm', 'init')
        git(self.app, 'submodule', 'add', '-q', lib, 'lib')
        before = self.fingerprint()
        write(os.path.join(self.app, 'lib', 'util.ts'), 'v2\n')  # uncommitted change inside the submodule
        self.assertNotEqual(before, self.fingerprint())

    def test_outside_git_is_none(self):
        outside = tempfile.mkdtemp(dir=self.root)
        with mock.patch.dict(os.environ, {'GIT_CEILING_DIRECTORIES': self.root}):
            self.assertIsNone(nextjs_image.source_fingerprint(outside, self.dockerfile, {}))


class BuildInputsTest(unittest.TestCase):
    def test_version_is_excluded(self):
        environ = {'NEXT_PUBLIC_VERSION': '0.0.7', 'NEXT_PUBLIC_GTAG': 'G-1', 'HOME': '/root'}
        inputs = nextjs_image.build_inputs({'PROJECT_NAME': 'demo'}, environ, has_secret=True)
        self.assertEqual(inputs, {
            'arg:PROJECT_NAME': 'demo', 'env:NEXT_PUBLIC_GTAG': 'G-1', 'secret:sentry_release_token': 'True',
        })


class BuildNextjsImageTest(unittest.TestCase):
    def run_build(self, labels: dict[str, str], fingerprint: str | None) -> mock.MagicMock:
        with tempfile.TemporaryDirectory() as app, \
                mock.patch.object(commands, 'NEXTJS_DIR', app), \
                mock.patch.object(nextjs_image, 'source_fingerprint', return_value=fingerprint), \
                mock.patch.object(nextjs_image, 'image_labels', return_value=labels), \
                mock.patch.object(commands, 'build_image') as build_image, \
                mock.patch.dict(os.environ, {'NEXT_PUBLIC_VERSION': '0.0.8'}):
            commands.build_nextjs_image()
            self.assertFalse(os.path.exists(os.path.join(app, '.env')))
        return build_image

    def test_skips_when_fingerprint_matches(self):
        build_image = self.run_build({nextjs_image.FINGERPRINT_LABEL: 'abc'}, 'abc')
        build_image.assert_not_called()

    def test_builds_with_labels_when_changed(self):
        build_image = self.run_build({nextjs_image.FINGERPRINT_LABEL: 'old'}, 'new')
        args = build_image.call_args.args[3]
        self.assertIn(f'{nextjs_image.FINGERPRINT_LABEL}=new', args)
        self.assertIn(f'{nextjs_image.VERSION_LABEL}=0.0.8', args)
        self.assertIn('SENTRY_RELEASE=0.0.8', args)

    def test_always_builds_without_fingerprint(self):
        build_image = self.run_build({}, None)
        build_image.assert_called_once()
        self.assertNotIn(f'{nextjs_image.FINGERPRINT_LABEL}=None', build_image.call_args.args[3])


if __name__ == '__main__':
    unittest.main()
