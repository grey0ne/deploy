"""scripts.server: the production server address when the local resolver does not know the domain
yet. Run from the project root: python3.15 -m unittest discover deploy/tests"""
import json
import os
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault('PROJECT_NAME', 'demo')
os.environ.setdefault('PROJECT_DOMAIN', 'demo.example.com')

from scripts import server  # noqa: E402
from scripts.constants import project_env  # noqa: E402


class FakeDoH(BaseHTTPRequestHandler):
    """DNS over HTTPS (JSON): a CNAME then the A record for new.example.com, nothing else."""

    def do_GET(self) -> None:  # noqa: N802
        if 'name=new.example.com' in self.path and self.headers.get('Accept') == 'application/dns-json':
            body = {'Status': 0, 'Answer': [{'type': 5, 'data': 'edge.example.net.'}, {'type': 1, 'data': '203.0.113.7'}]}
        else:
            body = {'Status': 3}
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args) -> None:
        pass


class ServerAddressTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.doh = HTTPServer(('127.0.0.1', 0), FakeDoH)
        threading.Thread(target=cls.doh.serve_forever, daemon=True).start()
        cls.resolvers = ('http://127.0.0.1:9/dns-query', f'http://127.0.0.1:{cls.doh.server_port}/resolve')

    @classmethod
    def tearDownClass(cls) -> None:
        cls.doh.shutdown()
        cls.doh.server_close()

    def setUp(self) -> None:
        server.host_of.cache_clear()
        self.addCleanup(server.host_of.cache_clear)
        for target, value in ((server, ('DOH_RESOLVERS', self.resolvers)), (project_env, ('project_domain', 'new.example.com'))):
            patcher = mock.patch.object(target, value[0], value[1])
            patcher.start()
            self.addCleanup(patcher.stop)

    def unresolvable(self):
        # Only the lookup of the domain fails (urllib still reaches the fake DoH server).
        return mock.patch.object(server, 'resolves_locally', return_value=False)

    def test_public_address_skips_failing_resolver_and_cname(self) -> None:
        self.assertEqual(server.public_address('new.example.com'), '203.0.113.7')
        self.assertIsNone(server.public_address('missing.example.com'))

    def test_domain_used_when_it_resolves(self) -> None:
        with mock.patch.object(server, 'resolves_locally', return_value=True):
            self.assertEqual(server.ssh_command(), ['ssh', 'root@new.example.com'])
            self.assertEqual(server.scp_command('a', '/b'), ['scp', 'a', 'root@new.example.com:/b'])

    def test_public_address_when_not_resolving_locally(self) -> None:
        with self.unresolvable():
            self.assertEqual(server.ssh_command(),
                             ['ssh', '-o', 'HostKeyAlias=new.example.com', 'root@203.0.113.7'])
            self.assertEqual(server.scp_command('a', '/b'),
                             ['scp', '-o', 'HostKeyAlias=new.example.com', 'a', 'root@203.0.113.7:/b'])

    def test_explicit_target_as_given(self) -> None:
        with self.unresolvable():
            self.assertEqual(server.ssh_command('root@1.2.3.4'), ['ssh', 'root@1.2.3.4'])

    def test_unknown_everywhere_keeps_the_domain(self) -> None:
        with self.unresolvable(), mock.patch.object(project_env, 'project_domain', 'missing.example.com'), \
                mock.patch.object(project_env, 'do_token', ''):
            self.assertEqual(server.ssh_command(), ['ssh', 'root@missing.example.com'])

    def test_zone_record_when_no_resolver_has_it(self) -> None:
        # Created a moment ago: public DNS still answers "no such host", the zone has it.
        from scripts import do_utils
        with self.unresolvable(), mock.patch.object(project_env, 'project_domain', 'missing.example.com'), \
                mock.patch.object(project_env, 'do_token', 't'), \
                mock.patch.object(do_utils, 'list_domain_zones', return_value=['example.com']), \
                mock.patch.object(do_utils, 'get_a_records', return_value=[{'data': '203.0.113.9'}]) as records:
            self.assertEqual(server.ssh_command(),
                             ['ssh', '-o', 'HostKeyAlias=missing.example.com', 'root@203.0.113.9'])
        records.assert_called_once_with('example.com', 'missing.example.com')

    def test_zone_api_failure_keeps_the_domain(self) -> None:
        from scripts import do_utils
        with self.unresolvable(), mock.patch.object(project_env, 'project_domain', 'missing.example.com'), \
                mock.patch.object(project_env, 'do_token', 't'), \
                mock.patch.object(do_utils, 'list_domain_zones', side_effect=OSError('down')):
            self.assertEqual(server.ssh_command(), ['ssh', 'root@missing.example.com'])

    def test_https_error_reports_connection_failure(self) -> None:
        with self.unresolvable():
            self.assertIsNotNone(server.https_error('missing.example.com', timeout=1))


if __name__ == '__main__':
    unittest.main()
