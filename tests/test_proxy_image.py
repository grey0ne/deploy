"""The balancer image is built and pushed only when its sources changed (scripts/proxy_image.py).

Run from the project root: python3.15 -m unittest discover deploy/tests
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# scripts.constants reads the environment on import
os.environ.setdefault('PROJECT_NAME', 'demo')
os.environ.setdefault('PROJECT_DOMAIN', 'demo.example.com')

from scripts import commands, deploy_production, proxy_image  # noqa: E402
from scripts.deploy_config import DeployConfig  # noqa: E402
from scripts.errors import EnvConfigError  # noqa: E402
from scripts.nextjs_image import FINGERPRINT_LABEL  # noqa: E402

IMAGE = 'ghcr.io/acme/deploy-proxy:1.0.0'


def write(directory: str, name: str, text: str) -> None:
    with open(os.path.join(directory, name), 'w', encoding='utf-8') as f:
        f.write(text)


class FingerprintTest(unittest.TestCase):
    def test_changes_only_with_build_inputs(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            for name in ('Dockerfile', 'go.mod', 'go.sum', 'main.go', 'README.md', 'notes.txt'):
                write(d, name, name)
            first = proxy_image.source_fingerprint(d)
            self.assertEqual(proxy_image.build_files(d), ['Dockerfile', 'go.mod', 'go.sum', 'main.go'])
            write(d, 'README.md', 'docs changed')
            write(d, 'notes.txt', 'not built')
            self.assertEqual(proxy_image.source_fingerprint(d), first)
            for name, text in (('main.go', 'code changed'), ('server.go', 'new file'), ('Dockerfile', 'FROM x')):
                write(d, name, text)
                changed = proxy_image.source_fingerprint(d)
                self.assertNotEqual(changed, first, name)
                first = changed

    def test_real_proxy_dir(self) -> None:
        # The Dockerfile copies *.go (tests included: it runs go test), not the docs
        files = proxy_image.build_files(commands.PROXY_DIR)
        self.assertEqual(files[:3], ['Dockerfile', 'go.mod', 'go.sum'])
        self.assertIn('main.go', files)
        self.assertIn('proxy_test.go', files)
        self.assertNotIn('README.md', files)


class RemoteLabelsTest(unittest.TestCase):
    def inspect(self, returncode: int, stdout: str = '', stderr: str = ''):
        result = subprocess.CompletedProcess([], returncode, stdout, stderr)
        return mock.patch.object(proxy_image.subprocess, 'run', return_value=result)

    def test_single_platform(self) -> None:
        config = {'architecture': 'amd64', 'config': {'Labels': {FINGERPRINT_LABEL: 'abc'}}}
        with self.inspect(0, json.dumps(config)):
            self.assertEqual(proxy_image.remote_labels(IMAGE), ('found', {FINGERPRINT_LABEL: 'abc'}))

    def test_per_platform_and_unlabeled(self) -> None:
        configs = {'linux/amd64': {'config': {'Labels': {FINGERPRINT_LABEL: 'x'}}}, 'linux/arm64': {'config': {}}}
        with self.inspect(0, json.dumps(configs)):
            self.assertEqual(proxy_image.remote_labels(IMAGE), ('found', {FINGERPRINT_LABEL: 'x'}))
        with self.inspect(0, json.dumps({'config': {'Entrypoint': ['/proxy']}})):
            self.assertEqual(proxy_image.remote_labels(IMAGE), ('found', {}))

    def test_missing_and_errors(self) -> None:
        with self.inspect(1, stderr='ERROR: ghcr.io/acme/deploy-proxy:1.0.0: not found'):
            self.assertEqual(proxy_image.remote_labels(IMAGE), ('missing', {}))
        with self.inspect(1, stderr='unauthorized: authentication required'):
            self.assertEqual(proxy_image.remote_labels(IMAGE), ('unknown', {}))
        with self.inspect(0, 'not json'):
            self.assertEqual(proxy_image.remote_labels(IMAGE), ('unknown', {}))


class PlanTest(unittest.TestCase):
    def test_unchanged_is_not_published(self) -> None:
        plan = proxy_image.plan(IMAGE, 'fp', 'found', {FINGERPRINT_LABEL: 'fp'})
        self.assertFalse(plan.publish)

    def test_published_when_missing_unlabeled_or_unknown(self) -> None:
        for state, labels in (('missing', {}), ('found', {}), ('unknown', {})):
            with self.subTest(state=state):
                self.assertTrue(proxy_image.plan(IMAGE, 'fp', state, labels).publish)

    def test_changed_sources_without_version_bump(self) -> None:
        with self.assertRaisesRegex(EnvConfigError, 'bump PROXY_VERSION'):
            proxy_image.plan(IMAGE, 'new', 'found', {FINGERPRINT_LABEL: 'old'})


class BuildAndPushTest(unittest.TestCase):
    def setUp(self) -> None:
        self.run_command = mock.patch.object(commands, 'run_command').start()
        self.build_image = mock.patch.object(commands, 'build_image').start()
        self.addCleanup(mock.patch.stopall)

    def test_unchanged_does_nothing(self) -> None:
        plan = proxy_image.ProxyPlan(IMAGE, 'fp', False, 'unchanged')
        commands.build_proxy_image(plan)
        commands.push_proxy_image(plan)
        self.build_image.assert_not_called()
        self.run_command.assert_not_called()

    def test_changed_builds_with_label_and_pushes(self) -> None:
        plan = proxy_image.ProxyPlan(IMAGE, 'fp', True, 'missing')
        with mock.patch.object(proxy_image, 'image_labels', return_value={}):
            commands.build_proxy_image(plan)
        self.assertEqual(self.build_image.call_args.kwargs['extra_args'], ['--label', f'{FINGERPRINT_LABEL}=fp'])
        self.assertEqual(self.build_image.call_args.kwargs['image'], IMAGE)
        commands.push_proxy_image(plan)
        self.run_command.assert_called_once_with(f'docker push {IMAGE}')

    def test_local_image_with_the_fingerprint_is_reused(self) -> None:
        plan = proxy_image.ProxyPlan(IMAGE, 'fp', True, 'missing')
        with mock.patch.object(proxy_image, 'image_labels', return_value={FINGERPRINT_LABEL: 'fp'}):
            commands.build_proxy_image(plan)
        self.build_image.assert_not_called()


class DeployOrderTest(unittest.TestCase):
    """deploy_production() itself, with a fixed config: never the project's deploy.json, never a
    step that reads or writes the project (gofmt of its sources, its env files: BUS_TOKEN)."""

    def setUp(self) -> None:
        patcher = mock.patch.object(deploy_production, 'get_deploy_config', return_value=DeployConfig())
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_plan_before_version_bump(self) -> None:
        calls: list[str] = []
        plan = proxy_image.ProxyPlan(IMAGE, 'fp', False, 'unchanged')

        def record(name, result=None):
            return lambda *args, **kwargs: calls.append(name) or result

        patches = {
            'check_registry_config': record('check'),
            'login_registry': record('login'),
            'plan_proxy_image': record('plan', plan),
            'update_version': record('bump', '1.2'),
            'build_images': record('build'),
            'upload_images': record('upload'),
        }
        hostmetrics = mock.Mock(
            plan_image=record('plan hostmetrics', plan), build_image=record('build hostmetrics'),
            push_image=record('push hostmetrics'),
        )
        with mock.patch.multiple(deploy_production, **patches, hostmetrics=hostmetrics, ensure_secret_key=mock.Mock()), \
                mock.patch.object(deploy_production, 'release_version', side_effect=RuntimeError('stop')):
            with self.assertRaises(RuntimeError):
                deploy_production.deploy_production()
        self.assertEqual(calls, ['check', 'login', 'plan', 'plan hostmetrics', 'bump', 'build', 'build hostmetrics',
                                 'upload', 'push hostmetrics'])

    def test_mismatch_stops_before_the_bump(self) -> None:
        bump = mock.Mock()
        with mock.patch.multiple(
            deploy_production,
            check_registry_config=mock.Mock(), login_registry=mock.Mock(),
            plan_proxy_image=mock.Mock(side_effect=EnvConfigError('bump PROXY_VERSION')), update_version=bump,
            ensure_secret_key=mock.Mock(),
        ):
            with self.assertRaises(EnvConfigError):
                deploy_production.deploy_production()
        bump.assert_not_called()


if __name__ == '__main__':
    unittest.main()
