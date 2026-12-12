"""gofmt of the Go sources before deployprod builds the Go image.

Run from the project root: python3.15 -m unittest discover deploy/tests
"""
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault('PROJECT_NAME', 'demo')
os.environ.setdefault('PROJECT_DOMAIN', 'demo.example.com')

from scripts import go_format  # noqa: E402
from scripts.compose.go_image import GO_IMAGE  # noqa: E402
from scripts.deploy_config import DeployConfigError  # noqa: E402


class GoFormatTest(unittest.TestCase):
    def test_sources(self) -> None:
        self.assertEqual(go_format.go_sources([
            'go.mod', 'cmd/server/main.go', 'internal/web/web_test.go', 'vendor/x/y.go',
            'internal/x/testdata/bad.go', 'internal/web/templates/a.html', 'testdata.go',
        ]), ['cmd/server/main.go', 'internal/web/web_test.go', 'testdata.go'])

    def test_command_uses_the_build_image(self) -> None:
        self.assertEqual(go_format.gofmt_command('/p/go_backend', ['a.go', '-b.go']), [
            'docker', 'run', '--rm', '-v', '/p/go_backend:/src:ro', '-w', '/src', GO_IMAGE, 'gofmt', '-l', '--', 'a.go', '-b.go',
        ])

    def run_check(self, gofmt: subprocess.CompletedProcess) -> list[list[str]]:
        calls: list[list[str]] = []

        def fake_run(cmd: list[str], **_kwargs) -> subprocess.CompletedProcess:
            calls.append(cmd)
            if cmd[0] == 'git':
                return subprocess.CompletedProcess(cmd, 0, 'main.go\0vendor/v.go\0README.md\0', '')
            return gofmt

        with mock.patch.object(go_format.subprocess, 'run', fake_run):
            go_format.check_go_format('/p/go_backend')
        return calls

    def test_formatted(self) -> None:
        calls = self.run_check(subprocess.CompletedProcess([], 0, '', ''))
        self.assertEqual(calls[1][-3:], ['-l', '--', 'main.go'])

    def test_unformatted_refused(self) -> None:
        with self.assertRaises(DeployConfigError) as e:
            self.run_check(subprocess.CompletedProcess([], 0, 'main.go\n', ''))
        self.assertIn('main.go', str(e.exception))
        self.assertIn('gofmt -w', str(e.exception))

    def test_syntax_error_refused(self) -> None:
        with self.assertRaises(DeployConfigError) as e:
            self.run_check(subprocess.CompletedProcess([], 2, '', 'main.go:3:1: expected declaration'))
        self.assertIn('expected declaration', str(e.exception))

    def test_no_go_files(self) -> None:
        def fake_run(cmd: list[str], **_kwargs) -> subprocess.CompletedProcess:
            self.assertEqual(cmd[0], 'git')
            return subprocess.CompletedProcess(cmd, 0, '', '')

        with mock.patch.object(go_format.subprocess, 'run', fake_run):
            go_format.check_go_format('/p/go_backend')


if __name__ == '__main__':
    unittest.main()
