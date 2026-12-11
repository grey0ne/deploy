"""Project commands from custom_scripts/. Run from the project root: python3.15 -m unittest discover deploy/tests"""
import contextlib
import io
import os
import stat
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault('PROJECT_NAME', 'demo')
os.environ.setdefault('PROJECT_DOMAIN', 'demo.example.com')

from scripts import cli, custom_scripts  # noqa: E402
from scripts.errors import UsageError  # noqa: E402


class CustomScriptsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.mkdtemp()
        patcher = mock.patch.object(custom_scripts, 'CUSTOM_SCRIPTS_DIR', self.dir)
        patcher.start()
        self.addCleanup(patcher.stop)
        # discover/find take the directory as a default argument: patch their defaults too.
        for fn in (custom_scripts.discover, custom_scripts.find):
            original = fn.__defaults__
            fn.__defaults__ = (self.dir,)
            self.addCleanup(setattr, fn, '__defaults__', original)

    def write(self, name: str, text: str, executable: bool = False) -> str:
        path = os.path.join(self.dir, name)
        with open(path, 'w', encoding='utf-8') as handle:
            handle.write(text)
        if executable:
            os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)
        return path

    def test_discovery_and_metadata(self) -> None:
        self.write('protocol.py', '"""x"""\n# dc-description: Track the protocol\n# dc-env: dev\nprint(1)\n')
        self.write('backup.sh', '#!/bin/bash\n# dc-description: Back up\n')
        self.write('tool', '#!/bin/sh\n// dc-description: A tool\n', executable=True)
        self.write('_helper.py', '')
        self.write('.hidden', '')
        os.mkdir(os.path.join(self.dir, 'lib'))
        scripts = {s.name: s for s in custom_scripts.discover()}
        self.assertEqual(sorted(scripts), ['backup', 'protocol', 'tool'])
        self.assertEqual(scripts['protocol'].description, 'Track the protocol')
        self.assertEqual(scripts['protocol'].env, 'dev')
        self.assertIsNone(scripts['backup'].env)
        self.assertEqual(scripts['protocol'].argv()[0], sys.executable)
        self.assertEqual(scripts['backup'].argv()[0], 'bash')
        self.assertEqual(scripts['tool'].argv(), [scripts['tool'].path])
        for s in scripts.values():
            self.assertEqual(s.problem, '')

    def test_problems(self) -> None:
        self.write('Bad.py', '')
        self.write('env.py', '# dc-env: staging\n')
        self.write('plain', 'not executable\n')
        self.write('twice.py', '')
        self.write('twice.sh', '')
        problems = {s.name: s.problem for s in custom_scripts.discover()}
        self.assertIn('name', problems['Bad'])
        self.assertIn('dc-env', problems['env'])
        self.assertIn('not executable', problems['plain'])
        self.assertIn('same name', problems['twice'])
        with self.assertRaises(UsageError):
            custom_scripts.run(['env'])
        with self.assertRaises(UsageError):
            custom_scripts.run(['missing'])

    def test_runs_from_project_root_with_args_and_exit_code(self) -> None:
        out = os.path.join(self.dir, 'out.txt')
        self.write('echo.py', f'import os, sys\nopen({out!r}, "w").write(os.getcwd() + "|" + " ".join(sys.argv[1:]))\nsys.exit(3)\n')
        code = cli.main(['echo', 'a', 'b c'])
        self.assertEqual(code, 3)
        with open(out, encoding='utf-8') as handle:
            cwd, args = handle.read().split('|')
        self.assertEqual(os.path.realpath(cwd), os.path.realpath(custom_scripts.PROJECT_DIR))
        self.assertEqual(args, 'a b c')

    def test_builtin_commands_win_and_help_lists_scripts(self) -> None:
        self.write('up.py', '# dc-description: Shadow\n')
        self.write('protocol.py', '# dc-description: Track the protocol\n')
        self.assertIsNone(cli.custom_command('nothing'))
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            cli.print_help()
        text = buffer.getvalue()
        self.assertIn('Project (custom_scripts/):', text)
        self.assertIn('protocol', text)
        self.assertIn('is a command of this module', text)

    def test_env_is_loaded_before_the_run(self) -> None:
        self.write('withenv.py', '# dc-env: dev\n')
        with mock.patch.object(cli, 'load_environment') as load, \
                mock.patch('scripts.deploy_config.get_deploy_config'), \
                mock.patch.object(custom_scripts.subprocess, 'run') as run:
            self.assertEqual(cli.main(['withenv', 'x']), 0)
        load.assert_called_once_with('dev')
        self.assertEqual(run.call_args.args[0][-1], 'x')


if __name__ == '__main__':
    unittest.main()
