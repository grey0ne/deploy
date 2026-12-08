"""The log settings of the production server (scripts/server_logs.py): the server script runs on a
scratch root with fake systemctl, logrotate, dockerd and apt-get.
Run from the project root: python3.15 -m unittest discover deploy/tests"""
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from scripts.server_logs import server_script  # noqa: E402

LOGROTATE_BTMP = '/var/log/btmp {\n    missingok\n    monthly\n    create 0660 root utmp\n    rotate 1\n}\n'


class ServerLogsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = os.path.join(self.tmp.name, 'root')
        self.bin = os.path.join(self.tmp.name, 'bin')
        self.log = os.path.join(self.tmp.name, 'calls')
        os.makedirs(self.bin)
        self.tool('systemctl')
        self.tool('dockerd', 'case "$*" in *--validate*) grep -q \'"max-size"\' "$3" ;; esac')
        # apt-get "installs" logrotate with its btmp config
        with open(os.path.join(self.bin, 'btmp.conf'), 'w') as f:
            f.write(LOGROTATE_BTMP)
        self.tool('apt-get', '[ "$1" = install ] && { mkdir -p "$ROOT/etc/logrotate.d"; '
                             'cp "$BIN/btmp.conf" "$ROOT/etc/logrotate.d/btmp"; '
                             'cp "$BIN/logrotate.real" "$BIN/logrotate"; }; exit 0')
        self.tool('logrotate.real', 'exit 0')

    def tool(self, name: str, body: str = 'exit 0') -> None:
        path = os.path.join(self.bin, name)
        with open(path, 'w') as f:
            f.write(f'#!/bin/sh\necho "{name} $*" >> "$LOG"\n{body}\n')
        os.chmod(path, os.stat(path).st_mode | stat.S_IEXEC)

    def run_script(self) -> list[str]:
        env = {'PATH': f'{self.bin}:/usr/bin:/bin', 'LOG': self.log, 'ROOT': self.root, 'BIN': self.bin,
               'DEPLOY_SERVER_ROOT': self.root}
        result = subprocess.run([sys.executable, '-'], input=server_script(), text=True, capture_output=True, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.splitlines()

    def read(self, path: str) -> str:
        with open(self.root + path) as f:
            return f.read()

    def calls(self) -> list[str]:
        if not os.path.exists(self.log):
            return []
        with open(self.log) as f:
            return f.read().splitlines()

    def test_first_run_sets_up_and_second_changes_nothing(self) -> None:
        os.makedirs(self.root + '/etc/docker')
        with open(self.root + '/etc/docker/daemon.json', 'w') as f:
            json.dump({'live-restore': True, 'log-opts': {'max-size': '10m'}}, f)
        changes = self.run_script()
        self.assertEqual(self.read('/etc/systemd/journald.conf.d/90-deploy.conf'), '[Journal]\nSystemMaxUse=500M\n')
        self.assertIn('    maxsize 100M\n', self.read('/etc/logrotate.d/btmp'))
        daemon = json.loads(self.read('/etc/docker/daemon.json'))
        # Merged: the existing settings and an explicit max-size stay.
        self.assertEqual(daemon, {'live-restore': True, 'log-driver': 'json-file', 'log-opts': {'max-size': '10m', 'max-file': '3'}})
        self.assertIn('systemctl restart systemd-journald', self.calls())
        self.assertTrue(any(c.startswith('apt-get install') for c in self.calls()))
        self.assertEqual(len(changes), 4, changes)  # journald, logrotate installed, btmp, docker

        open(self.log, 'w').close()
        self.assertEqual(self.run_script(), ['already set up'])
        self.assertFalse([c for c in self.calls() if c.startswith(('systemctl', 'apt-get'))])

    def test_other_log_driver_untouched(self) -> None:
        os.makedirs(self.root + '/etc/docker')
        with open(self.root + '/etc/docker/daemon.json', 'w') as f:
            json.dump({'log-driver': 'journald'}, f)
        self.run_script()
        self.assertEqual(json.loads(self.read('/etc/docker/daemon.json')), {'log-driver': 'journald'})

    def test_without_docker(self) -> None:
        os.remove(os.path.join(self.bin, 'dockerd'))
        changes = self.run_script()
        self.assertFalse(os.path.exists(self.root + '/etc/docker/daemon.json'))
        self.assertTrue(any('not installed yet' in c for c in changes))


if __name__ == '__main__':
    unittest.main()
