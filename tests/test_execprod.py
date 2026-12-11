"""`dc execprod` (the backend's production image) and `dc listprodcommands`.

Run from the project root: python3.15 -m unittest discover deploy/tests
"""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# scripts.constants reads the environment on import
os.environ.setdefault('PROJECT_NAME', 'demo')
os.environ.setdefault('PROJECT_DOMAIN', 'demo.example.com')

from scripts import prod_tools  # noqa: E402
from scripts.compose.go_image import GO_BINARY  # noqa: E402
from scripts.deploy_config import DeployConfig, DjangoConfig, FastapiConfig, GoConfig  # noqa: E402
from scripts.errors import UsageError  # noqa: E402

GO = DeployConfig(go=GoConfig(enabled=True), default_backend='go')
DJANGO = DeployConfig(django=DjangoConfig(enabled=True), default_backend='django')
BOTH = DeployConfig(go=GoConfig(enabled=True), django=DjangoConfig(enabled=True), default_backend='go')


def with_config(config: DeployConfig):
    return mock.patch('scripts.deploy_config.get_deploy_config', return_value=config)


class ExecprodTest(unittest.TestCase):
    def run_exec(self, config: DeployConfig, args: list[str]) -> mock.Mock:
        with with_config(config), mock.patch.object(prod_tools, '_run_in_image') as run:
            prod_tools.execprod(args)
        return run

    def test_the_only_backend_is_chosen(self) -> None:
        self.run_exec(GO, ['migrate']).assert_called_once_with('go', [GO_BINARY, 'migrate'])
        self.run_exec(DJANGO, ['showmigrations']).assert_called_once_with('django', ['python', 'manage.py', 'showmigrations'])
        self.assertEqual(prod_tools.backend_command('fastapi', ['alembic', 'upgrade', 'head']), ['alembic', 'upgrade', 'head'])

    def test_several_backends_need_a_name(self) -> None:
        self.run_exec(BOTH, ['django', 'migrate']).assert_called_once_with('django', ['python', 'manage.py', 'migrate'])
        with self.assertRaisesRegex(UsageError, 'Several backends'):
            self.run_exec(BOTH, ['migrate'])
        with self.assertRaisesRegex(UsageError, 'usage'):
            self.run_exec(GO, [])


class ListTest(unittest.TestCase):
    def test_go_lists_with_help_or_from_the_old_error(self) -> None:
        self.assertEqual(prod_tools.parse_go_commands(0, 'admin\nmigrate\nserve\n'), ['admin', 'migrate', 'serve'])
        old = '{"time":"…","level":"ERROR","msg":"fatal","err":"unknown command \\"help\\" (admin, migrate, serve)"}\n'
        self.assertEqual(prod_tools.parse_go_commands(2, old), ['admin', 'migrate', 'serve'])
        self.assertIsNone(prod_tools.parse_go_commands(1, 'no such image'))

    def test_django_lists_names_only(self) -> None:
        self.assertEqual(prod_tools.parse_django_commands(0, 'check\nload_fixtures\nmigrate\n'), ['check', 'load_fixtures', 'migrate'])
        self.assertIsNone(prod_tools.parse_django_commands(1, 'error'))

    def test_every_backend_is_listed(self) -> None:
        config = DeployConfig(go=GoConfig(enabled=True), django=DjangoConfig(enabled=True),
                              fastapi=FastapiConfig(enabled=True), default_backend='go')
        outputs = {'go': (0, 'migrate\nserve\n'), 'django': (0, 'migrate\n')}
        printed: list[str] = []
        with with_config(config), \
                mock.patch.object(prod_tools, '_image_output', side_effect=lambda c, _cmd: outputs[c]) as image, \
                mock.patch.object(prod_tools, 'print_status', side_effect=printed.append), \
                mock.patch('builtins.print', side_effect=lambda s: printed.append(s)):
            prod_tools.listprodcommands()
        self.assertIn(mock.call('go', [GO_BINARY, 'help']), image.call_args_list)
        self.assertIn(mock.call('django', ['python', 'manage.py', 'help', '--commands']), image.call_args_list)
        self.assertIn('go (dc execprod go <command>):', printed)
        self.assertIn('  serve', printed)
        self.assertTrue(any(line.startswith('fastapi: any command') for line in printed))


if __name__ == '__main__':
    unittest.main()
