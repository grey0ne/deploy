"""deploy.json "remote" and `pc deployremote`: a program of the project (a CI worker) installed on
a machine outside the server, with its own environment/env.remote and nothing of env.prod.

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
                      remote=RemoteConfig(enabled=True, main='./cmd/worker'))


class ConfigTest(unittest.TestCase):
    def test_parse(self) -> None:
        self.assertFalse(_parse_remote({}).enabled)
        r = _parse_remote({'remote': {'main': './cmd/worker'}})
        self.assertEqual((r.enabled, r.main), (True, './cmd/worker'))
        for bad in ({'main': '../x'}, {}, {'main': './cmd/w', 'other': 1}):
            with self.assertRaises(DeployConfigError, msg=bad):
                _parse_remote({'remote': bad})
        r = _parse_remote({'remote': {'main': './cmd/worker', 'title': 'Grey CI Worker', 'icon': 'img/w.svg'}})
        self.assertEqual((r.title, r.icon), ('Grey CI Worker', 'img/w.svg'))
        for bad in ({'title': 'a/b'}, {'title': '.hidden'}, {'title': "it's"}, {'title': 'x' * 65}, {'title': 'x '},
                    {'icon': '../x.svg'}, {'icon': '/x.png'}, {'icon': 'x.jpg'}):
            with self.assertRaises(DeployConfigError, msg=bad):
                _parse_remote({'remote': {'main': './cmd/w', **bad}})
        self.assertEqual(deploy_remote.title_of(RemoteConfig(enabled=True, main='./cmd/w')), project_env.project_name)
        with self.assertRaisesRegex(DeployConfigError, 'env.remote'):
            _parse_remote({'remote': {'main': './cmd/w', 'env': ['WORKER_']}})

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
        self.assertEqual(deploy_remote.remote_dir({}, 'personal'), f'~/grey/{project_env.project_name}-personal')
        self.assertEqual(deploy_remote.service_label('demo', 'personal'), 'one.grey.demo.personal')
        self.assertEqual(deploy_remote.title_of(RemoteConfig(enabled=True, main='./x', title='Node'), 'personal'), 'Node (personal)')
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
    def test_environment_is_env_remote(self) -> None:
        base = {'PROJECT_NAME': 'demo', 'PROJECT_DOMAIN': 'd.example.com', 'GREY_PROJECTS': 'no'}
        remote = {'WORKER_TOKEN': 't', 'WORKER_URL': 'u', 'DEPLOY_TIMEOUT': '1h', 'REMOTE_MACHINE': 'local',
                  'REMOTE_DIR': '~/x'}
        env = deploy_remote.service_environment(base, remote, '0.1.2')
        self.assertEqual(sorted(env), ['DEPLOY_TIMEOUT', 'PATH', 'PROJECT_DOMAIN', 'PROJECT_NAME', 'PROJECT_VERSION',
                                       'WORKER_TOKEN', 'WORKER_URL'])
        self.assertEqual(deploy_remote.service_environment(base, {'PATH': '/x'}, '1')['PATH'], '/x')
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
        plist = plistlib.loads(deploy_remote.launchd_plist('one.grey.demo', '/Users/ci/grey/demo', 'Demo Worker'))
        self.assertEqual(plist['Label'], 'one.grey.demo')
        # macOS names the background item after this file and its bundle, not "sh"
        self.assertEqual(plist['ProgramArguments'],
                         ['/Users/ci/grey/demo/Demo Worker.app/Contents/Resources/Demo Worker'])
        self.assertEqual(plist['AssociatedBundleIdentifiers'], ['one.grey.demo'])
        # the process is the bundle's executable: Activity Monitor shows its title and icon
        self.assertEqual(deploy_remote.launcher_script('/Users/ci/grey/demo', 'Demo Worker').splitlines()[-1],
                         "cd /Users/ci/grey/demo && . ./env.sh && exec './Demo Worker.app/Contents/MacOS/Demo Worker'")
        self.assertEqual(deploy_remote.start_command('/home/ci/grey/demo'), 'cd /home/ci/grey/demo && . ./env.sh && exec ./app')
        info = plistlib.loads(deploy_remote.info_plist('one.grey.demo', 'Demo Worker', '1.2.3', icon=True))
        self.assertEqual((info['CFBundleIdentifier'], info['CFBundleName'], info['CFBundleExecutable'], info['CFBundleIconFile']),
                         ('one.grey.demo', 'Demo Worker', 'Demo Worker', 'icon'))
        self.assertTrue(info['LSUIElement'])
        self.assertNotIn('CFBundleIconFile', plistlib.loads(deploy_remote.info_plist('l', 't', '1', icon=False)))
        self.assertTrue(plist['KeepAlive'])
        self.assertEqual(plist['StandardOutPath'], '/Users/ci/grey/demo/logs/app.log')
        self.assertNotIn('EnvironmentVariables', plist)  # the secrets stay in env.sh

    def test_systemd(self) -> None:
        unit = deploy_remote.systemd_unit('Demo Worker', '/home/ci/grey/demo')
        self.assertIn('Description=Demo Worker', unit)
        self.assertIn("ExecStart=/bin/sh -c 'cd /home/ci/grey/demo && . ./env.sh && exec ./app'", unit)
        self.assertIn('Restart=always', unit)
        self.assertIn('TimeoutStopSec=30', unit)

    def test_restart_and_status(self) -> None:
        mac = deploy_remote.restart_script('darwin', 'one.grey.demo', '/d', '/d/service.new')
        self.assertIn('launchctl bootout "gui/$(id -u)/one.grey.demo"', mac)
        self.assertIn('launchctl bootstrap', mac)
        # launchd may still be removing the booted-out agent: bootstrap is retried
        self.assertIn('launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/one.grey.demo.plist" && exit 0', mac)
        linux = deploy_remote.restart_script('linux', 'one.grey.demo', '/d', '/d/service.new')
        self.assertIn('systemctl --user restart one.grey.demo.service', linux)
        self.assertIn('launchctl print', deploy_remote.status_script('darwin', 'one.grey.demo'))
        self.assertIn('is-active', deploy_remote.status_script('linux', 'one.grey.demo'))


class DeployTest(unittest.TestCase):
    """The whole run on this computer as the machine: the supervisor mocked; nothing of the server."""

    def run_deploy(self, running: bool, remote: RemoteConfig = REMOTE.remote,
                   files: dict[str, str] | None = None, instance: str = '') -> tuple[str, list[str]]:
        tmp = tempfile.mkdtemp()
        for name, content in (files or {}).items():
            with open(os.path.join(tmp, name), 'w') as f:
                f.write(content)
        self.addCleanup(subprocess.run, ['rm', '-rf', tmp])
        base, remote_env = os.path.join(tmp, 'env.base'), os.path.join(tmp, 'env.remote')
        node = os.path.join(tmp, 'node')
        with open(base, 'w') as f:
            f.write('PROJECT_NAME=demo\nGREY_PROJECTS=x\n')
        with open(remote_env + (f'.{instance}' if instance else ''), 'w') as f:
            f.write(f"REMOTE_MACHINE=local\nREMOTE_DIR={node}\nWORKER_TOKEN='s p'\n")
        supervisor: list[str] = []

        def build(goos: str, goarch: str, main: str, out: str) -> None:
            self.assertEqual(main, './cmd/worker')
            with open(out, 'w') as f:
                f.write('#!/bin/sh\n')

        real_run = deploy_remote.Machine.run

        def run(self_: deploy_remote.Machine, script: str, capture: bool = False) -> str:
            if 'launchctl' in script or 'systemctl' in script:
                supervisor.append(script)
                if 'state = running' in script or 'is-active' in script:  # the status, not the restart's wait
                    if not running:
                        raise subprocess.CalledProcessError(1, 'status')
                    return ''
                script = script.split('mkdir -p "$HOME')[0]  # moves only, no supervisor
            return real_run(self_, script, capture)

        patches = [
            mock.patch.object(deploy_remote, 'BASE_ENV_FILE', base),
            mock.patch.object(deploy_remote, 'REMOTE_ENV_FILE', remote_env),
            mock.patch.dict(os.environ),  # deploy_remote loads the program's environment
            mock.patch('scripts.env_files.PROD_ENV_FILE', os.path.join(tmp, 'absent')),
            mock.patch.object(deploy_remote, 'get_deploy_config', return_value=DeployConfig(remote=remote)),
            mock.patch.object(deploy_remote, 'PROJECT_DIR', tmp),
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
        deploy_remote.deploy_remote([instance] if instance else [])
        return node, supervisor

    def test_local_run(self) -> None:
        node, supervisor = self.run_deploy(running=True)
        mac = os.uname().sysname == 'Darwin'
        self.assertEqual(sorted(os.listdir(node)), ['app'] + (['demo.app'] if mac else []) + ['env.sh', 'logs', 'service.new'])
        self.assertEqual(os.stat(os.path.join(node, 'env.sh')).st_mode & 0o777, 0o600)
        with open(os.path.join(node, 'env.sh')) as f:
            env = f.read()
        self.assertIn("export WORKER_TOKEN='s p'", env)
        self.assertIn('export PROJECT_VERSION=1.2.3', env)
        self.assertIn('export PROJECT_NAME=demo', env)
        for absent in ('REMOTE_MACHINE', 'REMOTE_DIR', 'GREY_PROJECTS', 'NODE_URL'):
            self.assertNotIn(absent, env)
        self.assertEqual(len(supervisor), 2)  # the restart, the status

    @unittest.skipUnless(os.uname().sysname == 'Darwin', 'the app bundle is made on macOS (sips, iconutil)')
    def test_bundle_with_title_and_icon(self) -> None:
        remote = RemoteConfig(enabled=True, main='./cmd/worker', title='Demo Worker', icon='icon.svg')
        node, _ = self.run_deploy(running=True, remote=remote, files={
            'icon.svg': '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 8 8"><rect width="8" height="8" fill="#26d"/></svg>',
        })
        bundle = os.path.join(node, 'Demo Worker.app', 'Contents')
        self.assertEqual(sorted(os.listdir(node)), ['Demo Worker.app', 'app', 'env.sh', 'logs', 'service.new'])
        launcher = os.path.join(bundle, 'Resources', 'Demo Worker')
        self.assertTrue(os.access(launcher, os.X_OK))
        # the program itself, a copy of app: the process is named after the title
        program = os.path.join(bundle, 'MacOS', 'Demo Worker')
        with open(program) as f, open(os.path.join(node, 'app')) as g:
            self.assertEqual(f.read(), g.read())
        self.assertTrue(os.access(program, os.X_OK))
        # the icon of the launcher file itself: Login Items shows it
        self.assertIn('com.apple.ResourceFork', subprocess.run(['xattr', launcher], capture_output=True, text=True).stdout)
        self.assertEqual(sorted(os.listdir(os.path.join(bundle, 'Resources'))), ['Demo Worker', 'icon.icns'])
        with open(os.path.join(bundle, 'Info.plist'), 'rb') as f:
            self.assertEqual(plistlib.load(f)['CFBundleExecutable'], 'Demo Worker')

    def test_missing_icon(self) -> None:
        remote = RemoteConfig(enabled=True, main='./cmd/worker', icon='absent.svg')
        with self.assertRaisesRegex(EnvConfigError, 'absent.svg'):
            self.run_deploy(running=True, remote=remote)

    def test_named_installation(self) -> None:
        # pc deployremote personal: env.remote.personal, its own service and title
        node, supervisor = self.run_deploy(running=True, instance='personal')
        self.assertIn('one.grey.demo.personal', supervisor[0])
        with open(os.path.join(node, 'env.sh')) as f:
            self.assertIn("export WORKER_TOKEN='s p'", f.read())
        if os.uname().sysname == 'Darwin':
            self.assertIn('demo (personal).app', os.listdir(node))

    def test_named_installation_needs_its_file(self) -> None:
        with mock.patch.object(deploy_remote, 'REMOTE_ENV_FILE', '/nonexistent/env.remote'):
            with self.assertRaisesRegex(EnvConfigError, 'env.remote.other is required'):
                deploy_remote.deploy_remote(['other'])
        with self.assertRaisesRegex(EnvConfigError, 'lower-case'):
            deploy_remote.deploy_remote(['Bad Name'])
        with self.assertRaisesRegex(EnvConfigError, 'usage'):
            deploy_remote.deploy_remote(['a', 'b'])

    def test_not_running(self) -> None:
        with self.assertRaisesRegex(EnvConfigError, 'does not run'):
            self.run_deploy(running=False)


if __name__ == '__main__':
    unittest.main()
