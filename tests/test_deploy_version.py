"""deployprod's version: bumped and committed by default, kept with --no-bump (greyci).

Run from the project root: python3.15 -m unittest discover deploy/tests
"""
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault('PROJECT_NAME', 'demo')
os.environ.setdefault('PROJECT_DOMAIN', 'demo.example.com')

from scripts import deploy_production, release  # noqa: E402
from scripts.errors import UsageError  # noqa: E402


class ArgsTest(unittest.TestCase):
    def test_parse(self) -> None:
        self.assertTrue(deploy_production.parse_deploy_args(None))
        self.assertTrue(deploy_production.parse_deploy_args([]))
        self.assertFalse(deploy_production.parse_deploy_args(['--no-bump']))
        with self.assertRaises(UsageError):
            deploy_production.parse_deploy_args(['--bump'])


class VersionTest(unittest.TestCase):
    def run_deploy(self, args: list[str] | None) -> tuple[str, list[str], str]:
        """The version file after a deploy stopped after the release, the commands run, env.prod."""
        with tempfile.TemporaryDirectory() as tmp:
            version_file, env_prod = os.path.join(tmp, 'version'), os.path.join(tmp, 'env.prod')
            with open(version_file, 'w') as f:
                f.write('1.4.7\n')
            with open(env_prod, 'w') as f:
                f.write('PROJECT_VERSION=1.4.6\n')
            commands: list[str] = []
            real_save = release.save_env_option
            patches = [
                mock.patch.object(release, 'VERSION_FILE', version_file),
                mock.patch.object(release, 'save_env_option',
                                  lambda k, v, create=False: real_save(k, v, env_file=env_prod, create=create)),
                mock.patch.object(release, 'run_command', commands.append),
                mock.patch.object(release, 'sentry_release', lambda v: commands.append(f'sentry {v}')),
            ]
            stop = RuntimeError('stop after the release')
            with mock.patch.multiple(
                deploy_production, check_registry_config=mock.Mock(), login_registry=mock.Mock(),
                plan_proxy_image=mock.Mock(), build_images=mock.Mock(), upload_images=mock.Mock(),
                ensure_secret_key=mock.Mock(), check_go_format=mock.Mock(), check_container_files=mock.Mock(),
                hostmetrics=mock.Mock(), collect_static=mock.Mock(side_effect=stop),
            ):
                for p in patches:
                    p.start()
                try:
                    with self.assertRaises(RuntimeError):
                        deploy_production.deploy_production(args)
                finally:
                    mock.patch.stopall()
            with open(version_file) as f, open(env_prod) as g:
                return f.read().strip(), commands, g.read()

    def test_bump_by_default(self) -> None:
        version, commands, env = self.run_deploy(None)
        self.assertEqual(version, '1.4.8')
        self.assertIn('git commit environment/version -m "Version 1.4.8"', ' '.join(commands))
        self.assertIn('sentry 1.4.8', commands)
        self.assertIn('PROJECT_VERSION=1.4.8', env)

    def test_no_bump(self) -> None:
        version, commands, env = self.run_deploy(['--no-bump'])
        self.assertEqual(version, '1.4.7')
        self.assertEqual(commands, ['sentry 1.4.7'])  # no commit
        self.assertIn('PROJECT_VERSION=1.4.7', env)  # the containers still get the version


if __name__ == '__main__':
    unittest.main()
