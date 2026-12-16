"""deploy.json bus: the project's client of the balancer's message bus (scripts/bus.py).

The bus itself is tested in proxy/bus_test.go. Run from the project root: python3.15 -m unittest discover deploy/tests
"""
import hashlib
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# scripts.constants reads the environment on import
os.environ.setdefault('PROJECT_NAME', 'demo')
os.environ.setdefault('PROJECT_DOMAIN', 'demo.example.com')

from scripts import bus  # noqa: E402
from scripts.compose import services  # noqa: E402
from scripts.deploy_config import (  # noqa: E402
    BusBrowserConfig, DeployConfig, DeployConfigError, GoConfig, _parse_bus,
)
from scripts.proxy import configuration  # noqa: E402

GO_BUS = DeployConfig(go=GoConfig(enabled=True), default_backend='go', bus_enabled=True)


class ConfigTest(unittest.TestCase):
    def test_parse(self) -> None:
        self.assertEqual(_parse_bus({}), (False, None))
        self.assertEqual(_parse_bus({'bus': {'enabled': True}}), (True, None))
        self.assertEqual(
            _parse_bus({'bus': {'enabled': True, 'browser': {'public': ['main_page', 'game.*'], 'auth': '/api/bus/auth'}}}),
            (True, BusBrowserConfig(path='/_bus', public=('main_page', 'game.*'), auth='/api/bus/auth')),
        )
        for data in (
            {'bus': True}, {'bus': {'enabled': 'yes'}}, {'bus': {'enabled': True, 'channels': []}},
            {'bus': {'browser': {'public': ['x']}}},  # browser without the bus
            {'bus': {'enabled': True, 'browser': {}}},  # nothing to subscribe to
            {'bus': {'enabled': True, 'browser': {'public': ['Game']}}},
            {'bus': {'enabled': True, 'browser': {'public': ['drawr.*'], 'path': '/'}}},
            {'bus': {'enabled': True, 'browser': {'auth': 'api/auth'}}},
            {'bus': {'enabled': True, 'browser': {'public': ['x'], 'origin': '*'}}},
        ):
            with self.subTest(data=data), self.assertRaises(DeployConfigError):
                _parse_bus(data)


class SectionTest(unittest.TestCase):
    def test_own_namespace_and_only_the_hash(self) -> None:
        section = bus.bus_section('greymail', 'secret-token')
        client = section['clients'][0]
        self.assertEqual(client['name'], 'greymail')
        self.assertEqual(client['publish'], ['greymail.*'])
        self.assertEqual(client['subscribe'], ['greymail.*'])
        self.assertEqual(client['token_sha256'], hashlib.sha256(b'secret-token').hexdigest())
        rendered = configuration.render_sites([], section)
        self.assertIn('bus:', rendered)
        self.assertNotIn('secret-token', rendered)

    def test_no_bus_section_without_bus(self) -> None:
        self.assertNotIn('bus', configuration.render_sites([]))

    def test_token_generated_once(self) -> None:
        with tempfile.NamedTemporaryFile('w', suffix='.env', delete=False) as f:
            f.write('A=1\n')
        with mock.patch.dict(os.environ, {}, clear=False), mock.patch('builtins.print'):
            os.environ.pop(bus.TOKEN_VAR, None)
            token = bus.ensure_token(f.name)
            self.assertGreaterEqual(len(token), 32)
            self.assertEqual(bus.ensure_token(f.name), token)
        with open(f.name, encoding='utf-8') as env:
            self.assertEqual(env.read(), f'A=1\n{bus.TOKEN_VAR}={token}\n')


class TokenKeptTest(unittest.TestCase):
    def test_a_token_in_the_file_is_never_replaced(self) -> None:
        """Not loaded into the environment (a test, another command): the file's token stays."""
        with tempfile.NamedTemporaryFile('w', suffix='.env', delete=False) as f:
            f.write('A=1\nBUS_TOKEN=kept-token-0123456789abcdef0123456789\n')
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(bus.TOKEN_VAR, None)
            self.assertEqual(bus.ensure_token(f.name), 'kept-token-0123456789abcdef0123456789')
        with open(f.name, encoding='utf-8') as env:
            self.assertEqual(env.read(), 'A=1\nBUS_TOKEN=kept-token-0123456789abcdef0123456789\n')


class ComposeTest(unittest.TestCase):
    def test_backends_get_the_url(self) -> None:
        for compose in (services.build_dev_compose(GO_BUS), services.build_prod_compose(GO_BUS, go_image='img')):
            go = next(s for name, s in compose['services'].items() if name.endswith('go'))
            self.assertEqual(go['environment']['BUS_URL'], 'ws://proxy:7070/bus')
        plain = services.build_prod_compose(DeployConfig(go=GoConfig(enabled=True), default_backend='go'), go_image='img')
        go = next(s for name, s in plain['services'].items() if name.endswith('go'))
        self.assertNotIn('BUS_URL', go.get('environment', {}))

    def test_balancer_listens_without_publishing(self) -> None:
        for compose in (services.build_dev_balancer_compose(), services.build_prod_balancer_compose()):
            proxy = compose['services']['proxy']
            self.assertIn('-bus', proxy['command'])
            self.assertEqual(proxy['command'][proxy['command'].index('-bus') + 1], ':7070')
            self.assertEqual(proxy['command'][proxy['command'].index('-metrics') + 1], ':9090')
            published = [p if isinstance(p, str) else str(p['published']) for p in proxy['ports']]
            self.assertFalse(any('7070' in p or '9090' in p for p in published))


if __name__ == '__main__':
    unittest.main()
