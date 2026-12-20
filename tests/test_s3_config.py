"""deploy.json s3: the project's buckets, handed to the backends (dev: with the shared MinIO).

Run from the project root: python3.15 -m unittest discover deploy/tests
"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault('PROJECT_NAME', 'demo')
os.environ.setdefault('PROJECT_DOMAIN', 'demo.example.com')

from scripts import dev_env, dev_shared  # noqa: E402
from scripts.compose import services  # noqa: E402
from scripts.constants import project_env  # noqa: E402
from scripts.deploy_config import DeployConfig, DeployConfigError, GoConfig, S3Bucket, _parse_s3  # noqa: E402


def go_s3(*buckets: S3Bucket, minio: bool = True) -> DeployConfig:
    return DeployConfig(go=GoConfig(enabled=True), default_backend='go', s3_buckets=buckets, minio_enabled=minio)


MEDIA = S3Bucket(name='media', env='S3_MEDIA_BUCKET', dev_bucket='demo-media', prod_bucket='demo-media')
OLD = S3Bucket(name='user-files', env='S3_USER_FILES_BUCKET', dev_bucket='demo-user-files', prod_bucket='demo-files')


class ParseTest(unittest.TestCase):
    def test_parse(self) -> None:
        self.assertEqual(_parse_s3({}, 'demo'), ())
        self.assertEqual(_parse_s3({'s3': {'buckets': ['media', {'name': 'user-files', 'prod_bucket': 'demo-files'}]}}, 'demo'),
                         (MEDIA, OLD))
        for data in (
            {'s3': True}, {'s3': {}}, {'s3': {'buckets': []}}, {'s3': {'buckets': ['Media']}},
            {'s3': {'buckets': ['media', 'media']}}, {'s3': {'buckets': [{'name': 'media', 'acl': 'public-read'}]}},
            {'s3': {'buckets': [{'name': 'media', 'prod_bucket': 'Bad_Name'}]}}, {'s3': {'buckets': ['a--b']}},
            {'s3': {'buckets': ['media'], 'endpoint': 'https://x'}},
        ):
            with self.subTest(data=data), self.assertRaises(DeployConfigError):
                _parse_s3(data, 'demo')


class EnvironmentTest(unittest.TestCase):
    def test_backends_get_the_buckets(self) -> None:
        config = go_s3(MEDIA, OLD)
        dev = services.build_dev_compose(config)['services']['go']['environment']
        self.assertEqual(dev['S3_MEDIA_BUCKET'], 'demo-media')
        self.assertEqual(dev['S3_USER_FILES_BUCKET'], 'demo-user-files')
        self.assertEqual((dev['S3_ENDPOINT_URL'], dev['S3_ACCESS_KEY_ID'], dev['S3_SECRET_KEY']),
                         ('http://dev-minio:9000', 'demo_minio', 'demo_minio'))
        name = project_env.project_name
        prod = services.build_prod_compose(config, go_image='img')['services'][f'{name}-go']['environment']
        self.assertEqual((prod['S3_MEDIA_BUCKET'], prod['S3_USER_FILES_BUCKET']), ('demo-media', 'demo-files'))
        # production: the endpoint is the backends' default, the keys env.prod's
        for key in ('S3_ENDPOINT_URL', 'S3_ACCESS_KEY_ID', 'S3_SECRET_KEY'):
            self.assertNotIn(key, prod)
        self.assertEqual(services.s3_environment(go_s3(), dev=True), {})
        self.assertEqual(services.s3_environment(go_s3(MEDIA, minio=False), dev=True), {'S3_MEDIA_BUCKET': 'demo-media'})

    def test_dev_buckets_and_env_dev(self) -> None:
        with tempfile.NamedTemporaryFile('w', suffix='.env', delete=False) as f:
            f.write('S3_MEDIA_BUCKET=demo-media\nS3_BACKUP_BUCKET=demo-backups\n')
        self.addCleanup(os.unlink, f.name)
        self.assertEqual(dev_shared.dev_buckets('demo', f.name, go_s3(MEDIA, OLD)), ['demo-media', 'demo-user-files', 'demo-backups'])
        base = {'PROJECT_NAME': 'demo', 'PROJECT_DOMAIN': 'demo.example.com'}
        legacy = dev_env.default_env_dev(base, {'go': {}, 'dev': {'minio': {'enabled': True}}})
        self.assertIn('S3_MEDIA_BUCKET=demo-media', legacy)
        configured = dev_env.default_env_dev(base, {'go': {}, 'dev': {'minio': {'enabled': True}}, 's3': {'buckets': ['media']}})
        self.assertNotIn('S3_', configured)


if __name__ == '__main__':
    unittest.main()
