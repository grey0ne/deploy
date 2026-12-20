"""deploy.json go: config, compose services, Dockerfiles, proxy routes, commands.

Run from the project root: python3.15 -m unittest discover deploy/tests
"""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# scripts.constants reads the environment on import
os.environ.setdefault('PROJECT_NAME', 'demo')
os.environ.setdefault('PROJECT_DOMAIN', 'demo.example.com')

from scripts import dev_commands, deploy_config  # noqa: E402
from scripts.compose import go_image, services  # noqa: E402
from scripts.deploy_config import (  # noqa: E402
    DeployConfig, DeployConfigError, DjangoConfig, GoConfig, NextjsConfig, PortMapping, _parse_go,
)
from scripts.proxy import configuration  # noqa: E402

GO_NEXTJS = DeployConfig(
    go=GoConfig(enabled=True, ports=(PortMapping(25, 25), PortMapping(993, 993)), tls_certs=True),
    nextjs=NextjsConfig(enabled=True, backend='go'),
    default_backend='go',
)


def load(data: dict) -> DeployConfig:
    """load_deploy_config() for the given deploy.json content."""
    with tempfile.TemporaryDirectory() as directory:
        path = os.path.join(directory, 'deploy.json')
        with open(path, 'w', encoding='utf-8') as f:
            json.dump(data, f)
        with mock.patch.object(deploy_config, 'DEPLOY_CONFIG_FILE', path):
            deploy_config.reset_deploy_config()
            try:
                return deploy_config.load_deploy_config()
            finally:
                deploy_config.reset_deploy_config()


class GoConfigTest(unittest.TestCase):
    def test_defaults(self) -> None:
        go = _parse_go({'go': {}})
        self.assertEqual(go, GoConfig(enabled=True))
        self.assertEqual((go.paths, go.main, go.ports, go.tls_certs), (('api', 'health'), './cmd/server', (), False))

    def test_absent_or_disabled(self) -> None:
        self.assertFalse(_parse_go({}).enabled)
        self.assertFalse(_parse_go({'go': {'enabled': False}}).enabled)

    def test_ports(self) -> None:
        go = _parse_go({'go': {'ports': [25, '2525:25', '1993:993']}})
        self.assertEqual(go.ports, (PortMapping(25, 25), PortMapping(2525, 25), PortMapping(1993, 993)))

    def test_invalid_ports(self) -> None:
        for ports in ([0], [70000], ['abc'], [True], [80], ['443:8443'], [25, '25:2525'], 25):
            with self.subTest(ports=ports), self.assertRaises(DeployConfigError):
                _parse_go({'go': {'ports': ports}})

    def test_main(self) -> None:
        self.assertEqual(_parse_go({'go': {'main': './cmd/greymail'}}).main, './cmd/greymail')
        for main in ('cmd/server', '../x', './a/../../b', 5):
            with self.subTest(main=main), self.assertRaises(DeployConfigError):
                _parse_go({'go': {'main': main}})

    def test_go_with_nextjs_selects_backend(self) -> None:
        config = load({'go': {}, 'nextjs': {}})
        self.assertEqual((config.backends, config.nextjs.backend, config.default_backend), (('go',), 'go', 'go'))
        self.assertEqual(config.components, ('go', 'nextjs'))

    def test_several_backends_need_choices_and_disjoint_paths(self) -> None:
        with self.assertRaisesRegex(DeployConfigError, '"django.paths" and "go.paths" overlap'):
            load({'django': {}, 'go': {}, 'default_backend': 'go'})
        with self.assertRaisesRegex(DeployConfigError, 'default_backend'):
            load({'django': {}, 'go': {'paths': ['mail']}})
        with self.assertRaisesRegex(DeployConfigError, 'nextjs.backend'):
            load({'django': {}, 'go': {'paths': ['mail']}, 'nextjs': {}, 'default_backend': 'django'})
        config = load({'django': {}, 'go': {'paths': ['mail']}, 'nextjs': {'backend': 'go'}, 'default_backend': 'django'})
        self.assertEqual(config.backends, ('django', 'go'))

    def test_nextjs_backend_must_be_enabled(self) -> None:
        with self.assertRaisesRegex(DeployConfigError, 'nextjs.backend'):
            load({'django': {}, 'nextjs': {'backend': 'go'}})


