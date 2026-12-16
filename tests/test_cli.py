"""`dc` command line and env files. Run from the project root: python3.15 -m unittest discover deploy/tests"""
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# scripts.constants reads the environment on import; handlers are resolved in the tests.
os.environ.setdefault('PROJECT_NAME', 'demo')
os.environ.setdefault('PROJECT_DOMAIN', 'demo.example.com')

from scripts import cli, env_files  # noqa: E402
from scripts.env_files import EnvFileError, parse_env_file  # noqa: E402


def write(text: str) -> str:
    handle = tempfile.NamedTemporaryFile('w', suffix='.env', delete=False, encoding='utf-8')
    handle.write(text)
    handle.close()
    return handle.name


class EnvFileTest(unittest.TestCase):
    def test_syntax(self) -> None:
        path = write(
            '# comment\n'
            '\n'
            'PLAIN=value\n'
            'export EXPORTED=1\n'
            "SINGLE='a $PLAIN #b'\n"
            'DOUBLE="x ${PLAIN} \\"q\\""\n'
            'UNQUOTED=$PLAIN/path # trailing comment\n'
            'EMPTY=\n'
            'TILDE=~/certs\n'
            'FROM_SHELL=$HOME_DIR\n'
        )
        values = parse_env_file(path, {'HOME_DIR': '/home/me'})
        self.assertEqual(values['PLAIN'], 'value')
        self.assertEqual(values['EXPORTED'], '1')
        self.assertEqual(values['SINGLE'], 'a $PLAIN #b')
        self.assertEqual(values['DOUBLE'], 'x value "q"')
        self.assertEqual(values['UNQUOTED'], 'value/path')
        self.assertEqual(values['EMPTY'], '')
        self.assertEqual(values['TILDE'], '~/certs')
        self.assertEqual(values['FROM_SHELL'], '/home/me')

    def test_errors(self) -> None:
        with self.assertRaisesRegex(EnvFileError, ':1: expected KEY=value'):
            parse_env_file(write('not a variable\n'))
        with self.assertRaisesRegex(EnvFileError, 'unterminated'):
            parse_env_file(write('A="open\n'))

    def test_layers_and_environments(self) -> None:
        base = write('PROJECT_NAME=demo\nURL=https://$PROJECT_NAME\n')
        dev = write('URL=http://localhost\nDEBUG=1\n')
        prod = write('SECRET=s\n')
        with mock.patch.multiple(env_files, BASE_ENV_FILE=base, DEV_ENV_FILE=dev, PROD_ENV_FILE=prod,
                                 LOCAL_ENV_FILE='/nonexistent/.env', DEPLOY_ENV_FILE='/nonexistent/env.deploy'):
            self.assertEqual(env_files.read_environment('dev', {}), {
                'PROJECT_NAME': 'demo', 'URL': 'http://localhost', 'DEBUG': '1',
            })
            # Production never sees the dev settings.
            self.assertEqual(env_files.read_environment('prod', {}), {
                'PROJECT_NAME': 'demo', 'URL': 'https://demo', 'SECRET': 's',
            })
        with mock.patch.multiple(env_files, BASE_ENV_FILE=base, PROD_ENV_FILE='/nonexistent/env.prod',
                                 LOCAL_ENV_FILE='/nonexistent/.env', DEPLOY_ENV_FILE='/nonexistent/env.deploy'):
            with self.assertRaisesRegex(EnvFileError, 'env.prod is required for prod commands'):
                env_files.read_environment('prod', {})

    def test_remote_environment(self) -> None:
        # pc deployremote: env.base + env.remote, never env.prod nor the deploy credentials
        base = write('PROJECT_NAME=demo\n')
        remote = write('WORKER_TOKEN=t\n')
        with mock.patch.multiple(env_files, BASE_ENV_FILE=base, REMOTE_ENV_FILE=remote, PROD_ENV_FILE=write('SECRET=s\n'),
                                 LOCAL_ENV_FILE='/nonexistent/.env', DEPLOY_ENV_FILE=write('DO_TOKEN=d\n')):
            self.assertEqual(env_files.read_environment('remote', {}), {'PROJECT_NAME': 'demo', 'WORKER_TOKEN': 't'})
        with mock.patch.multiple(env_files, BASE_ENV_FILE=base, REMOTE_ENV_FILE='/nonexistent/env.remote',
                                 LOCAL_ENV_FILE='/nonexistent/.env'):
            with self.assertRaisesRegex(EnvFileError, 'env.remote is required for remote commands'):
                env_files.read_environment('remote', {})

    def test_deploy_credentials(self) -> None:
        deploy = write('REGISTRY_PASSWORD=token\nSENTRY_RELEASE_TOKEN=sentry\n')
        base = write('PROJECT_NAME=demo\n')
        dev = write('DEBUG=1\n')
        prod = write('SECRET=s\nSENTRY_RELEASE_TOKEN=override\n')
        with mock.patch.multiple(env_files, BASE_ENV_FILE=base, DEV_ENV_FILE=dev, PROD_ENV_FILE=prod,
                                 LOCAL_ENV_FILE='/nonexistent/.env', DEPLOY_ENV_FILE=deploy), \
                mock.patch.object(env_files, 'print_warning') as warning:
            # Dev commands never see the deploy credentials.
            self.assertEqual(env_files.read_environment('dev', {}), {'PROJECT_NAME': 'demo', 'DEBUG': '1'})
            warning.assert_not_called()
            # Production: loaded first, the project files override them, leftovers in env.prod are reported.
            self.assertEqual(env_files.read_environment('prod', {}), {
                'REGISTRY_PASSWORD': 'token', 'SENTRY_RELEASE_TOKEN': 'override', 'PROJECT_NAME': 'demo', 'SECRET': 's',
            })
            warning.assert_called_once()
            self.assertIn('SENTRY_RELEASE_TOKEN', warning.call_args.args[0])
            self.assertNotIn('REGISTRY_PASSWORD', warning.call_args.args[0])
        # Optional: production works without it.
        with mock.patch.multiple(env_files, BASE_ENV_FILE=base, PROD_ENV_FILE=write('SECRET=s\n'),
                                 LOCAL_ENV_FILE='/nonexistent/.env', DEPLOY_ENV_FILE='/nonexistent/env.deploy'):
            self.assertEqual(env_files.read_environment('prod', {}), {'PROJECT_NAME': 'demo', 'SECRET': 's'})


