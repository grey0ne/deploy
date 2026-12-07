"""deploy.json database.connection_limit. Run from the project root: python3.15 -m unittest discover deploy/tests"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault('PROJECT_NAME', 'demo')
os.environ.setdefault('PROJECT_DOMAIN', 'demo.example.com')

from scripts.deploy_config import (  # noqa: E402
    DEFAULT_DATABASE_CONNECTION_LIMIT, DeployConfigError, _parse_database,
)


class DatabaseConfigTest(unittest.TestCase):
    def test_default(self) -> None:
        self.assertEqual(_parse_database({}), DEFAULT_DATABASE_CONNECTION_LIMIT)
        self.assertEqual(_parse_database({'database': {}}), DEFAULT_DATABASE_CONNECTION_LIMIT)

    def test_values(self) -> None:
        self.assertEqual(_parse_database({'database': {'connection_limit': 15}}), 15)
        self.assertEqual(_parse_database({'database': {'connection_limit': -1}}), -1)

    def test_invalid(self) -> None:
        for value in (0, -2, '10', 1.5, True, None):
            with self.subTest(value=value), self.assertRaises(DeployConfigError):
                _parse_database({'database': {'connection_limit': value}})
        with self.assertRaises(DeployConfigError):
            _parse_database({'database': 10})


if __name__ == '__main__':
    unittest.main()