class GoComposeTest(unittest.TestCase):
    def test_dev_service(self) -> None:
        service = services.build_dev_compose(GO_NEXTJS)['services']['go']
        self.assertEqual(service['container_name'], 'demo-go')
        self.assertEqual(service['build']['dockerfile'], go_image.DEV_DOCKERFILE)
        self.assertEqual(service['ports'], ['25:25', '993:993'])
        self.assertIn(f'{services.project_env.ssl_certs_dir}:/certs:ro', service['volumes'])
        self.assertEqual(service['environment'], {
            'DATABASE_MIGRATE_ON_START': 'true',
            'TLS_CERT_FILE': '/certs/demo.crt', 'TLS_KEY_FILE': '/certs/demo.key',
        })

    def test_dev_volumes_and_postgres(self) -> None:
        config = DeployConfig(go=GoConfig(enabled=True), default_backend='go', postgres_enabled=True)
        compose = services.build_dev_compose(config)
        # Postgres is the shared dev container (dev_shared.py), not a service of the project.
        self.assertNotIn('depends_on', compose['services']['go'])
        self.assertNotIn('postgres', compose['services'])
        self.assertNotIn('postgres-data', compose['volumes'])
        self.assertNotIn('ports', compose['services']['go'])
        self.assertEqual(compose['services']['go']['environment'], {'DATABASE_MIGRATE_ON_START': 'true'})
        self.assertEqual(compose['volumes']['go-mod'], {'driver': 'local', 'name': 'demo-go-mod'})

    def test_prod_service(self) -> None:
        compose = services.build_prod_compose(GO_NEXTJS, go_image='img@sha256:1', nextjs_image='next')
        service = compose['services']['demo-go']
        self.assertEqual(service['image'], 'img@sha256:1')
        self.assertEqual(service['ports'], [
            {'target': 25, 'published': 25, 'protocol': 'tcp', 'mode': 'host'},
            {'target': 993, 'published': 993, 'protocol': 'tcp', 'mode': 'host'},
        ])
        self.assertEqual(service['volumes'], [f'{services.PROD_PROXY_ACME_DIR}:/certs:ro'])
        self.assertEqual(service['environment'], {'TLS_ACME_CACHE_DIR': '/certs', 'TLS_DOMAIN': 'demo.example.com'})
        self.assertEqual(compose['services']['demo-nextjs']['environment'],
                         {'BACKEND_INTERNAL_URL': 'http://demo-go:8080'})


class GoDockerfileTest(unittest.TestCase):
    def test_prod(self) -> None:
        text = go_image.render_dockerfile(GoConfig(enabled=True, main='./cmd/mail', ports=(PortMapping(2525, 25),)), dev=False)
        self.assertIn(f'FROM {go_image.GO_IMAGE} AS build', text)
        self.assertIn('COPY go.* ./', text)
        self.assertIn('go build -trimpath -ldflags="-s -w" -o /out/app ./cmd/mail', text)
        self.assertIn(f'FROM {go_image.GO_RUNTIME_IMAGE}', text)
        self.assertIn('EXPOSE 8080 25', text)
        self.assertIn('CMD ["/usr/local/bin/app"]', text)

    def test_dev(self) -> None:
        text = go_image.render_dockerfile(GoConfig(enabled=True), dev=True)
        self.assertIn(f'go install github.com/air-verse/air@{go_image.AIR_VERSION}', text)
        self.assertIn('"--build.cmd", "go build -o /tmp/app ./cmd/server"', text)
        self.assertIn('WORKDIR /app/src', text)

    def test_written_only_when_enabled(self) -> None:
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.object(go_image, 'GENERATED_DIR', directory), \
                mock.patch.object(go_image, 'DEV_DOCKERFILE', os.path.join(directory, 'Dockerfile.godev')), \
                mock.patch.object(go_image, 'PROD_DOCKERFILE', os.path.join(directory, 'Dockerfile.goprod')):
            go_image.write_go_dockerfiles(DeployConfig(django=DjangoConfig(enabled=True), default_backend='django'))
            self.assertEqual(os.listdir(directory), [])
            go_image.write_go_dockerfiles(GO_NEXTJS)
            self.assertEqual(sorted(os.listdir(directory)), [
                'Dockerfile.godev', 'Dockerfile.godev.dockerignore', 'Dockerfile.goprod', 'Dockerfile.goprod.dockerignore',
            ])
            # a developer's local go.work (use ../../go_utils) never reaches the image
            with open(os.path.join(directory, 'Dockerfile.goprod.dockerignore'), encoding='utf-8') as f:
                ignored = f.read().splitlines()
            self.assertIn('go.work', ignored)
            self.assertIn('go.work.sum', ignored)


