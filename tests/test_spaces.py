"""pc spaces: the project's Spaces buckets and access key. Run from the project root:
python3.15 -m unittest deploy.tests.test_spaces
"""
import json
import os
import re
import sys
import threading
import unittest
import urllib.parse
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from scripts.spaces import (  # noqa: E402
    EMPTY_SHA256, SpacesError, ensure_spaces, project_buckets, sign_v4, spaces_region,
)

TOKEN = 'do-token'
AWS_ACCESS = 'AKIAIOSFODNN7EXAMPLE'
AWS_SECRET = 'wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY'
AUTH = re.compile(r'^AWS4-HMAC-SHA256 Credential=([^/]+)/(\d{8})/([^/]+)/s3/aws4_request, SignedHeaders=([^,]+), Signature=[0-9a-f]{64}$')


class FakeDO(BaseHTTPRequestHandler):
    """The DigitalOcean API (/v2/spaces/keys) and the Spaces S3 API (path-style buckets)."""
    keys: dict[str, dict] = {}         # access key → {name, secret_key, grants}
    buckets: dict[str, str] = {}       # bucket → owner ('us' or 'other')
    inactive_requests = 0              # S3 requests answered InvalidAccessKeyId after a key is created
    log: list[str] = []
    counter = 0

    def log_message(self, *args) -> None:
        pass

    def reply(self, status: int, body: bytes = b'', content_type: str = 'application/json') -> None:
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def api(self, method: str) -> None:
        if self.headers.get('Authorization') != f'Bearer {TOKEN}':
            return self.reply(401, b'{"id":"unauthorized","message":"Unable to authenticate you"}')
        u = urllib.parse.urlsplit(self.path)
        if method == 'POST' and u.path == '/v2/spaces/keys':
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            FakeDO.counter += 1
            access = f'DOKEY{FakeDO.counter}'
            FakeDO.keys[access] = {'name': body['name'], 'secret_key': f'secret{FakeDO.counter}', 'grants': body['grants']}
            FakeDO.inactive_requests = 1
            FakeDO.log.append(f'create key {body["name"]} {json.dumps(body["grants"])}')
            key = {'access_key': access, 'name': body['name'], 'grants': body['grants'],
                   'secret_key': f'secret{FakeDO.counter}', 'created_at': '2026-12-12T00:00:00Z'}
            return self.reply(201, json.dumps({'key': key}).encode())
        if method == 'GET' and u.path == '/v2/spaces/keys':
            name = urllib.parse.parse_qs(u.query).get('name', [''])[0]
            keys = [{'access_key': a, 'name': k['name'], 'grants': k['grants']}
                    for a, k in FakeDO.keys.items() if not name or k['name'] == name]
            return self.reply(200, json.dumps({'keys': keys, 'links': {}, 'meta': {'total': len(keys)}}).encode())
        m = re.match(r'^/v2/spaces/keys/([^/]+)$', u.path)
        if m and m.group(1) in FakeDO.keys:
            if method == 'DELETE':
                FakeDO.log.append(f'delete key {FakeDO.keys[m.group(1)]["name"]}')
                del FakeDO.keys[m.group(1)]
                return self.reply(204)
            k = FakeDO.keys[m.group(1)]
            return self.reply(200, json.dumps({'key': {'access_key': m.group(1), 'name': k['name'], 'grants': k['grants']}}).encode())
        return self.reply(404, b'{"id":"not_found","message":"not found"}')

    def s3_error(self, status: int, code: str) -> None:
        self.reply(status, f'<?xml version="1.0"?><Error><Code>{code}</Code></Error>'.encode(), 'application/xml')

    def s3(self, method: str) -> None:
        auth = self.headers.get('Authorization', '')
        m = AUTH.match(auth)
        if not m or m.group(1) not in FakeDO.keys:
            return self.s3_error(403, 'InvalidAccessKeyId')
        if FakeDO.inactive_requests > 0:
            FakeDO.inactive_requests -= 1
            return self.s3_error(403, 'InvalidAccessKeyId')
        access, region, signed = m.group(1), m.group(3), m.group(4).split(';')
        headers = {h: self.headers[h] for h in signed}
        now = datetime.strptime(self.headers['x-amz-date'], '%Y%m%dT%H%M%SZ').replace(tzinfo=timezone.utc)
        url = f'http://{self.headers["host"]}{self.path}'
        expected = sign_v4(method, url, headers, self.headers['x-amz-content-sha256'], access,
                           FakeDO.keys[access]['secret_key'], region, now)
        if expected != auth or region != 'ams3':
            return self.s3_error(403, 'SignatureDoesNotMatch')
        if FakeDO.keys[access]['grants'] != [{'bucket': '', 'permission': 'fullaccess'}]:
            return self.s3_error(403, 'AccessDenied')
        bucket = urllib.parse.urlsplit(self.path).path.strip('/')
        owner = FakeDO.buckets.get(bucket)
        if method == 'GET':
            if owner is None:
                return self.s3_error(404, 'NoSuchBucket')
            if owner == 'other':
                return self.s3_error(403, 'AccessDenied')
            return self.reply(200, b'<LocationConstraint>ams3</LocationConstraint>', 'application/xml')
        if method == 'PUT':
            if owner == 'other':
                return self.s3_error(409, 'BucketAlreadyExists')
            FakeDO.buckets[bucket] = 'us'
            FakeDO.log.append(f'create bucket {bucket}')
            return self.reply(200)
        return self.s3_error(405, 'MethodNotAllowed')

    def handle_any(self, method: str) -> None:
        if self.path.startswith('/v2/'):
            self.api(method)
        else:
            self.s3(method)

    def do_GET(self) -> None:
        self.handle_any('GET')

    def do_POST(self) -> None:
        self.handle_any('POST')

    def do_PUT(self) -> None:
        self.handle_any('PUT')

    def do_DELETE(self) -> None:
        self.handle_any('DELETE')


