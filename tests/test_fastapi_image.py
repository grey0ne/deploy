"""FastAPI Dockerfiles: third-party dependencies in their own layer, before the sources.

Run from the project root: python3.15 -m unittest discover deploy/tests
"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# scripts.constants reads the environment on import
os.environ.setdefault('PROJECT_NAME', 'demo')
os.environ.setdefault('PROJECT_DOMAIN', 'demo.example.com')

from scripts.compose import fastapi_image  # noqa: E402
from scripts.deploy_config import FastapiConfig  # noqa: E402

SHARED = '''[project]
name = "demo_shared"
dependencies = ["pydantic>=2", "sentry-sdk>=3"]
'''
BACKEND = '''[project]
name = "demo-backend"
dependencies = ["Demo.Shared", "fastapi>=0.1", "pydantic>=2", "uvicorn[standard]>=0.5"]

[project.optional-dependencies]
dev = ["pytest>=9"]
'''


class FastapiImageTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = tempfile.mkdtemp()
        self.config = FastapiConfig(enabled=True, packages=('shared', 'backend'))
        self._write('shared', SHARED)
        self._write('backend', BACKEND)
        self.requirements = os.path.join(self.root, 'deploy', 'compose', 'generated', 'req.txt')

    def _write(self, package: str, pyproject: str) -> None:
        os.makedirs(os.path.join(self.root, package), exist_ok=True)
        with open(os.path.join(self.root, package, 'pyproject.toml'), 'w', encoding='utf-8') as f:
            f.write(pyproject)

    def test_requirements_skip_local_packages_and_duplicates(self) -> None:
        self.assertEqual(
            fastapi_image.third_party_requirements(self.config, dev=False, root=self.root),
            ['pydantic>=2', 'sentry-sdk>=3', 'fastapi>=0.1', 'uvicorn[standard]>=0.5'],
        )

    def test_dev_requirements_add_dev_extra(self) -> None:
        requirements = fastapi_image.third_party_requirements(self.config, dev=True, root=self.root)
        self.assertEqual(requirements[-1], 'pytest>=9')

    def test_dynamic_dependencies_fall_back(self) -> None:
        self._write('backend', '[project]\nname = "demo-backend"\ndynamic = ["dependencies"]\n')
        self.assertIsNone(fastapi_image.third_party_requirements(self.config, dev=False, root=self.root))

    def test_dependencies_layer_comes_before_sources(self) -> None:
        dockerfile = fastapi_image.render_dockerfile(
            self.config, dev=False, requirements_file=self.requirements, root=self.root,
        )
        lines = dockerfile.splitlines()
        install = next(i for i, line in enumerate(lines) if 'pip install -r /deps/requirements.txt' in line)
        first_source = lines.index('COPY shared /deps/shared')
        self.assertLess(install, first_source)
        self.assertIn('COPY deploy/compose/generated/req.txt /deps/requirements.txt', lines)
        self.assertIn('pip install --no-deps /deps/backend', dockerfile)
        self.assertIn('--mount=type=cache,target=/root/.cache/pip', lines[install])
        ignore = fastapi_image.render_dockerignore(self.config, self.requirements, root=self.root)
        self.assertIn('!deploy/compose/generated/req.txt', ignore.splitlines())

    def test_dev_installs_editable_without_deps(self) -> None:
        dockerfile = fastapi_image.render_dockerfile(
            self.config, dev=True, requirements_file=self.requirements, root=self.root,
        )
        self.assertIn('pip install --no-deps -e /deps/backend', dockerfile)

    def test_fallback_installs_packages_with_dependencies(self) -> None:
        dockerfile = fastapi_image.render_dockerfile(self.config, dev=True, root=self.root)
        self.assertNotIn('requirements.txt', dockerfile)
        self.assertIn('pip install -e "/deps/backend[dev]"', dockerfile)
        self.assertNotIn('--no-deps', dockerfile)


if __name__ == '__main__':
    unittest.main()
