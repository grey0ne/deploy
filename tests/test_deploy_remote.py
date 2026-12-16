"""deploy.json go.transport "remote" and `pc deployremote`: the Go backend on a machine outside the
server, a node of the balancer over its public HTTPS listener (proxy 0.9.0 remote nodes).

Run from the project root: python3.15 -m unittest discover deploy/tests
"""
import os
import plistlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault('PROJECT_NAME', 'demo')
os.environ.setdefault('PROJECT_DOMAIN', 'demo.example.com')

from scripts import bus, deploy_production, deploy_remote  # noqa: E402
from scripts.constants import project_env  # noqa: E402
from scripts.deploy_config import (  # noqa: E402
    ContainerConfig, DeployConfig, DeployConfigError, DjangoConfig, GoConfig, PortMapping, _parse_go,
)
from scripts.errors import EnvConfigError  # noqa: E402
from scripts.proxy import configuration  # noqa: E402

REMOTE = DeployConfig(go=GoConfig(enabled=True, transport='remote', migrate_command='app migrate'), default_backend='go')


class ConfigTest(unittest.TestCase):
    def test_parse(self) -> None:
        self.assertEqual(_parse_go({'go': {'transport': 'remote'}}).transport, 'remote')
        with self.assertRaises(DeployConfigError):
            _parse_go({'go': {'transport': 'remote', 'ports': [25]}})

    def test_a_remote_backend_is_a_node(self) -> None:
        self.assertTrue(REMOTE.go_node)
        self.assertTrue(REMOTE.go_remote)
        self.assertTrue(REMOTE.bus_client)
        self.assertFalse(DeployConfig(go=GoConfig(enabled=True, transport='node')).go_remote)
        # In dev and in the proxy file it is a node like any other.
        self.assertEqual(configuration.app_routes(REMOTE)[0]['node'], project_env.project_name)

    def test_the_client_allows_remote_nodes(self) -> None:
        self.assertTrue(bus.bus_section('demo', 'x' * 40, remote_nodes=True)['clients'][0]['remote_nodes'])
        self.assertNotIn('remote_nodes', bus.bus_section('demo', 'x' * 40)['clients'][0])
        with mock.patch('scripts.deploy_config.get_deploy_config', return_value=REMOTE), \
                mock.patch.object(bus, 'ensure_token', return_value='t' * 40):
            self.assertTrue(bus.project_bus_section('env.prod')['clients'][0]['remote_nodes'])

    def test_deployprod_refuses(self) -> None:
        with mock.patch.object(deploy_production, 'check_registry_config'), \
                mock.patch.object(deploy_production, 'get_deploy_config', return_value=REMOTE):
            with self.assertRaisesRegex(EnvConfigError, 'deployremote'):
                deploy_production.deploy_production()

    def test_only_the_go_backend(self) -> None:
        deploy_remote.check_remote_config(REMOTE)
        for config in (
            DeployConfig(go=GoConfig(enabled=True, transport='node')),
            DeployConfig(go=REMOTE.go, django=DjangoConfig(enabled=True)),
            DeployConfig(go=REMOTE.go, containers=(ContainerConfig(name='vm', image='x:1'),)),
        ):
            with self.assertRaises(EnvConfigError):
                deploy_remote.check_remote_config(config)
        self.assertEqual(PortMapping(1, 1).published, 1)  # (ports refused by the parser above)


class MachineTest(unittest.TestCase):
    def test_machine(self) -> None:
        self.assertIsNone(deploy_remote.machine_from({'NODE_MACHINE': 'local'}).target)
        self.assertEqual(deploy_remote.machine_from({'NODE_MACHINE': 'ci@build'}).target, 'ci@build')
        with self.assertRaises(EnvConfigError):
            deploy_remote.machine_from({})
        self.assertEqual(deploy_remote.node_dir({}), f'~/grey/{project_env.project_name}')
        with self.assertRaises(EnvConfigError):
            deploy_remote.node_dir({'NODE_DIR': '~/a b'})

    def test_platform(self) -> None:
        self.assertEqual(deploy_remote.go_platform('Darwin arm64'), ('darwin', 'arm64'))
        self.assertEqual(deploy_remote.go_platform('Linux x86_64'), ('linux', 'amd64'))
        self.assertEqual(deploy_remote.go_platform('Linux aarch64'), ('linux', 'arm64'))
        for bad in ('FreeBSD amd64', 'Linux riscv64', ''):
            with self.assertRaises(EnvConfigError):
                deploy_remote.go_platform(bad)

    def test_balancer_version(self) -> None:
        self.assertTrue(deploy_remote.accepts_remote_nodes('ghcr.io/x/deploy-proxy:0.9.0'))
        self.assertTrue(deploy_remote.accepts_remote_nodes('ghcr.io/x/deploy-proxy:0.10.1'))
        self.assertFalse(deploy_remote.accepts_remote_nodes('ghcr.io/x/deploy-proxy:0.8.0'))
        self.assertFalse(deploy_remote.accepts_remote_nodes('nginx:latest'))
        self.assertFalse(deploy_remote.accepts_remote_nodes(None))


