"""The Sentry release never holds a deploy: requests time out, a failing Sentry only warns.

Run from the project root: python3.15 -m unittest discover deploy/tests
"""
import http.server
import os
import sys
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# scripts.constants reads the environment on import
os.environ.setdefault('PROJECT_NAME', 'demo')
os.environ.setdefault('PROJECT_DOMAIN', 'demo.example.com')

from scripts import http_request, release  # noqa: E402


class Handler(http.server.BaseHTTPRequestHandler):
    delay = 0.0
    status = 201
    seen: list[str] = []

    def do_POST(self):
        self.rfile.read(int(self.headers.get('Content-Length') or 0))
        type(self).seen.append(self.headers.get('Authorization') or '')
        time.sleep(type(self).delay)
        body = b'{"version": "1"}'
        try:
            self.send_response(type(self).status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            pass  # the client gave up

    def log_message(self, *args):
        pass


class SentryReleaseTest(unittest.TestCase):
    def setUp(self):
        Handler.delay, Handler.status, Handler.seen = 0.0, 201, []
        self.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        url = f'http://127.0.0.1:{self.server.server_address[1]}/releases/'
        patch = mock.patch.multiple(release.project_env, sentry_url=url, sentry_release_token='tok', sentry_projects='demo-backend')
        patch.start()
        self.addCleanup(patch.stop)

    def run_release(self) -> list[str]:
        warnings: list[str] = []
        with mock.patch.object(release, 'print_warning', warnings.append), mock.patch.object(release, 'print_status'):
            release.sentry_release('1.2.3')
        return warnings

    def test_created(self):
        self.assertEqual(self.run_release(), [])
        self.assertEqual(Handler.seen, ['Bearer tok'])

    def test_no_answer_times_out_and_warns(self):
        Handler.delay = 5
        with mock.patch.object(release, 'SENTRY_TIMEOUT', 0.5):
            started = time.monotonic()
            warnings = self.run_release()
        self.assertLess(time.monotonic() - started, 3)
        self.assertEqual(len(warnings), 1)
        self.assertIn('not created', warnings[0])
        self.assertNotIn('tok', warnings[0])

    def test_error_status_warns(self):
        Handler.status = 500
        warnings = self.run_release()
        self.assertEqual(len(warnings), 1)
        self.assertIn('HTTP 500', warnings[0])

    def test_unreachable_warns(self):
        with mock.patch.object(release.project_env, 'sentry_url', 'http://127.0.0.1:1/releases/'):
            warnings = self.run_release()
        self.assertEqual(len(warnings), 1)


class RequestTimeoutTest(unittest.TestCase):
    def test_default_timeout_is_passed(self):
        with mock.patch.object(http_request.urllib.request, 'urlopen', side_effect=TimeoutError('timed out')) as urlopen:
            with self.assertRaises(TimeoutError):
                http_request.request('https://example.invalid/')
        self.assertEqual(urlopen.call_args.kwargs['timeout'], http_request.DEFAULT_TIMEOUT)


if __name__ == '__main__':
    unittest.main()
