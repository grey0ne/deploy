"""deploy.json containers: extra ready-made containers configured entirely in deploy.json.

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

from scripts import deploy_production  # noqa: E402
from scripts.compose import services  # noqa: E402
from scripts.constants import PROJECT_DIR  # noqa: E402
from scripts.deploy_config import DeployConfigError  # noqa: E402
from tests.test_go_component import load  # noqa: E402

VM = {
    'image': 'victoriametrics/victoria-metrics:v1.157.0',
    'command': ['-storageDataPath=/storage', '-promscrape.config=/config/scrape.yml'],
    'environment': {'TZ': 'UTC'},
    'volumes': {'data': '/storage'},
    'files': {'victoriametrics': '/config'},
    'port': 8428,
    'url_env': 'VICTORIAMETRICS_URL',
    'stop_grace_period': '30s',
}


def config_with(container: dict, name: str = 'victoriametrics', **extra):
    return load({'go': {}, 'containers': {name: container}, **extra})


class ContainerConfigTest(unittest.TestCase):
    def test_parsed(self) -> None:
        c = config_with(VM).containers[0]
        self.assertEqual(c.name, 'victoriametrics')
        self.assertEqual(c.command, ('-storageDataPath=/storage', '-promscrape.config=/config/scrape.yml'))
        self.assertEqual(c.volumes, (('data', '/storage'),))
        self.assertEqual(c.files, (('victoriametrics', '/config'),))
        self.assertEqual((c.port, c.url_env, c.env_files), (8428, 'VICTORIAMETRICS_URL', False))

    def test_none(self) -> None:
        self.assertEqual(load({'go': {}}).containers, ())

    def test_invalid(self) -> None:
        cases = {
            'no tag': ({**VM, 'image': 'victoriametrics/victoria-metrics'}, 'victoriametrics'),
            'latest': ({**VM, 'image': 'redis:latest'}, 'victoriametrics'),
            'reserved name': (VM, 'redis'),
            'bad name': (VM, 'Victoria'),
            'unknown key': ({**VM, 'privileged': True}, 'victoriametrics'),
            'command string': ({**VM, 'command': '-a -b'}, 'victoriametrics'),
            'relative path': ({**VM, 'volumes': {'data': 'storage'}}, 'victoriametrics'),
            'files outside': ({**VM, 'files': {'../secrets': '/config'}}, 'victoriametrics'),
            'files absolute': ({**VM, 'files': {'/etc': '/config'}}, 'victoriametrics'),
            'url without port': ({k: v for k, v in VM.items() if k != 'port'}, 'victoriametrics'),
            'bad env': ({**VM, 'environment': {'tz': 'UTC'}}, 'victoriametrics'),
            'bad grace': ({**VM, 'stop_grace_period': '30'}, 'victoriametrics'),
        }
        for case, (container, name) in cases.items():
            with self.subTest(case), self.assertRaises(DeployConfigError):
                config_with(container, name)

    def test_url_env_unique(self) -> None:
        with self.assertRaises(DeployConfigError):
            load({'go': {}, 'containers': {'a': VM, 'b': VM}})


class ContainerComposeTest(unittest.TestCase):
    def test_dev(self) -> None:
        compose = services.build_dev_compose(config_with(VM))
        service = compose['services']['victoriametrics']
        self.assertEqual(service['container_name'], 'demo-victoriametrics')
        self.assertEqual(service['image'], VM['image'])
        self.assertEqual(service['command'], VM['command'])
        self.assertEqual(service['environment'], {'TZ': 'UTC'})
        self.assertEqual(service['volumes'], [
            'demo-victoriametrics-data:/storage', f'{PROJECT_DIR}/victoriametrics:/config:ro',
        ])
        self.assertEqual(service['networks'], ['app', 'devnet'])
        self.assertNotIn('env_file', service)
        self.assertEqual(compose['volumes']['demo-victoriametrics-data'],
                         {'driver': 'local', 'name': 'demo-victoriametrics-data'})
        self.assertEqual(compose['services']['go']['environment'],
                         {'DATABASE_MIGRATE_ON_START': 'true', 'VICTORIAMETRICS_URL': 'http://demo-victoriametrics:8428'})

    def test_prod(self) -> None:
        compose = services.build_prod_compose(config_with({**VM, 'env_files': True}), go_image='img')
        service = compose['services']['demo-victoriametrics']
        self.assertEqual(service['volumes'], [
            '/app/demo/victoriametrics/data:/storage',
            '/app/demo/victoriametrics/files/victoriametrics:/config:ro',
        ])
        self.assertEqual(service['networks'], ['prodnet'])
        self.assertEqual(service['env_file'], ['/app/demo/env.base', '/app/demo/env'])
        self.assertEqual(service['stop_grace_period'], '30s')
        self.assertIn('logging', service)
        self.assertNotIn('ports', service)
        self.assertEqual(compose['services']['demo-go']['environment'],
                         {'VICTORIAMETRICS_URL': 'http://demo-victoriametrics:8428'})

    def test_values_are_literal(self) -> None:
        compose = services.build_prod_compose(
            config_with({'image': 'busybox:1.37', 'command': ['echo', '$HOME'], 'environment': {'A': 'x$y'}}, 'tool'),
            go_image='img')
        self.assertEqual(compose['services']['demo-tool']['command'], ['echo', '$$HOME'])
        self.assertEqual(compose['services']['demo-tool']['environment'], {'A': 'x$$y'})

    def test_minimal(self) -> None:
        compose = services.build_prod_compose(config_with({'image': 'busybox:1.37'}, 'tool'), go_image='img')
        self.assertEqual(compose['services']['demo-tool'], {
            'image': 'busybox:1.37', 'networks': ['prodnet'], 'logging': services.PROD_LOGGING,
        })
        self.assertNotIn('environment', compose['services']['demo-go'])


class ContainerDeployTest(unittest.TestCase):
    def test_remote_dirs(self) -> None:
        self.assertEqual(deploy_production.container_remote_dirs(config_with(VM)),
                         ['mkdir -p /app/demo/victoriametrics/data'])

    def test_files_moved_into_place(self) -> None:
        # Run the commands for real: the target directory stays the same (a running container
        # bind-mounts it), its files are the new copy's, stale ones are gone.
        with tempfile.TemporaryDirectory() as tmp:
            target, staged = os.path.join(tmp, 'c dir'), os.path.join(tmp, 'c dir.new')
            for path, text in {'scrape.yml': 'old', 'gone.yml': 'x', 'sub/a.yml': 'old', 'was_file': 'x'}.items():
                os.makedirs(os.path.dirname(os.path.join(target, path)), exist_ok=True)
                with open(os.path.join(target, path), 'w') as f:
                    f.write(text)
            os.makedirs(os.path.join(target, 'gone_dir/deep'))
            inode = os.stat(target).st_ino
            for path, text in {'scrape.yml': 'new', 'sub/a.yml': 'new', 'sub/b.yml': 'b', 'was_file/c.yml': 'c'}.items():
                os.makedirs(os.path.dirname(os.path.join(staged, path)), exist_ok=True)
                with open(os.path.join(staged, path), 'w') as f:
                    f.write(text)
            subprocess.run(['bash', '-s'], input='\n'.join(deploy_production.container_files_commands(staged, target)),
                           encoding='utf8', check=True)
            self.assertEqual(os.stat(target).st_ino, inode)
            self.assertFalse(os.path.exists(staged))
            found = {}
            for root, _, names in os.walk(target):
                for name in names:
                    with open(os.path.join(root, name)) as f:
                        found[os.path.relpath(os.path.join(root, name), target)] = f.read()
            self.assertEqual(found, {'scrape.yml': 'new', 'sub/a.yml': 'new', 'sub/b.yml': 'b', 'was_file/c.yml': 'c'})
            self.assertFalse(os.path.exists(os.path.join(target, 'gone_dir')))

    def test_files_first_copy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target, staged = os.path.join(tmp, 'c'), os.path.join(tmp, 'c.new')
            os.makedirs(staged)
            with open(os.path.join(staged, 'scrape.yml'), 'w') as f:
                f.write('new')
            subprocess.run(['bash', '-s'], input='\n'.join(deploy_production.container_files_commands(staged, target)),
                           encoding='utf8', check=True)
            self.assertEqual(os.listdir(target), ['scrape.yml'])

    def test_missing_files_dir(self) -> None:
        config = config_with({**VM, 'files': {'no-such-dir': '/config'}})
        with self.assertRaises(SystemExit):
            deploy_production.check_container_files(config)
        with mock.patch.object(deploy_production.os.path, 'isdir', return_value=True):
            deploy_production.check_container_files(config)


if __name__ == '__main__':
    unittest.main()
