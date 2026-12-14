"""deploy.json go.transport "node": the Go backend serves through its own connection to the
balancer (go_utils nodex, proxy/NODES.md) instead of a port.

Run from the project root: python3.15 -m unittest discover deploy/tests
"""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault('PROJECT_NAME', 'demo')
os.environ.setdefault('PROJECT_DOMAIN', 'demo.example.com')

from scripts import bus, deploy_production  # noqa: E402
from scripts.compose import services  # noqa: E402
from scripts.constants import project_env  # noqa: E402
from scripts.deploy_config import (  # noqa: E402
    DeployConfig, DeployConfigError, GoConfig, NextjsConfig, PortMapping, _parse_go, _validate_components,
)
from scripts.proxy import configuration  # noqa: E402

NODE = DeployConfig(go=GoConfig(enabled=True, transport='node'), default_backend='go')
HTTP = DeployConfig(go=GoConfig(enabled=True), default_backend='go')


def go_service(compose: dict) -> dict:
    return next(s for name, s in compose['services'].items() if name.endswith('go'))


class ConfigTest(unittest.TestCase):
    def test_parse(self) -> None:
        self.assertEqual(_parse_go({'go': {}}).transport, 'http')
        self.assertEqual(_parse_go({'go': {'transport': 'node'}}).transport, 'node')
        with self.assertRaises(DeployConfigError):
            _parse_go({'go': {'transport': 'grpc'}})

    def test_a_node_is_a_client_of_the_balancer(self) -> None:
        self.assertTrue(NODE.go_node)
        self.assertTrue(NODE.bus_client)
        self.assertFalse(NODE.bus_enabled)
        self.assertFalse(HTTP.bus_client)

    def test_nextjs_cannot_call_a_node(self) -> None:
        config = DeployConfig(go=NODE.go, nextjs=NextjsConfig(enabled=True, backend='go'), default_backend='go')
        with self.assertRaises(DeployConfigError):
            _validate_components(config)


class RoutesTest(unittest.TestCase):
    def test_node_routes(self) -> None:
        for routes in (configuration.app_routes(NODE), configuration.app_routes(NODE, dev=True)):
            self.assertEqual(routes, [{'paths': ['/'], 'node': project_env.project_name, 'timeout': '300s'}])
        self.assertIn('upstream', configuration.app_routes(HTTP)[0])

    def test_the_file_has_the_client(self) -> None:
        with mock.patch('scripts.deploy_config.get_deploy_config', return_value=NODE), \
                mock.patch.dict(os.environ, {bus.TOKEN_VAR: 'node-token-0123456789abcdef0123456789'}):
            section = bus.project_bus_section('/nonexistent/env.prod')
        self.assertEqual(section['clients'][0]['name'], project_env.project_name)


class ComposeTest(unittest.TestCase):
    def test_prod(self) -> None:
        go = go_service(services.build_prod_compose(NODE, go_image='img'))
        self.assertEqual(go['environment']['NODE_URL'], 'http://proxy:7070/node')
        self.assertEqual(go['environment']['NODE_READY_FILE'], bus.NODE_READY_FILE)
        self.assertNotIn('BUS_URL', go['environment'])  # the bus only with deploy.json bus
        self.assertEqual(go['healthcheck']['test'], ['CMD', 'test', '-f', bus.NODE_READY_FILE])
        self.assertEqual(go['stop_grace_period'], services.GO_NODE_STOP_GRACE)
        self.assertEqual(go['deploy']['update_config']['order'], 'start-first')
        self.assertNotIn('ports', go)

    def test_host_ports_stop_first(self) -> None:
        config = DeployConfig(go=GoConfig(enabled=True, transport='node', ports=(PortMapping(25, 25),)), default_backend='go')
        go = go_service(services.build_prod_compose(config, go_image='img'))
        self.assertEqual(go['deploy']['update_config']['order'], 'stop-first')

    def test_dev(self) -> None:
        go = go_service(services.build_dev_compose(NODE))
        self.assertEqual(go['environment']['NODE_URL'], 'http://proxy:7070/node')

    def test_http_unchanged(self) -> None:
        go = go_service(services.build_prod_compose(HTTP, go_image='img'))
        self.assertNotIn('NODE_URL', go.get('environment', {}))
        self.assertNotIn('healthcheck', go)
        self.assertNotIn('deploy', go)


class SwitchTest(unittest.TestCase):
    def test_proxy_routes_nodes_check(self) -> None:
        for output, expected in (('yes\n', True), ('', False)):
            with mock.patch.object(deploy_production, 'remote_command_output', return_value=output) as remote:
                self.assertEqual(deploy_production.prod_proxy_routes_nodes(), expected)
            self.assertIn(f"'node: {project_env.project_name}'", remote.call_args.args[0])


if __name__ == '__main__':
    unittest.main()
