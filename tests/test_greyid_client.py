"""pc greyidclient: the project's OAuth client at Grey ID. Run from the project root:
python3.15 -m unittest discover deploy/tests"""
import json
import os
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault('PROJECT_NAME', 'demo')
os.environ.setdefault('PROJECT_DOMAIN', 'demo.example.com')

from scripts.deploy_config import DeployConfigError, GreyIDConfig, _parse_greyid  # noqa: E402
from unittest import mock  # noqa: E402
import tempfile  # noqa: E402

from scripts import greyid_client  # noqa: E402
from scripts.greyid_client import GreyIDClientError, ensure_client, uses_greyid  # noqa: E402

TOKEN = 'admin-token'


class FakeGreyID(BaseHTTPRequestHandler):
    """POST /api/clients like Grey ID: 401 without the token, 409 for an existing client."""
    existing: set[str] = set()
    requests: list[dict] = []
    rotations = 0

    def do_POST(self) -> None:  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        FakeGreyID.requests.append(body)
        if self.headers.get('Authorization') != f'Bearer {TOKEN}':
            return self._send(401, {'error': 'unauthorized', 'error_description': 'unknown token'})
        if self.path.startswith('/api/clients/') and self.path.endswith('/secret'):
            client = self.path.split('/')[3]
            if client not in FakeGreyID.existing:
                return self._send(404, {'error': 'client_not_found'})
            FakeGreyID.rotations += 1
            return self._send(200, {'client_id': client, 'client_secret': f'rotated{FakeGreyID.rotations}-{client}'})
        if self.path != '/api/clients':
            return self._send(404, {'error': 'not_found'})
        if body['client_id'] in FakeGreyID.existing:
            return self._send(409, {'error': 'client_exists', 'error_description': 'exists'})
        FakeGreyID.existing.add(body['client_id'])
        self._send(201, {'client_id': body['client_id'], 'client_secret': 'secret-' + body['client_id']})

    def _send(self, status: int, body: dict) -> None:
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args) -> None:
        pass


class GreyIDConfigTest(unittest.TestCase):
    def test_default(self) -> None:
        self.assertEqual(_parse_greyid({}), GreyIDConfig())
        self.assertEqual(_parse_greyid({'greyid': {}}).redirect_paths, ('/complete/greyid/',))

    def test_values(self) -> None:
        cfg = _parse_greyid({'greyid': {'enabled': True, 'redirect_paths': ['/auth/greyid/callback']}})
        self.assertEqual(cfg, GreyIDConfig(enabled=True, redirect_paths=('/auth/greyid/callback',)))

    def test_invalid(self) -> None:
        for section in ({'enabled': 'yes'}, {'redirect_paths': []}, {'redirect_paths': ['complete/']},
                        {'redirect_paths': ['//evil.example/']}, {'redirect_paths': ['/a#b']}, {'redirect_paths': '/a'},
                        {'callback': '/a'}, []):
            with self.subTest(section=section), self.assertRaises(DeployConfigError):
                _parse_greyid({'greyid': section})

    def test_uses_greyid(self) -> None:
        self.assertTrue(uses_greyid(GreyIDConfig(), {'GREYID_CLIENT_ID': ''}))
        self.assertFalse(uses_greyid(GreyIDConfig(), {}))
        self.assertTrue(uses_greyid(GreyIDConfig(enabled=True), {}))
        self.assertFalse(uses_greyid(GreyIDConfig(enabled=False), {'GREYID_CLIENT_ID': 'x'}))


class EnsureClientTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.server = HTTPServer(('127.0.0.1', 0), FakeGreyID)
        cls.url = f'http://127.0.0.1:{cls.server.server_port}'
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self) -> None:
        FakeGreyID.existing = set()
        FakeGreyID.requests = []
        FakeGreyID.rotations = 0
        self.saved: dict[str, str] = {}

    def ensure(self, prod_env: dict[str, str], token: str = TOKEN, config: GreyIDConfig = GreyIDConfig(), name: str = 'money'):
        def save(key: str, value: str, create: bool = False) -> None:
            self.assertTrue(create)
            self.saved[key] = value
        return ensure_client(project_name=name, domain=f'{name}.grey.one', config=config, prod_env=prod_env,
                             token=token, api_url=self.url, save=save)

    def test_creates_and_writes_env(self) -> None:
        result = self.ensure({'GREYID_CLIENT_ID': '', 'GREYID_CLIENT_SECRET': ''})
        self.assertTrue(result.created)
        self.assertEqual(self.saved, {'GREYID_CLIENT_ID': 'money', 'GREYID_CLIENT_SECRET': 'secret-money'})
        self.assertEqual(FakeGreyID.requests[0], {
            'client_id': 'money', 'name': 'money',
            'redirect_uris': ['https://money.grey.one/complete/greyid/'],
            'post_logout_redirect_uris': ['https://money.grey.one/'],
        })

    def test_custom_redirect_paths(self) -> None:
        self.ensure({'GREYID_CLIENT_ID': 'x'}, config=GreyIDConfig(redirect_paths=('/auth/greyid/callback', '/b/')),
                    name='greymail')
        self.assertEqual(FakeGreyID.requests[0]['redirect_uris'],
                         ['https://greymail.grey.one/auth/greyid/callback', 'https://greymail.grey.one/b/'])

    def test_skips(self) -> None:
        # No Grey ID in the project, or the secret is already there: no request at all.
        self.assertFalse(self.ensure({}).created)
        self.assertFalse(self.ensure({'GREYID_CLIENT_ID': 'money', 'GREYID_CLIENT_SECRET': 's'}).created)
        self.assertFalse(self.ensure({'GREYID_CLIENT_ID': 'money'}, token='', config=GreyIDConfig(enabled=False)).created)
        self.assertEqual(FakeGreyID.requests, [])
        self.assertEqual(self.saved, {})

    def test_errors(self) -> None:
        with self.assertRaisesRegex(GreyIDClientError, 'GREYID_ADMIN_TOKEN is not set'):
            self.ensure({'GREYID_CLIENT_ID': ''}, token='')
        with self.assertRaisesRegex(GreyIDClientError, 'rejected GREYID_ADMIN_TOKEN'):
            self.ensure({'GREYID_CLIENT_ID': ''}, token='wrong')
        FakeGreyID.existing.add('money')
        with self.assertRaisesRegex(GreyIDClientError, 'already exists.*pc greyidclient --rotate'):
            self.ensure({'GREYID_CLIENT_ID': ''})
        self.assertEqual(self.saved, {})

    def test_dev_client(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            dev, prod, deploy = (os.path.join(d, n) for n in ('env.dev', 'env.prod', 'env.deploy'))
            with open(dev, 'w', encoding='utf-8') as f:
                f.write('PROJECT_DOMAIN=dev.demo.example.com\nGREYID_CLIENT_ID=\nGREYID_CLIENT_SECRET=\n')
            with open(deploy, 'w', encoding='utf-8') as f:
                f.write(f'GREYID_ADMIN_TOKEN={TOKEN}\n')
            env = {'GREYID_API_URL': self.url}
            with mock.patch.object(greyid_client, 'DEV_ENV_FILE', dev), \
                    mock.patch.object(greyid_client, 'PROD_ENV_FILE', prod), \
                    mock.patch.object(greyid_client, 'DEPLOY_ENV_FILE', deploy), \
                    mock.patch.object(greyid_client.project_env, 'project_domain', 'dev.demo.example.com'), \
                    mock.patch.object(greyid_client, 'get_deploy_config', return_value=mock.Mock(greyid=GreyIDConfig())), \
                    mock.patch.dict(os.environ, env), \
                    mock.patch('builtins.print') as printed:
                result = greyid_client.ensure_dev_client()
                self.assertTrue(result.created)
                self.assertIn('env.dev', result.message)
                self.assertFalse(greyid_client.ensure_dev_client().created)  # the secret is there now
                greyid_client.greyiddevclient([])
                # A leaked secret: --rotate writes a new one, never printed.
                greyid_client.greyiddevclient(['--rotate'])
                with self.assertRaises(SystemExit):
                    greyid_client.greyiddevclient(['--force'])
            with open(dev, encoding='utf-8') as f:
                text = f.read()
            self.assertIn('GREYID_CLIENT_ID=demo_dev\n', text)
            self.assertIn('GREYID_CLIENT_SECRET=rotated1-demo_dev\n', text)
            self.assertNotIn('secret-demo_dev', text)
            self.assertNotIn('rotated1-demo_dev', repr(printed.call_args_list))
            self.assertFalse(os.path.exists(prod))
            self.assertNotIn('secret-demo_dev', repr(printed.call_args_list))
            self.assertNotIn('secret-demo_dev', result.message)
        self.assertEqual(FakeGreyID.requests[0], {
            'client_id': 'demo_dev', 'name': 'demo (dev)',
            'redirect_uris': ['https://dev.demo.example.com/complete/greyid/'],
            'post_logout_redirect_uris': ['https://dev.demo.example.com/'],
        })

    def test_rotate(self) -> None:
        def save(key: str, value: str, create: bool = False) -> None:
            self.saved[key] = value
        FakeGreyID.existing.add('money')
        result = greyid_client.rotate_secret(client_id='money', token=TOKEN, api_url=self.url, save=save)
        self.assertTrue(result.created)
        self.assertEqual(self.saved['GREYID_CLIENT_ID'], 'money')
        self.assertTrue(self.saved['GREYID_CLIENT_SECRET'].startswith('rotated'))
        self.assertNotIn(self.saved['GREYID_CLIENT_SECRET'], result.message)
        with self.assertRaisesRegex(GreyIDClientError, 'no Grey ID client nope'):
            greyid_client.rotate_secret(client_id='nope', token=TOKEN, api_url=self.url, save=save)
        with self.assertRaisesRegex(GreyIDClientError, 'rejected GREYID_ADMIN_TOKEN'):
            greyid_client.rotate_secret(client_id='money', token='wrong', api_url=self.url, save=save)
        with self.assertRaisesRegex(GreyIDClientError, 'GREYID_ADMIN_TOKEN is not set'):
            greyid_client.rotate_secret(client_id='money', token='', api_url=self.url, save=save)

    def test_unreachable(self) -> None:
        with self.assertRaisesRegex(GreyIDClientError, 'unreachable'):
            ensure_client(project_name='money', domain='money.grey.one', config=GreyIDConfig(),
                          prod_env={'GREYID_CLIENT_ID': ''}, token=TOKEN, api_url='http://127.0.0.1:9',
                          save=lambda *a, **k: None)


if __name__ == '__main__':
    unittest.main()
