"""The swarm ports closed to public addresses (scripts/shell_commands.CLOSE_SWARM_PORTS): the script
runs on a scratch root with fake nft, systemctl and apt-get.
Run from the project root: python3.15 -m unittest discover deploy/tests"""
import os
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# scripts.constants reads the project environment on import
os.environ.setdefault('PROJECT_NAME', 'demo')
os.environ.setdefault('PROJECT_DOMAIN', 'demo.example.com')

from scripts.shell_commands import (  # noqa: E402
    CLOSE_SWARM_PORTS, PRINT_COMMAND, get_init_balancer_script, get_init_swarm_script,
)


class SwarmFirewallTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = os.path.join(self.tmp.name, 'root')
        self.bin = os.path.join(self.tmp.name, 'bin')
        self.log = os.path.join(self.tmp.name, 'calls')
        os.makedirs(self.bin)
        self.tool('systemctl')
        self.tool('apt-get', '[ "$1" = install ] && cp "$BIN/nft.real" "$BIN/nft"; exit 0')
        self.tool('nft.real', 'exit "${NFT_EXIT:-0}"')

    def tool(self, name: str, body: str = 'exit 0') -> None:
        path = os.path.join(self.bin, name)
        with open(path, 'w') as f:
            f.write(f'#!/bin/sh\necho "{name.removesuffix(".real")} $*" >> "$LOG"\n{body}\n')
        os.chmod(path, 0o755)

    def run_script(self, nft_installed: bool = True, nft_exit: int = 0) -> subprocess.CompletedProcess:
        if nft_installed:
            os.link(os.path.join(self.bin, 'nft.real'), os.path.join(self.bin, 'nft'))
        env = {
            'PATH': f'{self.bin}:/usr/bin:/bin', 'LOG': self.log, 'BIN': self.bin,
            'DEPLOY_SERVER_ROOT': self.root, 'NFT_EXIT': str(nft_exit),
        }
        return subprocess.run(['bash', '-s'], input=PRINT_COMMAND + CLOSE_SWARM_PORTS, env=env,
                              encoding='utf8', capture_output=True)

    def calls(self) -> list[str]:
        with open(self.log) as f:
            return f.read().splitlines()

    def read(self, path: str) -> str:
        with open(os.path.join(self.root, path)) as f:
            return f.read()

    def test_rules_applied_and_enabled_at_boot(self) -> None:
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        rules = self.read('etc/deploy/swarm-firewall.nft')
        self.assertIn('tcp dport { 2377, 7946 } drop', rules)
        self.assertIn('udp dport { 4789, 7946 } drop', rules)
        self.assertIn('ip saddr { 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16 } accept', rules)
        # Replaced as a whole on every run, never the server's other rules
        self.assertTrue(rules.startswith('table inet deploy_swarm\ndelete table inet deploy_swarm\n'))
        self.assertNotIn('flush ruleset', rules)
        unit = self.read('etc/systemd/system/deploy-swarm-firewall.service')
        self.assertIn('ExecStart=/usr/sbin/nft -f /etc/deploy/swarm-firewall.nft', unit)
        self.assertEqual(self.calls(), [
            f'nft -f {self.root}/etc/deploy/swarm-firewall.nft',
            'systemctl daemon-reload',
            'systemctl enable --quiet deploy-swarm-firewall.service',
        ])

    def test_nftables_installed_when_missing(self) -> None:
        self.run_script(nft_installed=False)
        self.assertEqual(self.calls()[:2], ['apt-get install -y nftables', f'nft -f {self.root}/etc/deploy/swarm-firewall.nft'])

    def test_rules_refused_not_enabled(self) -> None:
        result = self.run_script(nft_exit=1)
        self.assertIn('Swarm firewall rules not applied', result.stderr)
        self.assertNotIn('systemctl enable --quiet deploy-swarm-firewall.service', self.calls())

    def test_part_of_swarm_init(self) -> None:
        self.assertIn(CLOSE_SWARM_PORTS, get_init_swarm_script())
        self.assertIn(CLOSE_SWARM_PORTS, get_init_balancer_script())


if __name__ == '__main__':
    unittest.main()
