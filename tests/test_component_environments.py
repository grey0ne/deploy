"""deploy.json "environments" of a component: a component of dev only or of production only (a
rewrite that runs in dev while production keeps the old components).

Run from the project root: python3.15 -m unittest discover deploy/tests
"""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault('PROJECT_NAME', 'demo')
os.environ.setdefault('PROJECT_DOMAIN', 'demo.example.com')

from scripts import deploy_config, env_files  # noqa: E402
from scripts.deploy_config import DeployConfigError  # noqa: E402
from tests.test_go_component import load  # noqa: E402

MIGRATION = {
    'django': {'environments': ['prod']},
    'nextjs': {'environments': ['prod']},
    'go': {'environments': ['dev'], 'migrate_command': 'app migrate'},
}


def in_env(env: str | None):
    values = {'DEPLOY_ENV': env} if env else {}
    return mock.patch.dict(os.environ, values, clear=False)


class ComponentEnvironmentsTest(unittest.TestCase):
    def setUp(self) -> None:
        self._saved = os.environ.pop('DEPLOY_ENV', None)

    def tearDown(self) -> None:
        os.environ.pop('DEPLOY_ENV', None)
        if self._saved is not None:
            os.environ['DEPLOY_ENV'] = self._saved

    def test_dev(self) -> None:
        with in_env('dev'):
            config = load(MIGRATION)
        self.assertEqual(config.components, ('go',))
        self.assertEqual(config.default_backend, 'go')
        self.assertFalse(config.nextjs.enabled)

    def test_prod(self) -> None:
        with in_env('prod'):
            config = load(MIGRATION)
        self.assertEqual(config.components, ('django', 'nextjs'))
        self.assertFalse(config.go.enabled)

    def test_no_environment_is_dev(self) -> None:
        self.assertEqual(load(MIGRATION).components, ('go',))

    def test_both_and_absent(self) -> None:
        with in_env('prod'):
            self.assertEqual(load({'go': {'environments': ['dev', 'prod']}}).components, ('go',))
            self.assertEqual(load({'go': {}}).components, ('go',))

    def test_invalid(self) -> None:
        for value in ([], ['staging'], 'dev', [1]):
            with self.subTest(value=value), self.assertRaises(DeployConfigError):
                load({'go': {'environments': value}})

    def test_cache_follows_the_environment(self) -> None:
        path_data = MIGRATION
        with in_env('dev'):
            self.assertEqual(load(path_data).components, ('go',))
        with in_env('prod'):
            self.assertEqual(load(path_data).components, ('django', 'nextjs'))

    def test_services_follow_their_environments(self) -> None:
        data = {**MIGRATION, 'services': {'celery': {'enabled': True, 'environments': ['prod']}}}
        with in_env('dev'):
            config = load(data)
        self.assertFalse(config.celery_enabled)
        self.assertFalse(config.needs_redis())
        with in_env('prod'):
            config = load(data)
        self.assertTrue(config.celery_enabled)
        self.assertTrue(config.needs_redis())
        for value in ([], ['staging']):
            with self.subTest(value=value), self.assertRaises(DeployConfigError):
                load({'django': {}, 'services': {'celery': {'environments': value}}})

    def test_load_environment_names_it(self) -> None:
        with mock.patch.object(env_files, 'read_environment', return_value={}):
            env_files.load_environment('prod')
        self.assertEqual(os.environ['DEPLOY_ENV'], 'prod')
        self.assertEqual(deploy_config.current_environment(), 'prod')


if __name__ == '__main__':
    unittest.main()
