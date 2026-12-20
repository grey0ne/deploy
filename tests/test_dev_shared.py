"""Shared dev Postgres/MinIO: compose, provisioning SQL and policy, env.dev rewrite.

Run from the project root: python3.15 -m unittest discover deploy/tests
"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# scripts.constants reads the environment on import
os.environ.setdefault('PROJECT_NAME', 'demo')
os.environ.setdefault('PROJECT_DOMAIN', 'demo.example.com')

from scripts import dev_shared  # noqa: E402
from scripts.compose import services  # noqa: E402


class SharedComposeTest(unittest.TestCase):
    def test_one_container_each_on_devnet(self) -> None:
        compose = services.build_dev_shared_compose()
        self.assertEqual(compose['name'], 'devshared')
        self.assertEqual(compose['services']['postgres']['container_name'], 'dev-postgres')
        self.assertEqual(compose['services']['minio']['container_name'], 'dev-minio')
        self.assertEqual(compose['volumes']['postgres-data']['name'], 'dev-postgres-data')
        # Reachable from the host for tests, on the loopback only
        self.assertEqual(compose['services']['postgres']['ports'], ['127.0.0.1:55432:5432'])
        self.assertNotIn('ports', compose['services']['minio'])
        # Only the superusers: the projects' accounts are provisioned by `pc up`.
        self.assertNotIn('POSTGRES_DB', compose['services']['postgres']['environment'])


class ProvisionTest(unittest.TestCase):
    def test_postgres_sql_quotes_and_is_idempotent(self) -> None:
        sql = dev_shared.postgres_provision_sql('my"app')
        self.assertIn('CREATE ROLE "my""app" LOGIN PASSWORD', sql)
        self.assertIn("WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'my\"app')", sql)
        self.assertIn('CREATE DATABASE "my""app" OWNER "my""app"', sql)
        # The tests' database, owned by the same role
        self.assertIn('CREATE DATABASE "my""app_test" OWNER "my""app"', sql)
        self.assertIn("WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = 'my\"app_test')", sql)
        self.assertEqual(sql.count('\\gexec'), 3)

    def test_test_database_url(self) -> None:
        self.assertEqual(dev_shared.test_database_url('demo'),
                         'postgres://demo:demo@dev-postgres:5432/demo_test?sslmode=disable')
        self.assertEqual(dev_shared.test_database_url('demo', host=True),
                         'postgres://demo:demo@localhost:55432/demo_test?sslmode=disable')

    def test_minio_policy_covers_only_own_buckets(self) -> None:
        policy = dev_shared.minio_policy('demo')
        self.assertEqual(policy['Statement'][0]['Resource'], ['arn:aws:s3:::demo-*', 'arn:aws:s3:::demo-*/*'])


class EnvDevTest(unittest.TestCase):
    def test_rewrites_only_the_former_per_project_hosts(self) -> None:
        with tempfile.NamedTemporaryFile('w', suffix='.env', delete=False) as f:
            f.write('DATABASE_HOST=demo-postgres\nS3_ENDPOINT_URL=http://demo-minio:9000\n')
        self.addCleanup(os.unlink, f.name)
        self.assertEqual(dev_shared.env_dev_updates('demo', f.name), {
            'DATABASE_HOST': 'dev-postgres', 'S3_ENDPOINT_URL': 'http://dev-minio:9000',
        })
        with open(f.name, 'w') as g:
            g.write('DATABASE_HOST=db.example.com\n')
        self.assertEqual(dev_shared.env_dev_updates('demo', f.name), {})

    def test_buckets_of_the_project(self) -> None:
        with tempfile.NamedTemporaryFile('w', suffix='.env', delete=False) as f:
            f.write('S3_MEDIA_BUCKET=demo-media\nexport S3_BACKUP_BUCKET="demo-backups"\n'
                    'S3_OTHER_BUCKET=other-files\nS3_ACCESS_KEY_ID=demo-key\nS3_DUP_BUCKET=demo-media\n')
        self.addCleanup(os.unlink, f.name)
        self.assertEqual(dev_shared.dev_buckets('demo', f.name), ['demo-media', 'demo-backups'])
        self.assertEqual(dev_shared.dev_buckets('demo', f.name + '.missing'), [])


class TestCommandTest(unittest.TestCase):
    def test_arguments_replace_the_go_default(self) -> None:
        from scripts import dev_commands
        self.assertEqual(dev_commands.test_command('go', []), ('go', 'test', './...'))
        self.assertEqual(dev_commands.test_command('go', ['./internal/web', '-run', 'TestX']),
                         ('go', 'test', './internal/web', '-run', 'TestX'))
        self.assertEqual(dev_commands.test_command('fastapi', ['-k', 'auth']), ('pytest', '-k', 'auth'))


if __name__ == '__main__':
    unittest.main()