class RegistryTest(unittest.TestCase):
    def test_handlers_resolve_and_names_are_unique(self) -> None:
        cli.index_commands(cli.COMMANDS)
        for item in cli.COMMANDS:
            self.assertTrue(callable(cli._resolve(item.handler)), item.handler)

    def test_commands_without_environment_import_without_it(self) -> None:
        deploy_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        env = {key: value for key, value in os.environ.items() if key not in ('PROJECT_NAME', 'PROJECT_DOMAIN')}
        for item in cli.COMMANDS:
            if item.env is None:
                code = f'from scripts import cli; cli._resolve({item.handler!r})'
                result = subprocess.run([sys.executable, '-c', code], cwd=deploy_dir, env=env, capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, f'{item.name}: {result.stderr}')

    def test_production_commands_do_not_touch_dev_settings(self) -> None:
        for item in cli.COMMANDS:
            if item.env == 'prod':
                self.assertFalse(item.compose, item.name)


class ProdEnvFileTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.mkdtemp()
        self.prod = os.path.join(self.dir, 'env.prod')
        patcher = mock.patch.object(env_files, 'PROD_ENV_FILE', self.prod)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_copied_from_example_owner_only(self) -> None:
        with open(self.prod + '.example', 'w', encoding='utf-8') as f:
            f.write('GREYID_CLIENT_ID=demo\nGREYID_CLIENT_SECRET=\n')
        self.assertTrue(env_files.ensure_prod_env_file())
        with open(self.prod, encoding='utf-8') as f:
            self.assertEqual(f.read(), 'GREYID_CLIENT_ID=demo\nGREYID_CLIENT_SECRET=\n')
        self.assertEqual(os.stat(self.prod).st_mode & 0o777, 0o600)

    def test_empty_without_example(self) -> None:
        self.assertTrue(env_files.ensure_prod_env_file())
        self.assertEqual(os.path.getsize(self.prod), 0)

    def test_existing_untouched(self) -> None:
        with open(self.prod, 'w', encoding='utf-8') as f:
            f.write('SECRET=keep\n')
        with open(self.prod + '.example', 'w', encoding='utf-8') as f:
            f.write('SECRET=\n')
        self.assertFalse(env_files.ensure_prod_env_file())
        with open(self.prod, encoding='utf-8') as f:
            self.assertEqual(f.read(), 'SECRET=keep\n')

    def test_commands_that_write_env_prod(self) -> None:
        creating = {item.name for item in cli.COMMANDS if item.creates_prod_env}
        self.assertEqual(creating, {'initinfra', 'dbuser', 'greyidclient'})
        for item in cli.COMMANDS:
            if item.creates_prod_env:
                self.assertEqual(item.env, 'prod', item.name)