class FilesTest(unittest.TestCase):
    def test_environment(self) -> None:
        env = deploy_remote.service_environment({'A': '1', 'NODE_MACHINE': 'local', 'NODE_DIR': '~/x'}, '0.1.2')
        self.assertEqual(env['NODE_URL'], f'https://{project_env.project_domain}/_grey/node')
        self.assertEqual(env['PROJECT_VERSION'], '0.1.2')
        self.assertNotIn('NODE_MACHINE', env)
        self.assertIn('/usr/bin', env['PATH'])

    def test_env_script_keeps_values_literal(self) -> None:
        values = {'PLAIN': 'x', 'QUOTE': "it's", 'DOLLAR': '$HOME `id` $(id)', 'SPACES': ' a  b ', 'NL': 'a\nb',
                  'EMPTY': '', 'BACKSLASH': 'a\\b"c'}
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'env.sh')
            with open(path, 'w', encoding='utf-8') as f:
                f.write(deploy_remote.env_script(values))
            script = f'. {path}\n' + ''.join(f'printf "%s\\0" "${name}"\n' for name in values)
            out = subprocess.run(['/bin/sh', '-c', script], capture_output=True, check=True, env={}).stdout.decode()
        self.assertEqual(out.split('\0')[:-1], list(values.values()))

    def test_launchd(self) -> None:
        plist = plistlib.loads(deploy_remote.launchd_plist('one.grey.demo', '/Users/ci/grey/demo'))
        self.assertEqual(plist['Label'], 'one.grey.demo')
        self.assertEqual(plist['ProgramArguments'], ['/bin/sh', '-c', 'cd /Users/ci/grey/demo && . ./env.sh && exec ./app'])
        self.assertTrue(plist['KeepAlive'])
        self.assertEqual(plist['StandardOutPath'], '/Users/ci/grey/demo/logs/app.log')
        self.assertNotIn('EnvironmentVariables', plist)  # the secrets stay in env.sh

    def test_systemd(self) -> None:
        unit = deploy_remote.systemd_unit('demo', '/home/ci/grey/demo')
        self.assertIn("ExecStart=/bin/sh -c 'cd /home/ci/grey/demo && . ./env.sh && exec ./app'", unit)
        self.assertIn('Restart=always', unit)
        self.assertIn('TimeoutStopSec=30', unit)

    def test_restart(self) -> None:
        mac = deploy_remote.restart_script('darwin', 'one.grey.demo', '/d', '/d/service.new')
        self.assertIn('launchctl bootout "gui/$(id -u)/one.grey.demo"', mac)
        self.assertIn('launchctl bootstrap', mac)
        linux = deploy_remote.restart_script('linux', 'one.grey.demo', '/d', '/d/service.new')
        self.assertIn('systemctl --user restart one.grey.demo.service', linux)


