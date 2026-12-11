"""`dc load_fixtures`: which backends load, and the message when none implements it.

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

from scripts import dev_commands  # noqa: E402
from scripts.deploy_config import DeployConfig, DjangoConfig, GoConfig  # noqa: E402
from scripts.errors import UsageError  # noqa: E402

GO = DeployConfig(go=GoConfig(enabled=True), default_backend='go')
BOTH = DeployConfig(go=GoConfig(enabled=True), django=DjangoConfig(enabled=True), default_backend='go')


class LoadFixturesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__('shutil').rmtree(self.dir))
        for patcher in (mock.patch.object(dev_commands, 'FIXTURES_DIR', self.dir),
                        mock.patch.object(dev_commands, 'print_status'),
                        mock.patch.object(dev_commands, 'print_warning')):
            patcher.start()
            self.addCleanup(patcher.stop)

    def fixture(self, name: str) -> None:
        with open(os.path.join(self.dir, name), 'w') as f:
            f.write('{"tables": []}')

    def load(self, config: DeployConfig, go: tuple[int, str] = (0, ''), django_probe: int = 0,
             args: list[str] | None = None) -> list[list[str]]:
        """Run `dc load_fixtures` with docker faked: the go loader answers `go`, Django's probe
        (`manage.py help load_fixtures`) exits with `django_probe`."""
        calls: list[list[str]] = []

        def fake_run(cmd, **_kw):
            calls.append(cmd)
            if 'help' in cmd:
                return subprocess.CompletedProcess(cmd, django_probe, stdout='')
            if 'go' in cmd:
                return subprocess.CompletedProcess(cmd, go[0], stdout=go[1])
            return subprocess.CompletedProcess(cmd, 0, stdout='')
        with mock.patch.object(dev_commands, 'get_deploy_config', return_value=config), \
                mock.patch.object(dev_commands.subprocess, 'run', side_effect=fake_run), \
                mock.patch('builtins.print'):
            dev_commands.load_fixtures(args or [])
        return calls

    def test_needs_the_directory_and_files(self) -> None:
        os.rmdir(self.dir)
        with self.assertRaisesRegex(UsageError, 'No fixtures directory'):
            dev_commands.fixture_paths([])
        os.mkdir(self.dir)
        with self.assertRaisesRegex(UsageError, r'No fixture files'):
            dev_commands.fixture_paths([])
        self.fixture('a.json')
        self.assertEqual(dev_commands.fixture_paths([]), ['/fixtures'])
        self.assertEqual(dev_commands.fixture_paths(['a.json']), ['/fixtures/a.json'])
        with self.assertRaisesRegex(UsageError, 'not a file'):
            dev_commands.fixture_paths(['../env.json'])

    def test_go_loads_with_the_dev_flag_and_the_mount(self) -> None:
        self.fixture('a.json')
        calls = self.load(GO)
        command = ' '.join(calls[0])
        self.assertIn('-e FIXTURES_DEV=1', command)
        self.assertIn(f'-v {self.dir}:/fixtures:ro go', command)
        self.assertIn('/tmp/app load_fixtures /fixtures', command)

    def test_not_implemented_is_reported(self) -> None:
        self.fixture('a.json')
        for result in ((2, ''), (1, '{"msg":"fatal","err":"unknown command \\"load_fixtures\\" (migrate, serve)"}')):
            with self.assertRaisesRegex(UsageError, 'not implemented in this project.*fixtures.Command'):
                self.load(GO, go=result)

    def test_a_failure_is_not_hidden(self) -> None:
        self.fixture('a.json')
        with self.assertRaises(subprocess.CalledProcessError):
            self.load(GO, go=(1, 'no column "nmae"'))

    def test_one_backend_without_it_is_a_warning(self) -> None:
        self.fixture('a.json')
        calls = self.load(BOTH, django_probe=1)
        self.assertEqual(len(calls), 2)  # the go loader and the django probe
        dev_commands.print_warning.assert_called_once()  # type: ignore[attr-defined]
        self.assertIn('INSTALLED_APPS', dev_commands.print_warning.call_args.args[0])


if __name__ == '__main__':
    unittest.main()