class GoProxyTest(unittest.TestCase):
    def test_routes(self) -> None:
        with mock.patch.object(configuration.project_env, 'extra_domains', []):
            site = configuration.prod_sites(GO_NEXTJS)[0]
        self.assertEqual(site['routes'], [
            {'paths': ['/api', '/health'], 'upstream': 'http://demo-go:8080', 'timeout': '300s'},
            {'paths': ['/'], 'upstream': 'http://demo-nextjs:3000'},
        ])


class GoDevCommandTest(unittest.TestCase):
    def setUp(self) -> None:
        patcher = mock.patch.object(dev_commands, 'get_deploy_config', return_value=GO_NEXTJS)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_app_becomes_go_run(self) -> None:
        self.assertEqual(dev_commands.dev_go_command('app migrate'), 'go run ./cmd/server migrate')
        self.assertEqual(dev_commands.dev_go_command('/usr/local/bin/app'), 'go run ./cmd/server')
        self.assertEqual(dev_commands.dev_go_command('echo app'), 'echo app')

    def test_migrate_and_test(self) -> None:
        config = DeployConfig(go=GoConfig(enabled=True, migrate_command='app migrate'), default_backend='go')
        with mock.patch.object(dev_commands, 'get_deploy_config', return_value=config), \
                mock.patch.object(dev_commands, 'ensure_dev_shared') as shared, \
                mock.patch.object(dev_commands, 'run') as run:
            dev_commands.migrate([])
            dev_commands.test([])
            dev_commands.test(['./internal/web', '-run', 'TestX'])
        shared.assert_called_with(config)  # the test database exists before the tests run
        commands = [call.args[0][call.args[0].index('--rm') + 1:] for call in run.call_args_list]
        env = ['-e', 'TEST_DATABASE_URL=postgres://demo:demo@dev-postgres:5432/demo_test?sslmode=disable', '-e', 'GOWORK=off']
        self.assertEqual(commands, [
            ['go', 'sh', '-c', 'go run ./cmd/server migrate'],
            [*env, 'go', 'go', 'test', './...'],
            [*env, 'go', 'go', 'test', './internal/web', '-run', 'TestX'],
        ])


if __name__ == '__main__':
    unittest.main()


class MigrateOnStartTest(unittest.TestCase):
    def test_dev_only(self) -> None:
        dev = services.dev_go_service(GO_NEXTJS)
        self.assertEqual(dev['environment']['DATABASE_MIGRATE_ON_START'], 'true')
        self.assertIn('TLS_CERT_FILE', ' '.join(dev['environment']))
        prod = services.build_prod_compose(GO_NEXTJS, go_image='img')
        go = next(s for name, s in prod['services'].items() if name.endswith('-go'))
        self.assertNotIn('DATABASE_MIGRATE_ON_START', go.get('environment', {}))
