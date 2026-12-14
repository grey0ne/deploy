"""SECRET_KEY of the Go backend (scripts/secret_key.py): generated once into env.dev / env.prod.

Run from the project root: python3.15 -m unittest discover deploy/tests
"""
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# scripts.constants reads the environment on import
os.environ.setdefault('PROJECT_NAME', 'demo')
os.environ.setdefault('PROJECT_DOMAIN', 'demo.example.com')

from scripts import secret_key  # noqa: E402
from scripts.compose import generate  # noqa: E402


class EnsureTest(unittest.TestCase):
    def env_file(self, text: str) -> str:
        with tempfile.NamedTemporaryFile('w', suffix='.env', delete=False) as f:
            f.write(text)
        self.addCleanup(os.remove, f.name)
        return f.name

    def test_generated_once(self) -> None:
        path = self.env_file('A=1\n')
        with mock.patch.dict(os.environ, {}, clear=False), mock.patch('builtins.print'):
            os.environ.pop(secret_key.SECRET_VAR, None)
            value = secret_key.ensure_secret_key(path)
            self.assertGreaterEqual(len(value), 32)  # go_utils secretkey.MinLen
            self.assertEqual(secret_key.ensure_secret_key(path), value)
        with open(path, encoding='utf-8') as env:
            self.assertEqual(env.read(), f'A=1\nSECRET_KEY={value}\n')

    def test_empty_line_filled(self) -> None:
        # The copy of an env example has "SECRET_KEY=": its line gets the value.
        path = self.env_file('SECRET_KEY=\nB=2\n')
        with mock.patch.dict(os.environ, {secret_key.SECRET_VAR: ''}), mock.patch('builtins.print'):
            value = secret_key.ensure_secret_key(path)
        with open(path, encoding='utf-8') as env:
            self.assertEqual(env.read(), f'SECRET_KEY={value}\nB=2\n')

    def test_existing_kept(self) -> None:
        path = self.env_file('SECRET_KEY=mine\n')
        with mock.patch.dict(os.environ, {secret_key.SECRET_VAR: 'mine'}):
            self.assertEqual(secret_key.ensure_secret_key(path), 'mine')
        with open(path, encoding='utf-8') as env:
            self.assertEqual(env.read(), 'SECRET_KEY=mine\n')


class DevComposeTest(unittest.TestCase):
    def generate(self, go: bool) -> mock.Mock:
        config = mock.Mock()
        config.go.enabled = go
        with mock.patch.multiple(generate, get_deploy_config=mock.Mock(return_value=config), ensure_secret_key=mock.DEFAULT,
                                 write_fastapi_dockerfiles=mock.DEFAULT, write_go_dockerfiles=mock.DEFAULT,
                                 render_dev_compose=mock.DEFAULT, render_dev_balancer_compose=mock.DEFAULT,
                                 render_dev_shared_compose=mock.DEFAULT, print_status=mock.DEFAULT) as patched:
            generate.generate_dev_compose_files()
        return patched['ensure_secret_key']

    def test_only_with_go(self) -> None:
        from scripts.paths import DEV_ENV_FILE
        self.generate(go=True).assert_called_once_with(DEV_ENV_FILE)
        self.generate(go=False).assert_not_called()


if __name__ == '__main__':
    unittest.main()
