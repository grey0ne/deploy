"""deploy.json go.transport "node": the Go backend serves through its own connection to the
balancer (go_utils nodex, proxy/NODES.md) instead of a port.

Run from the project root: python3.15 -m unittest discover deploy/tests
"""
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault('PROJECT_NAME', 'demo')
os.environ.setdefault('PROJECT_DOMAIN', 'demo.example.com')

from scripts import balancer_ports, bus, deploy_production  # noqa: E402
from scripts.compose import services  # noqa: E402
from scripts.constants import project_env  # noqa: E402
from scripts.deploy_config import (  # noqa: E402
    DeployConfig, DeployConfigError, GoConfig, NextjsConfig, PortMapping, _parse_go, _validate_components,
)
from scripts.proxy import configuration  # noqa: E402

NODE = DeployConfig(go=GoConfig(enabled=True, transport='node'), default_backend='go')
HTTP = DeployConfig(go=GoConfig(enabled=True), default_backend='go')
PORTS = DeployConfig(go=GoConfig(enabled=True, transport='node', ports=(
    PortMapping(25, 25, protocol='smtp', tls=True), PortMapping(993, 993, tls=True), PortMapping(2525, 25),
)), default_backend='go')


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
        # frequent checks (each a process in the container) only while the task starts
        self.assertEqual((go['healthcheck']['start_interval'], go['healthcheck']['interval']), ('1s', '1h'))
        self.assertEqual(go['stop_grace_period'], services.GO_NODE_STOP_GRACE)
        self.assertEqual(go['deploy']['update_config']['order'], 'start-first')
        self.assertNotIn('ports', go)

    def test_ports_are_the_balancers(self) -> None:
        go = go_service(services.build_prod_compose(PORTS, go_image='img'))
        self.assertNotIn('ports', go)
        self.assertEqual(go['deploy']['update_config']['order'], 'start-first')
        self.assertNotIn('ports', go_service(services.build_dev_compose(PORTS)))

    def test_dev(self) -> None:
        go = go_service(services.build_dev_compose(NODE))
        self.assertEqual(go['environment']['NODE_URL'], 'http://proxy:7070/node')

    def test_http_unchanged(self) -> None:
        go = go_service(services.build_prod_compose(HTTP, go_image='img'))
        self.assertNotIn('NODE_URL', go.get('environment', {}))
        self.assertNotIn('healthcheck', go)
        self.assertNotIn('deploy', go)


class PortsTest(unittest.TestCase):
    def test_parse(self) -> None:
        go = _parse_go({'go': {'transport': 'node', 'ports': [
            25, '2525:25', {'port': 26, 'protocol': 'smtp'}, {'port': 993, 'target': 1993, 'tls': True},
        ]}})
        self.assertEqual(go.ports, (
            PortMapping(25, 25), PortMapping(2525, 25), PortMapping(26, 26, protocol='smtp', tls=True),
            PortMapping(993, 1993, tls=True),
        ))
        for ports in ([{'port': 25, 'protocol': 'http'}], [{'port': 25, 'protocol': 'smtp', 'tls': False}],
                      [{'port': 25, 'extra': 1}], [{'port': 443}], [{'port': 25, 'target': 'x'}]):
            with self.subTest(ports=ports), self.assertRaises(DeployConfigError):
                _parse_go({'go': {'transport': 'node', 'ports': ports}})
        with self.assertRaises(DeployConfigError):  # the balancer serves tls and smtp: nodes only
            _parse_go({'go': {'ports': [{'port': 993, 'tls': True}]}})

    def test_section(self) -> None:
        name, domain = project_env.project_name, project_env.project_domain
        self.assertEqual(configuration.ports_section(PORTS), [
            {'port': 25, 'node': name, 'target': 25, 'protocol': 'smtp', 'tls': {'domain': domain}},
            {'port': 993, 'node': name, 'target': 993, 'tls': {'domain': domain}},
            {'port': 2525, 'node': name, 'target': 25},
        ])
        self.assertIsNone(configuration.ports_section(NODE))
        self.assertIn('ports:', configuration.render_sites([], None, configuration.ports_section(PORTS)))
        http_ports = DeployConfig(go=GoConfig(enabled=True, ports=(PortMapping(25, 25),)), default_backend='go')
        self.assertIsNone(configuration.ports_section(http_ports))

    def test_registry(self) -> None:
        self.assertEqual(balancer_ports.project_ports(PORTS), [25, 993, 2525])
        self.assertEqual(balancer_ports.project_ports(HTTP), [])
        self.assertEqual(balancer_ports.parse('25\n993\n\n25\n80 443 junk 70000\n'), {25, 993})
        self.assertEqual(balancer_ports.update_flags({25, 110}, {25, 993}), [
            '--publish-add published=993,target=993,protocol=tcp,mode=host', '--publish-rm 110',
        ])
        self.assertEqual(balancer_ports.update_flags({25}, {25}), [])
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.object(balancer_ports.project_env, 'proxy_config_dir', directory):
            with open(os.path.join(directory, 'other.ports'), 'w') as f:
                f.write('587\n')
            balancer_ports.register_dev(PORTS)
            self.assertEqual(balancer_ports.registered_dev(), (25, 587, 993, 2525))
            balancer_ports.register_dev(HTTP)
            self.assertEqual(balancer_ports.registered_dev(), (587,))

    def test_balancer_publishes_them(self) -> None:
        prod = services.build_prod_balancer_compose((25, 993))['services']['proxy']['ports']
        self.assertEqual([p['published'] for p in prod], [80, 443, 25, 993])
        self.assertTrue(all(p['mode'] == 'host' for p in prod))
        dev = services.build_dev_balancer_compose((25,))['services']['proxy']['ports']
        self.assertEqual(dev, ['80:80', '443:443', '25:25'])


class SwitchTest(unittest.TestCase):
    def test_proxy_routes_nodes_check(self) -> None:
        for output, expected in (('yes\n', True), ('', False)):
            with mock.patch.object(deploy_production, 'remote_command_output', return_value=output) as remote:
                self.assertEqual(deploy_production.prod_proxy_routes_nodes(), expected)
            self.assertIn(f"'node: {project_env.project_name}'", remote.call_args.args[0])


if __name__ == '__main__':
    unittest.main()
