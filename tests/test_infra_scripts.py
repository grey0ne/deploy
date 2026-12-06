"""infrascripts/*.sh of the project, run on the production server by initinfra and `dc infrascripts`.

Run from the project root: python3.15 -m unittest discover deploy/tests
"""
import os
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from scripts import infra_scripts  # noqa: E402
from scripts.infra_scripts import InfraScriptError  # noqa: E402


class FakeSSH:
    def __init__(self, fail_on: str = '') -> None:
        self.calls: list[tuple[list[str], str]] = []
        self.fail_on = fail_on

    def __call__(self, args: list[str], input: str, text: bool) -> subprocess.CompletedProcess:
        self.calls.append((args, input))
        return subprocess.CompletedProcess(args, 3 if self.fail_on and self.fail_on in input else 0)


class InfraScriptsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = os.path.join(self.tmp.name, 'infrascripts')
        os.mkdir(self.dir)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def write(self, name: str, content: str) -> None:
        with open(os.path.join(self.dir, name), 'w', encoding='utf-8') as f:
            f.write(content)

    def test_missing_directory_runs_nothing(self) -> None:
        ssh = FakeSSH()
        self.assertEqual(infra_scripts.run_infra_scripts('root@h', {}, os.path.join(self.tmp.name, 'none'), ssh), 0)
        self.assertEqual(ssh.calls, [])

    def test_runs_sh_files_in_name_order_with_env(self) -> None:
        self.write('20_second.sh', 'echo second\n')
        self.write('10_first.sh', 'echo first\n')
        self.write('README.md', 'not a script\n')
        os.mkdir(os.path.join(self.dir, 'sub.sh'))
        ssh = FakeSSH()
        count = infra_scripts.run_infra_scripts('root@1.2.3.4', {'PROJECT_NAME': 'demo', 'PROJECT_DOMAIN': "it's.example"},
                                                self.dir, ssh)
        self.assertEqual(count, 2)
        self.assertEqual([args for args, _ in ssh.calls], [['ssh', 'root@1.2.3.4', 'bash -s']] * 2)
        first = ssh.calls[0][1]
        self.assertTrue(first.endswith('echo first\n'))
        self.assertIn("export PROJECT_NAME=demo\n", first)
        self.assertIn("export PROJECT_DOMAIN='it'\"'\"'s.example'\n", first)
        self.assertTrue(ssh.calls[1][1].endswith('echo second\n'))

    def test_first_failure_stops(self) -> None:
        self.write('10_bad.sh', 'exit 3\n')
        self.write('20_never.sh', 'echo never\n')
        ssh = FakeSSH(fail_on='exit 3')
        with self.assertRaisesRegex(InfraScriptError, '10_bad.sh failed with exit code 3'):
            infra_scripts.run_infra_scripts('root@h', {}, self.dir, ssh)
        self.assertEqual(len(ssh.calls), 1)


if __name__ == '__main__':
    unittest.main()