class ExecuteTest(unittest.TestCase):
    def run_command(self, name: str, args: list[str]) -> tuple[mock.Mock, mock.Mock, mock.Mock]:
        handler = mock.Mock()
        load = mock.Mock()
        generate = mock.Mock()
        config = mock.Mock()
        with mock.patch.object(cli, 'load_environment', load), \
                mock.patch.object(cli, '_resolve', return_value=handler), \
                mock.patch('scripts.compose.generate.generate_dev_compose_files', generate), \
                mock.patch('scripts.deploy_config.get_deploy_config', return_value=config):
            self.assertEqual(cli.main([name, *args]), 0)
        return load, generate, handler

    def test_initinfra_creates_env_prod_before_loading_it(self) -> None:
        calls = []
        with mock.patch.object(cli, 'ensure_prod_env_file', side_effect=lambda: calls.append('ensure')), \
                mock.patch.object(cli, 'load_environment', side_effect=lambda kind: calls.append(kind)), \
                mock.patch.object(cli, '_resolve', return_value=mock.Mock()), \
                mock.patch('scripts.deploy_config.get_deploy_config', return_value=mock.Mock()):
            self.assertEqual(cli.main(['initinfra']), 0)
        self.assertEqual(calls, ['ensure', 'prod'])
        with mock.patch.object(cli, 'ensure_prod_env_file') as ensure:
            self.run_command('deployprod', [])
        ensure.assert_not_called()

    def test_deployprod_loads_prod_and_does_not_generate_dev_compose(self) -> None:
        load, generate, handler = self.run_command('deployprod', [])
        load.assert_called_once_with('prod')
        generate.assert_not_called()
        handler.assert_called_once_with([])

    def test_dev_command_generates_compose_and_gets_args(self) -> None:
        load, generate, handler = self.run_command('migrate', ['--fake'])
        load.assert_called_once_with('dev')
        generate.assert_called_once_with()
        handler.assert_called_once_with(['--fake'])

    def test_compose_subcommands_get_their_name(self) -> None:
        _load, generate, handler = self.run_command('logs', ['-f', 'fastapi'])
        generate.assert_called_once_with()
        handler.assert_called_once_with(['logs', '-f', 'fastapi'])

    def test_unknown_command_is_refused(self) -> None:
        handler = mock.Mock()
        with mock.patch.object(cli, '_resolve', return_value=handler), \
                mock.patch.object(cli, 'custom_command', return_value=None), \
                mock.patch.object(cli, 'print_error') as error:
            self.assertEqual(cli.main(['config', '--services']), 1)
        handler.assert_not_called()
        self.assertIn('Unknown command: config', error.call_args.args[0])


if __name__ == '__main__':
    unittest.main()
