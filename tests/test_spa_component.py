"""deploy.json spa: a client built into the backend image, a Node dev server only in dev.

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

from scripts import commands, deploy_config, proxy_image  # noqa: E402
from scripts.compose import go_image, services  # noqa: E402
from scripts.deploy_config import DeployConfig, DeployConfigError, GoConfig, SpaConfig  # noqa: E402
from scripts.proxy import configuration  # noqa: E402

GO_SPA = DeployConfig(
    go=GoConfig(enabled=True, paths=('api', 'health', 'login')),
    spa=SpaConfig(enabled=True, backend='go', build_output='internal/web/dist'),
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


class SpaConfigTest(unittest.TestCase):
    def test_defaults(self) -> None:
        config = load({'go': {}, 'spa': {'build_output': 'internal/web/dist'}})
        self.assertEqual(config.spa, SpaConfig(enabled=True, backend='go', build_output='internal/web/dist'))
        self.assertEqual((config.spa.dir, config.spa.port), ('web_frontend', 5173))
        self.assertTrue(config.spa.path.endswith('/web_frontend'))
        self.assertEqual(config.components, ('go',))
        self.assertEqual(config.dev_components, ('go', 'spa'))

    def test_options(self) -> None:
        config = load({'go': {}, 'spa': {'backend': 'go', 'dir': 'client/app', 'build_output': 'web/dist', 'port': 4000}})
        self.assertEqual((config.spa.dir, config.spa.build_output, config.spa.port), ('client/app', 'web/dist', 4000))

    def test_absent_or_disabled(self) -> None:
        self.assertFalse(load({'go': {}}).spa.enabled)
        self.assertFalse(load({'go': {}, 'spa': {'enabled': False}}).spa.enabled)

    def test_invalid(self) -> None:
        cases = [
            ({'django': {}, 'spa': {'build_output': 'dist'}}, 'spa.backend'),
            ({'go': {}, 'spa': {'backend': 'django', 'build_output': 'dist'}}, 'spa.backend'),
            ({'go': {}, 'spa': {}}, 'spa.build_output'),
            ({'go': {}, 'spa': {'build_output': '../dist'}}, 'spa.build_output'),
            ({'go': {}, 'spa': {'build_output': 'dist', 'dir': '../other'}}, 'spa.dir'),
            ({'go': {}, 'spa': {'build_output': 'dist', 'port': 80}}, 'spa.port'),
            ({'go': {}, 'spa': {'build_output': 'dist', 'port': True}}, 'spa.port'),
            ({'go': {}, 'nextjs': {}, 'spa': {'build_output': 'dist'}}, '"spa" and "nextjs"'),
        ]
        for data, message in cases:
            with self.subTest(data=data), self.assertRaisesRegex(DeployConfigError, message):
                load(data)


class SpaComposeTest(unittest.TestCase):
    def test_dev_service(self) -> None:
        compose = services.build_dev_compose(GO_SPA)
        service = compose['services']['spa']
        self.assertEqual(service['container_name'], 'demo-spa')
        self.assertTrue(service['build']['dockerfile'].endswith('/deploy/docker/Dockerfile.spadev'))
        self.assertEqual(service['environment'], {'HOST': '0.0.0.0', 'PORT': '5173', 'PUBLIC_DOMAIN': 'demo.example.com'})
        self.assertNotIn('env_file', service)
        self.assertEqual(service['volumes'][1], 'spa-node-modules:/app/node_modules')
        self.assertEqual(compose['volumes']['spa-node-modules'], {'driver': 'local', 'name': 'demo-spa-node-modules'})

    def test_no_production_service(self) -> None:
        compose = services.build_prod_compose(GO_SPA, go_image='img')
        self.assertEqual(list(compose['services']), ['demo-go'])


class SpaProxyTest(unittest.TestCase):
    def setUp(self) -> None:
        patcher = mock.patch.object(configuration.project_env, 'extra_domains', [])
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_dev_routes_pages_to_the_dev_server(self) -> None:
        site = configuration.dev_sites(GO_SPA)[0]
        self.assertEqual(site['routes'], [
            {'paths': ['/api', '/health', '/login'], 'upstream': 'http://demo-go:8080', 'timeout': '300s'},
            {'paths': ['/'], 'upstream': 'http://demo-spa:5173'},
        ])

    def test_prod_routes_everything_to_the_backend(self) -> None:
        site = configuration.prod_sites(GO_SPA)[0]
        self.assertEqual(site['routes'], [{'paths': ['/'], 'upstream': 'http://demo-go:8080', 'timeout': '300s'}])


class SpaDockerfileTest(unittest.TestCase):
    def test_prod_builds_the_client_before_go(self) -> None:
        text = go_image.render_dockerfile(GO_SPA.go, dev=False, spa=GO_SPA.spa)
        lines = text.splitlines()
        self.assertIn(f'FROM --platform=$BUILDPLATFORM {go_image.SPA_NODE_IMAGE} AS spa_build', lines)
        self.assertIn('COPY --from=spa_src package.json package-lock.json ./', lines)
        self.assertIn('ENV SPA_OUT_DIR=/out', lines)
        order = [lines.index(line) for line in (
            'RUN npm run build',
            f'FROM {go_image.GO_IMAGE} AS build',
            'COPY . .',
            'RUN rm -rf internal/web/dist',
            'COPY --from=spa_build /out ./internal/web/dist',
        )]
        self.assertEqual(order, sorted(order))
        self.assertLess(lines.index('COPY --from=spa_build /out ./internal/web/dist'),
                        next(i for i, line in enumerate(lines) if 'go build' in line))

    def test_without_spa_unchanged(self) -> None:
        plain = go_image.render_dockerfile(GO_SPA.go, dev=False)
        self.assertEqual(plain, go_image.render_dockerfile(GO_SPA.go, dev=False, spa=SpaConfig()))
        self.assertNotIn('spa', plain)
        self.assertNotIn('spa', go_image.render_dockerfile(GO_SPA.go, dev=True, spa=GO_SPA.spa))


class SpaBuildTest(unittest.TestCase):
    def spa_in(self, directory: str) -> SpaConfig:
        return SpaConfig(enabled=True, backend='go', dir=os.path.basename(directory), build_output='dist')

    def test_build_context_and_checks(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            client = os.path.join(root, 'web')
            os.mkdir(client)
            with mock.patch.object(deploy_config, 'PROJECT_DIR', root):
                spa = self.spa_in(client)
                with self.assertRaisesRegex(DeployConfigError, 'package-lock.json'):
                    commands.spa_build_args(spa)
                open(os.path.join(client, 'package-lock.json'), 'w').close()
                with self.assertRaisesRegex(DeployConfigError, 'node_modules'):
                    commands.spa_build_args(spa)
                with open(os.path.join(client, '.dockerignore'), 'w') as f:
                    f.write('dist\n/node_modules/\n')
                self.assertEqual(commands.spa_build_args(spa), ['--build-context', f'spa_src={client}'])
        self.assertEqual(commands.spa_build_args(SpaConfig()), [])

    def test_go_image_gets_the_context(self) -> None:
        with mock.patch.object(commands, 'get_deploy_config', return_value=GO_SPA), \
                mock.patch.object(commands, 'write_go_dockerfiles'), \
                mock.patch.object(commands, 'check_spa_sources'), \
                mock.patch.object(commands, 'build_proxy_image'), \
                mock.patch.object(commands, 'build_image') as build:
            commands.build_images(proxy_image.ProxyPlan('proxy:1', 'fp', False, 'unchanged'))
        service, _, _, args = build.call_args.args
        self.assertEqual(service, 'go')
        self.assertEqual(args, ['--build-context', f'spa_src={GO_SPA.spa.path}'])


if __name__ == '__main__':
    unittest.main()