class SignatureTest(unittest.TestCase):
    """The examples of the AWS Signature Version 4 documentation for S3."""

    def test_get_object(self) -> None:
        now = datetime(2013, 5, 24, tzinfo=timezone.utc)
        headers = {'host': 'examplebucket.s3.amazonaws.com', 'range': 'bytes=0-9',
                   'x-amz-content-sha256': EMPTY_SHA256, 'x-amz-date': '20130524T000000Z'}
        auth = sign_v4('GET', 'https://examplebucket.s3.amazonaws.com/test.txt', headers, EMPTY_SHA256,
                       AWS_ACCESS, AWS_SECRET, 'us-east-1', now)
        self.assertEqual(auth, 'AWS4-HMAC-SHA256 Credential=AKIAIOSFODNN7EXAMPLE/20130524/us-east-1/s3/aws4_request, '
                               'SignedHeaders=host;range;x-amz-content-sha256;x-amz-date, '
                               'Signature=f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41')

    def test_subresource_query(self) -> None:
        now = datetime(2013, 5, 24, tzinfo=timezone.utc)
        headers = {'host': 'examplebucket.s3.amazonaws.com', 'x-amz-content-sha256': EMPTY_SHA256,
                   'x-amz-date': '20130524T000000Z'}
        auth = sign_v4('GET', 'https://examplebucket.s3.amazonaws.com/?lifecycle', headers, EMPTY_SHA256,
                       AWS_ACCESS, AWS_SECRET, 'us-east-1', now)
        self.assertTrue(auth.endswith('Signature=fea454ca298b7da1c68078a5d1bdbfbbe0d65c699e0f91ac7a200a0136783543'), auth)


class ConfigTest(unittest.TestCase):
    def test_buckets(self) -> None:
        env = {'S3_MEDIA_BUCKET': 'money-media', 'S3_STATIC_BUCKET': 'money-static', 'S3_BACKUP_BUCKET': 'money-media',
               'S3_ACL': 'public-read', 'S3_PRIVATE_BUCKET': ''}
        self.assertEqual(project_buckets('money', env), ['money-media', 'money-static'])
        self.assertEqual(project_buckets('money', {}), [])
        with self.assertRaisesRegex(SpacesError, 'does not start with money-'):
            project_buckets('money', {'S3_MEDIA_BUCKET': 'odaq-media'})
        with self.assertRaisesRegex(SpacesError, 'Invalid bucket name'):
            project_buckets('money', {'S3_MEDIA_BUCKET': 'money_Media'})

    def test_region(self) -> None:
        self.assertEqual(spaces_region('https://ams3.digitaloceanspaces.com'), 'ams3')
        with self.assertRaisesRegex(SpacesError, 'Spaces endpoint'):
            spaces_region('http://dev-minio:9000')


class EnsureSpacesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.server = HTTPServer(('127.0.0.1', 0), FakeDO)
        cls.url = f'http://127.0.0.1:{cls.server.server_port}'
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self) -> None:
        FakeDO.keys, FakeDO.buckets, FakeDO.log, FakeDO.inactive_requests, FakeDO.counter = {}, {}, [], 0, 0
        self.saved: dict[str, str] = {}
        self.slept = 0.0
        self.reported: list[str] = []

    def ensure(self, prod_env: dict[str, str], token: str = TOKEN, endpoint: bool = True, **kwargs):
        def save(key: str, value: str, create: bool = False) -> None:
            self.assertTrue(create)
            self.saved[key] = value

        def sleep(seconds: float) -> None:
            self.slept += seconds
        env = {'S3_ENDPOINT_URL': 'https://ams3.digitaloceanspaces.com', **prod_env} if endpoint else prod_env
        return ensure_spaces(project_name='money', prod_env=env, token=token, api_url=self.url,
                             s3_endpoint=self.url, save=save, sleep=sleep, report=self.reported.append, **kwargs)

    def test_buckets_of_deploy_json(self) -> None:
        # deploy.json s3 names the buckets, env.prod only the secrets; the endpoint is the default
        result = self.ensure({}, endpoint=False, configured=('money-media',), foreign=('mony-media',))
        self.assertEqual(result.created_buckets, ['money-media'])
        self.assertIn('mony-media (deploy.json prod_bucket) is not named after money: used as it is, never managed here',
                      self.reported)
        self.assertIn('Spaces of money: buckets money-media in ams3 (deploy.json s3)', self.reported)
        self.assertNotIn('mony-media', FakeDO.buckets)
        self.assertEqual(project_buckets('money', {'S3_MEDIA_BUCKET': 'money-media'}, ('money-media', 'money-files')),
                         ['money-files', 'money-media'])

    def test_creates_buckets_and_key(self) -> None:
        FakeDO.buckets['money-static'] = 'us'
        result = self.ensure({'S3_MEDIA_BUCKET': 'money-media', 'S3_STATIC_BUCKET': 'money-static'})
        self.assertEqual(result.created_buckets, ['money-media'])
        self.assertTrue(result.key_created)
        self.assertGreater(self.slept, 0)  # waited for the new key
        self.assertEqual(FakeDO.log, [
            'create key deploy-tmp-money [{"bucket": "", "permission": "fullaccess"}]',
            'create bucket money-media',
            'delete key deploy-tmp-money',
            'create key money [{"bucket": "money-media", "permission": "readwrite"}, '
            '{"bucket": "money-static", "permission": "readwrite"}]',
        ])
        access = self.saved['S3_ACCESS_KEY_ID']
        self.assertEqual(FakeDO.keys[access]['name'], 'money')
        self.assertEqual(self.saved['S3_SECRET_KEY'], FakeDO.keys[access]['secret_key'])
        self.assertEqual([k['name'] for k in FakeDO.keys.values()], ['money'])  # no temporary key left
        # Every step is shown, in order; the secrets never.
        steps = [line for line in self.reported if not line.startswith('  ')]
        self.assertEqual(steps, [
            'Spaces of money: buckets money-media, money-static in ams3 (deploy.json s3)',
            '1. Temporary full-access key deploy-tmp-money (buckets are created through the S3 API)',
            '2. Buckets', '3. Deleting the temporary key DOKEY1…', "4. The project's key",
        ])
        output = '\n'.join(self.reported)
        for expected in ('waiting', 'money-media: missing, creating (private)…', 'money-media: created',
                         'money-static: exists, kept as is', f'created: {access}'):
            self.assertIn(expected, output)
        for secret in ('secret1', 'secret2'):  # the temporary key's and the project key's
            self.assertNotIn(secret, output)

        # Run again with the key in env.prod: nothing created, the key checked.
        FakeDO.log = []
        self.saved = {}
        self.reported = []
        again = self.ensure({'S3_MEDIA_BUCKET': 'money-media', 'S3_STATIC_BUCKET': 'money-static',
                             'S3_ACCESS_KEY_ID': access, 'S3_SECRET_KEY': FakeDO.keys[access]['secret_key']})
        self.assertEqual(again.created_buckets, [])
        self.assertFalse(again.key_created)
        self.assertIn('it can write to every bucket: kept', self.reported[-1])
        self.assertEqual(self.saved, {})

        # A new bucket the existing key cannot reach: created, and the run says what to do.
        later = self.ensure({'S3_MEDIA_BUCKET': 'money-media', 'S3_PRIVATE_BUCKET': 'money-private',
                             'S3_ACCESS_KEY_ID': access, 'S3_SECRET_KEY': 'x'})
        self.assertEqual(later.created_buckets, ['money-private'])
        self.assertIn('no write access to money-private', self.reported[-1])

    def test_leftover_temporary_key_is_deleted(self) -> None:
        FakeDO.keys['OLD'] = {'name': 'deploy-tmp-money', 'secret_key': 's', 'grants': []}
        FakeDO.keys['OTHER'] = {'name': 'deploy-tmp-odaq', 'secret_key': 's', 'grants': []}
        self.ensure({'S3_MEDIA_BUCKET': 'money-media', 'S3_ACCESS_KEY_ID': 'unknown', 'S3_SECRET_KEY': 'x'})
        self.assertNotIn('OLD', FakeDO.keys)
        self.assertIn('  deleting the leftover of an interrupted run (OLD)…', self.reported)
        self.assertIn('is not a Spaces key of this DigitalOcean account', self.reported[-1])
        self.assertIn('OTHER', FakeDO.keys)  # another project's run

    def test_foreign_bucket(self) -> None:
        FakeDO.buckets['money-media'] = 'other'
        with self.assertRaisesRegex(SpacesError, 'taken by another account'):
            self.ensure({'S3_MEDIA_BUCKET': 'money-media'})
        self.assertEqual(FakeDO.keys, {})  # the temporary key is deleted after a failure too
        self.assertIn('  deleted', self.reported)
        self.assertEqual(self.saved, {})

    def test_skips_and_errors(self) -> None:
        self.ensure({})
        self.assertIn('No buckets in deploy.json s3', self.reported[0])
        with self.assertRaisesRegex(SpacesError, 'DO_TOKEN is not set'):
            self.ensure({'S3_MEDIA_BUCKET': 'money-media'}, token='')
        with self.assertRaisesRegex(SpacesError, 'spaces_key scopes'):
            self.ensure({'S3_MEDIA_BUCKET': 'money-media'}, token='wrong')
        self.assertEqual(FakeDO.log, [])


if __name__ == '__main__':
    unittest.main()
