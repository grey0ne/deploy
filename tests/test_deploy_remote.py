"""deploy.json "remote" and `pc deployremote`: a program of the project (a CI worker) installed on
a machine outside the server, with only the variables it is meant to have.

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

from scripts import deploy_remote  # noqa: E402
from scripts.constants import project_env  # noqa: E402
from scripts.deploy_config import (  # noqa: E402
    DeployConfig, DeployConfigError, GoConfig, RemoteConfig, _parse_go, _parse_remote,
)
from scripts.errors import EnvConfigError  # noqa: E402

REMOTE = DeployConfig(go=GoConfig(enabled=True, transport='node'), default_backend='go',
                      remote=RemoteConfig(enabled=True, main='./cmd/worker', env=('WORKER_', 'DEPLOY_TIMEOUT')))


class ConfigTest(unittest.TestCase):
    def test_parse(self) -> None:
        self.assertFalse(_parse_remote({}).enabled)
        r = _parse_remote({'remote': {'main': './cmd/worker', 'env': ['WORKER_', 'X']}})
        self.assertEqual((r.enabled, r.main, r.env), (True, './cmd/worker', ('WORKER_', 'X')))
        for bad in ({'main': '../x'}, {}, {'main': './cmd/w', 'env': ['lower']}, {'main': './cmd/w', 'env': 'WORKER_'},
                    {'main': './cmd/w', 'other': 1}):
            with self.assertRaises(DeployConfigError, msg=bad):
                _parse_remote({'remote': bad})

    def test_no_remote_transport(self) -> None:
        with self.assertRaises(DeployConfigError):
            _parse_go({'go': {'transport': 'remote'}})

    def test_needs_the_section(self) -> None:
        deploy_remote.check_remote_config(REMOTE.remote)
        with self.assertRaisesRegex(EnvConfigError, '"remote"'):
            deploy_remote.check_remote_config(RemoteConfig())


class MachineTest(unittest.TestCase):
    def test_machine(self) -> None:
        self.assertIsNone(deploy_remote.machine_from({'REMOTE_MACHINE': 'local'}).target)
        self.assertEqual(deploy_remote.machine_from({'REMOTE_MACHINE': 'ci@build'}).target, 'ci@build')
        with self.assertRaises(EnvConfigError):
            deploy_remote.machine_from({})
        self.assertEqual(deploy_remote.remote_dir({}), f'~/grey/{project_env.project_name}')
        with self.assertRaises(EnvConfigError):
            deploy_remote.remote_dir({'REMOTE_DIR': '~/a b'})

    def test_platform(self) -> None:
        self.assertEqual(deploy_remote.go_platform('Darwin arm64'), ('darwin', 'arm64'))
        self.assertEqual(deploy_remote.go_platform('Linux x86_64'), ('linux', 'amd64'))
        self.assertEqual(deploy_remote.go_platform('Linux aarch64'), ('linux', 'arm64'))
        for bad in ('FreeBSD amd64', 'Linux riscv64', ''):
            with self.assertRaises(EnvConfigError):
                deploy_remote.go_platform(bad)


class FilesTest(unittest.TestCase):
    def test_environment_only_what_is_named(self) -> None:
        values = {'PROJECT_NAME': 'demo', 'PROJECT_DOMAIN': 'd.example.com', 'WORKER_TOKEN': 't', 'WORKER_URL': 'u',
                  'DEPLOY_TIMEOUT': '1h', 'DEPLOY_TIMEOUTX': 'no', 'DATABASE_PASSWORD': 'secret', 'SECRET_KEY': 'k',
                  'REMOTE_MACHINE': 'local', 'REMOTE_DIR': '~/x', 'WORKER': 'no'}
        env = deploy_remote.service_environment(values, REMOTE.remote.env, '0.1.2')
        self.assertEqual(sorted(env), ['DEPLOY_TIMEOUT', 'PATH', 'PROJECT_DOMAIN', 'PROJECT_NAME', 'PROJECT_VERSION',
                                       'WORKER_TOKEN', 'WORKER_URL'])
        self.assertEqual(env['PROJECT_VERSION'], '0.1.2')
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

    def test_restart_and_status(self) -> None:
        mac = deploy_remote.restart_script('darwin', 'one.grey.demo', '/d', '/d/service.new')
        self.assertIn('launchctl bootout "gui/$(id -u)/one.grey.demo"', mac)
        self.assertIn('launchctl bootstrap', mac)
        linux = deploy_remote.restart_script('linux', 'one.grey.demo', '/d', '/d/service.new')
        self.assertIn('systemctl --user restart one.grey.demo.service', linux)
        self.assertIn('launchctl print', deploy_remote.status_script('darwin', 'one.grey.demo'))
        self.assertIn('is-active', deploy_remote.status_script('linux', 'one.grey.demo'))


class DeployTest(unittest.TestCase):
    """The whole run on this computer as the machine: the supervisor mocked; nothing of the server."""

    def run_deploy(self, running: bool) -> tuple[str, list[str]]:
        tmp = tempfile.mkdtemp()
        self.addCleanup(subprocess.run, ['rm', '-rf', tmp])
        base, prod = os.path.join(tmp, 'env.base'), os.path.join(tmp, 'env.prod')
        node = os.path.join(tmp, 'node')
        with open(base, 'w') as f:
            f.write('PROJECT_NAME=demo\nGREY_PROJECTS=x\n')
        with open(prod, 'w') as f:
            f.write(f"REMOTE_MACHINE=local\nREMOTE_DIR={node}\nWORKER_TOKEN='s p'\nDATABASE_PASSWORD=db\n")
        supervisor: list[str] = []

        def build(goos: str, goarch: str, main: str, out: str) -> None:
            self.assertEqual(main, './cmd/worker')
            with open(out, 'w') as f:
                f.write('#!/bin/sh\n')

        real_run = deploy_remote.Machine.run

        def run(self_: deploy_remote.Machine, script: str, capture: bool = False) -> str:
            if 'launchctl' in script or 'systemctl' in script:
                supervisor.append(script)
                if 'print' in script or 'is-active' in script:
                    if not running:
                        raise subprocess.CalledProcessError(1, 'status')
                    return ''
                script = script.split('mkdir -p "$HOME')[0]  # moves only, no supervisor
            return real_run(self_, script, capture)

        patches = [
            mock.patch.object(deploy_remote, 'BASE_ENV_FILE', base),
            mock.patch.object(deploy_remote, 'PROD_ENV_FILE', prod),
            mock.patch.object(deploy_remote, 'get_deploy_config', return_value=REMOTE),
            mock.patch.object(deploy_remote, 'check_go_format'),
            mock.patch.object(deploy_remote, 'read_version', return_value='1.2.3'),
            mock.patch.object(deploy_remote, 'build_binary', side_effect=build),
            mock.patch.object(deploy_remote, 'SETTLE_SECONDS', 0),
            mock.patch('time.sleep'),
            mock.patch.object(deploy_remote.Machine, 'run', run),
            # nothing of the server: no ssh, no proxy, no DNS
            mock.patch('scripts.commands.copy_to_remote', side_effect=AssertionError('the server was touched')),
            mock.patch('scripts.commands.ensure_balancer', side_effect=AssertionError('the server was touched')),
        ]
        for p in patches:
            p.start()
        self.addCleanup(mock.patch.stopall)
        deploy_remote.deploy_remote()
        return node, supervisor

    def test_local_run(self) -> None:
        node, supervisor = self.run_deploy(running=True)
        self.assertEqual(sorted(os.listdir(node)), ['app', 'env.sh', 'logs', 'service.new'])
        self.assertEqual(os.stat(os.path.join(node, 'env.sh')).st_mode & 0o777, 0o600)
        with open(os.path.join(node, 'env.sh')) as f:
            env = f.read()
        self.assertIn("export WORKER_TOKEN='s p'", env)
        self.assertIn('export PROJECT_VERSION=1.2.3', env)
        for absent in ('DATABASE_PASSWORD', 'REMOTE_MACHINE', 'GREY_PROJECTS', 'NODE_URL'):
            self.assertNotIn(absent, env)
        self.assertEqual(len(supervisor), 2)  # the restart, the status

    def test_not_running(self) -> None:
        with self.assertRaisesRegex(EnvConfigError, 'does not run'):
            self.run_deploy(running=False)


if __name__ == '__main__':
    unittest.main()
