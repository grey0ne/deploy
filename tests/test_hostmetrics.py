"""hostmetrics: the shared metrics of the server and its containers, rolled out like the balancer.

Run from the project root: python3.15 -m unittest discover deploy/tests
"""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault('PROJECT_NAME', 'demo')
os.environ.setdefault('PROJECT_DOMAIN', 'demo.example.com')

from scripts import hostmetrics  # noqa: E402
from scripts.compose.services import PROD_LOGGING  # noqa: E402

V = hostmetrics.HOSTMETRICS_VERSION


def bumped(delta: int) -> str:
    parts = [int(p) for p in V.split('.')]
    parts[-1] += delta
    if parts[-1] < 0:
        parts[-2], parts[-1] = parts[-2] - 1, 9
    return '.'.join(str(p) for p in parts)


class ComposeTest(unittest.TestCase):
    def test_prod(self) -> None:
        compose = hostmetrics.build_prod_compose()
        service = compose['services']['hostmetrics']
        self.assertTrue(service['image'].endswith(f'/deploy-hostmetrics:{V}'))
        self.assertEqual(service['deploy'], {'mode': 'global'})
        self.assertEqual(service['networks'], ['prodnet'])
        self.assertEqual(service['logging'], PROD_LOGGING)
        self.assertNotIn('ports', service)
        mounts = {m['source']: m for m in service['volumes']}
        self.assertEqual(set(mounts), {'/proc', '/sys', '/', '/var/lib/docker/containers'})
        self.assertTrue(all(m['read_only'] for m in mounts.values()))
        self.assertEqual(mounts['/']['bind'], {'propagation': 'rslave'})
        self.assertNotIn('/var/run/docker.sock', mounts)  # never the Docker socket


class EnsureTest(unittest.TestCase):
    def ensure(self, deployed: str | None) -> mock.Mock:
        swarm = mock.Mock()
        with mock.patch.object(hostmetrics, 'deployed_image', return_value=deployed), \
                mock.patch('scripts.commands.update_swarm', swarm), \
                mock.patch('scripts.commands.copy_to_remote'), \
                mock.patch('scripts.helpers.run_remote_commands'), \
                mock.patch.object(hostmetrics, 'print_status'):
            hostmetrics.ensure()
        return swarm

    def test_started_when_missing_or_older(self) -> None:
        image = hostmetrics.prod_image()
        for deployed in (None, image.rsplit(':', 1)[0] + ':' + bumped(-1)):
            with self.subTest(deployed=deployed):
                swarm = self.ensure(deployed)
                swarm.assert_called_once()
                self.assertEqual(swarm.call_args.args[:2], ('/app/hostmetrics/compose.yml', 'hostmetrics'))

    def test_kept_when_same_or_newer(self) -> None:
        image = hostmetrics.prod_image()
        for deployed in (image, image.rsplit(':', 1)[0] + ':' + bumped(1)):
            with self.subTest(deployed=deployed):
                self.ensure(deployed).assert_not_called()


if __name__ == '__main__':
    unittest.main()
