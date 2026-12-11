"""A missing env.dev is created before dev commands. Run from the project root: python3.15 -m unittest discover deploy/tests"""
import json
import os
import stat
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault('PROJECT_NAME', 'demo')
os.environ.setdefault('PROJECT_DOMAIN', 'demo.example.com')

from scripts import cli, dev_env  # noqa: E402
from scripts.env_files import parse_env_file  # noqa: E402


class DevEnvTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.mkdtemp()
        self.env_dev = os.path.join(self.dir, 'env.dev')
        self.base = os.path.join(self.dir, 'env.base')
        self.deploy = os.path.join(self.dir, 'deploy.json')
        with open(self.base, 'w', encoding='utf-8') as handle:
            handle.write('PROJECT_NAME=shop\nPROJECT_DOMAIN=shop.grey.one\n')

    def deploy_json(self, data: dict) -> None:
        with open(self.deploy, 'w', encoding='utf-8') as handle:
            json.dump(data, handle)

    def ensure(self) -> dict[str, str]:
        self.assertTrue(dev_env.ensure_dev_env_file(self.env_dev, self.base, self.deploy))
        self.assertEqual(stat.S_IMODE(os.stat(self.env_dev).st_mode), 0o600)
        return parse_env_file(self.env_dev)

    def test_example_wins(self) -> None:
        with open(self.env_dev + '.example', 'w', encoding='utf-8') as handle:
            handle.write('PROJECT_DOMAIN=shop.grey.local\nCUSTOM=1\n')
        self.deploy_json({'django': {}})
        self.assertEqual(self.ensure(), {'PROJECT_DOMAIN': 'shop.grey.local', 'CUSTOM': '1'})

    def test_django_defaults(self) -> None:
        self.deploy_json({'django': {}, 'nextjs': {}})
        values = self.ensure()
        self.assertEqual(values['PROJECT_DOMAIN'], 'dev.shop.grey.one')
        self.assertEqual(values['DATABASE_HOST'], 'dev-postgres')
        self.assertEqual((values['DATABASE_USER'], values['DATABASE_PASSWORD'], values['DATABASE_NAME']), ('shop',) * 3)
        self.assertEqual(values['S3_ENDPOINT_URL'], 'http://dev-minio:9000')
        self.assertEqual(values['S3_ACCESS_KEY_ID'], 'shop_minio')
        self.assertEqual(values['S3_MEDIA_BUCKET'], 'shop-media')
        self.assertGreater(len(values['DJANGO_SECRET_KEY']), 40)

    def test_go_without_dev_services(self) -> None:
        self.deploy_json({'go': {}})
        values = self.ensure()
        self.assertEqual(values, {'PROJECT_DOMAIN': 'dev.shop.grey.one'})

    def test_go_with_postgres_only(self) -> None:
        self.deploy_json({'go': {}, 'dev': {'postgres': {'enabled': True}, 'minio': False}})
        values = self.ensure()
        self.assertEqual(values['DATABASE_SSLMODE'], 'disable')
        self.assertNotIn('S3_ENDPOINT_URL', values)
        self.assertNotIn('DJANGO_SECRET_KEY', values)

    def test_disabled_django_section(self) -> None:
        self.deploy_json({'django': {'enabled': False}, 'go': {}})
        self.assertNotIn('DJANGO_SECRET_KEY', self.ensure())

    def test_existing_file_is_kept(self) -> None:
        with open(self.env_dev, 'w', encoding='utf-8') as handle:
            handle.write('MINE=1\n')
        self.assertFalse(dev_env.ensure_dev_env_file(self.env_dev, self.base, self.deploy))
        self.assertEqual(parse_env_file(self.env_dev), {'MINE': '1'})

    def test_dev_commands_create_it_prod_commands_do_not(self) -> None:
        with mock.patch.object(cli, 'ensure_dev_env_file') as ensure, \
                mock.patch.object(cli, 'load_environment'), \
                mock.patch('scripts.deploy_config.get_deploy_config'), \
                mock.patch.object(cli, '_resolve', return_value=lambda *a: None):
            cli.execute(cli.COMMANDS_BY_NAME['tmux'], [])
            ensure.assert_called_once()
            ensure.reset_mock()
            cli.execute(cli.COMMANDS_BY_NAME['logsprod'], ['go'])
            ensure.assert_not_called()


if __name__ == '__main__':
    unittest.main()
