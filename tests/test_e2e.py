"""`pc e2e`: the Playwright version, the prepared variables and the docker run of the tests.

Run from the project root: python3.15 -m unittest discover deploy/tests
"""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# scripts.constants reads the environment on import
os.environ.setdefault('PROJECT_NAME', 'demo')
os.environ.setdefault('PROJECT_DOMAIN', 'demo.example.com')

from scripts import e2e  # noqa: E402
from scripts.errors import UsageError  # noqa: E402


class PlaywrightVersionTest(unittest.TestCase):
    def version(self, package: dict | None) -> str:
        with tempfile.TemporaryDirectory() as d:
            if package is not None:
                with open(os.path.join(d, 'package.json'), 'w') as f:
                    json.dump(package, f)
            return e2e.playwright_version(d)

    def test_exact_version(self) -> None:
        self.assertEqual(self.version({'devDependencies': {'@playwright/test': '1.66.0'}}), '1.66.0')
        self.assertEqual(self.version({'dependencies': {'@playwright/test': '1.65.2'}}), '1.65.2')

    def test_refused(self) -> None:
        for package in (None, {}, {'devDependencies': {'@playwright/test': '^1.66.0'}}):
            with self.subTest(package=package), self.assertRaises(UsageError):
                self.version(package)


class PreparedTest(unittest.TestCase):
    def test_variables(self) -> None:
        self.assertEqual(e2e.parse_prepared('E2E_USER_SESSION=terra_session=abc\n\nE2E_X=\n'),
                         {'E2E_USER_SESSION': 'terra_session=abc', 'E2E_X': ''})

    def test_other_output_is_refused(self) -> None:
        for line in ('loading fixtures', 'PATH=/bin', 'e2e_lower=1', 'E2E_=1'):
            with self.subTest(line=line), self.assertRaises(UsageError):
                e2e.parse_prepared(line)


class DockerArgsTest(unittest.TestCase):
    def args(self, dev: bool, environ: dict[str, str] | None = None) -> list[str]:
        with mock.patch.dict(os.environ, environ or {}, clear=False):
            return e2e.docker_args(
                image='deploy-playwright:v1.66.0', url='https://dev.demo.example.com', dev=dev,
                variables={'E2E_USER_SESSION': 's=1'},
                certificates=[('demo', '/certs-host/demo.crt'), ('media_demo', '/certs-host/media_demo.crt')],
                domains=['dev.demo.example.com', 'media.dev.demo.example.com'], args=['--grep', '@smoke'], tty=False)

    def envs(self, cmd: list[str]) -> dict[str, str]:
        return dict(cmd[i + 1].split('=', 1) for i, a in enumerate(cmd) if a == '-e')

    def test_dev(self) -> None:
        cmd = self.args(dev=True, environ={'E2E_TOKEN': 't', 'CI': '1', 'SECRET': 'x'})
        self.assertIn('/certs-host/demo.crt:/certs/demo.crt:ro', cmd)
        self.assertIn('/certs-host/media_demo.crt:/certs/media_demo.crt:ro', cmd)
        self.assertIn('dev.demo.example.com:host-gateway', cmd)
        self.assertIn('media.dev.demo.example.com:host-gateway', cmd)
        self.assertIn('demo-e2e-node-modules:/e2e/node_modules', cmd)
        env = self.envs(cmd)
        self.assertEqual(env['E2E_DEV'], '1')
        self.assertEqual(env['E2E_TOKEN'], 't')
        self.assertEqual(env['E2E_USER_SESSION'], 's=1')
        self.assertEqual(env['CI'], '1')
        self.assertNotIn('SECRET', env, 'only E2E_* and CI reach the tests')
        self.assertEqual(cmd[-4:], ['bash', e2e.SCRIPT_MOUNT, '--grep', '@smoke'])
        self.assertEqual(cmd[-5], 'deploy-playwright:v1.66.0')

    def test_production(self) -> None:
        cmd = self.args(dev=False)
        self.assertFalse([a for a in cmd if a.startswith('/certs-host/') or a.endswith(':host-gateway')],
                         'no dev certificates or hosts for another site')
        self.assertEqual(self.envs(cmd)['E2E_DEV'], '0')

    def test_prepared_wins_over_the_environment(self) -> None:
        cmd = self.args(dev=True, environ={'E2E_USER_SESSION': 'stale'})
        self.assertEqual(self.envs(cmd)['E2E_USER_SESSION'], 's=1')


if __name__ == '__main__':
    unittest.main()