class DeployTest(unittest.TestCase):
    """The whole run on this computer as the machine: the server's steps and the supervisor mocked."""

    def test_local_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base, prod = os.path.join(tmp, 'env.base'), os.path.join(tmp, 'env.prod')
            node = os.path.join(tmp, 'node')
            with open(base, 'w') as f:
                f.write('PROJECT_NAME=demo\n')
            with open(prod, 'w') as f:
                f.write(f"NODE_MACHINE=local\nNODE_DIR={node}\nSECRET='s p'\n")
            built: list[tuple[str, str]] = []
            restarted: list[str] = []

            def build(goos: str, goarch: str, main: str, out: str) -> None:
                built.append((goos, goarch))
                with open(out, 'w') as f:  # a "binary" that records migrations
                    f.write('#!/bin/sh\necho "$@ $SECRET" >> calls\n')  # run in the node's directory

            real_run = deploy_remote.Machine.run

            def run(self: deploy_remote.Machine, script: str, capture: bool = False) -> str:
                if 'launchctl' in script or 'systemctl' in script:
                    restarted.append(script)
                    script = script.split('mkdir -p "$HOME')[0]  # moves only, no supervisor
                return real_run(self, script, capture)

            order: list[str] = []
            patches = [
                mock.patch.object(deploy_remote, 'BASE_ENV_FILE', base),
                mock.patch.object(deploy_remote, 'PROD_ENV_FILE', prod),
                mock.patch.object(deploy_remote, 'check_registry_config'),
                mock.patch.object(deploy_remote, 'get_deploy_config', return_value=REMOTE),
                mock.patch.object(deploy_remote, 'check_go_format'),
                mock.patch.object(deploy_remote, 'ensure_bus_token'),
                mock.patch.object(deploy_remote, 'ensure_secret_key'),
                mock.patch.object(deploy_remote, 'read_version', return_value='1.2.3'),
                mock.patch.object(deploy_remote, 'ensure_remote_balancer', side_effect=lambda: order.append('balancer')),
                mock.patch.object(deploy_remote, 'check_dns', side_effect=lambda: order.append('dns')),
                mock.patch.object(deploy_production, 'update_prod_proxy', side_effect=lambda: order.append('proxy')),
                mock.patch.object(deploy_remote, 'build_binary', side_effect=build),
                mock.patch.object(deploy_remote, 'wait_healthy'),
                mock.patch.object(deploy_remote.Machine, 'run', run),
            ]
            for p in patches:
                p.start()
            self.addCleanup(mock.patch.stopall)
            deploy_remote.deploy_remote()

            # The domain first: the server is reached by it (a new remote project has no record yet).
            self.assertEqual(order, ['dns', 'balancer', 'proxy'])
            self.assertEqual(len(built), 1)
            self.assertEqual(sorted(os.listdir(node)), ['.migrate', 'app', 'calls', 'env.sh', 'logs', 'service.new'])
            self.assertEqual(os.stat(os.path.join(node, 'env.sh')).st_mode & 0o777, 0o600)
            with open(os.path.join(node, 'env.sh')) as f:
                env = f.read()
            self.assertIn("export SECRET='s p'", env)
            self.assertIn("export NODE_URL=https://demo.example.com/_grey/node", env)
            self.assertNotIn('NODE_MACHINE', env)
            with open(os.path.join(node, 'calls')) as f:
                self.assertEqual(f.read(), 'migrate s p\n')  # app migrate with the environment
            self.assertEqual(len(restarted), 1)


class CheckDNSTest(unittest.TestCase):
    def check(self, public: str | None, zone: str | None) -> None:
        from scripts import do_utils, server
        with mock.patch.object(server, 'public_address', return_value=public), \
                mock.patch.object(server, 'zone_address', return_value=zone), \
                mock.patch.object(do_utils, 'ensure_a_record') as ensure:
            try:
                deploy_remote.check_dns()
            finally:
                ensure.assert_not_called()  # never creates: initinfra does

    def test_public_record(self) -> None:
        self.check('203.0.113.7', None)

    def test_new_record_in_the_zone(self) -> None:
        self.check(None, '203.0.113.7')

    def test_missing_points_to_initinfra(self) -> None:
        from scripts.errors import EnvConfigError
        with self.assertRaisesRegex(EnvConfigError, 'pc initinfra'):
            self.check(None, None)


class WaitHealthyTest(unittest.TestCase):
    def test_waits_for_200(self) -> None:
        import http.server
        import threading
        codes = iter([503, 200])

        class Health(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                self.send_response(next(codes))
                self.end_headers()

            def log_message(self, *args) -> None:
                pass
        httpd = http.server.HTTPServer(('127.0.0.1', 0), Health)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        with mock.patch.object(deploy_remote, 'HEALTH_POLL', 0.01, create=True), mock.patch('time.sleep'):
            deploy_remote.wait_healthy(f'http://127.0.0.1:{httpd.server_port}/health', timeout=5)

if __name__ == '__main__':
    unittest.main()
