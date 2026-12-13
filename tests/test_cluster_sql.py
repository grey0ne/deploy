"""`pc sqlprod` / `pc dbconnections`: read-only SQL as the cluster admin.

Checked against the production cluster by hand (writes refused, errors exit 3); these tests cover
the arguments and the secret handling. Run from the project root: python3.15 -m unittest discover deploy/tests
"""
import os
import subprocess
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# scripts.constants reads the project environment on import
os.environ.setdefault('PROJECT_NAME', 'demo')
os.environ.setdefault('PROJECT_DOMAIN', 'demo.example.com')

from scripts import cluster_sql  # noqa: E402
from scripts.errors import UsageError  # noqa: E402

CONNECTION = {'host': 'db.example.com', 'port': 25060, 'user': 'doadmin', 'password': 'admin-pw',
              'database': 'defaultdb', 'cluster_id': 'c1'}


class ArgsTest(unittest.TestCase):
    def test_parse(self) -> None:
        self.assertEqual(cluster_sql.parse_args([]), (None, False, None))
        self.assertEqual(cluster_sql.parse_args(['SELECT 1']), (None, False, 'SELECT 1'))
        self.assertEqual(cluster_sql.parse_args(['--db', 'money', '--csv', 'SELECT', '1']), ('money', True, 'SELECT 1'))
        self.assertEqual(cluster_sql.parse_args(['--db=money']), ('money', False, None))

    def test_errors(self) -> None:
        with self.assertRaises(UsageError):
            cluster_sql.parse_args(['--db'])
        with self.assertRaises(UsageError):
            cluster_sql.parse_args(['--help'])
        with self.assertRaises(UsageError):
            cluster_sql.dbconnections(['SELECT 1'])


class RunTest(unittest.TestCase):
    def run_sql(self, **kwargs) -> mock.Mock:
        with mock.patch.object(cluster_sql.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)) as run, \
                mock.patch.dict(os.environ, {'DATABASE_NAME': 'demo'}):
            self.assertEqual(cluster_sql.run_sql('SELECT 1;', ssh_target='root@1.1.1.1', connection=CONNECTION, **kwargs), 0)
        return run

    def test_read_only_and_password_on_stdin(self) -> None:
        run = self.run_sql()
        argv = run.call_args.args[0]
        stdin = run.call_args.kwargs['input']
        self.assertNotIn('admin-pw', ' '.join(argv))
        self.assertEqual(stdin, 'admin-pw\nSELECT 1;\n')
        remote = argv[-1]
        self.assertIn('default_transaction_read_only=on', remote)
        self.assertIn('statement_timeout=', remote)
        self.assertIn('ON_ERROR_STOP=1', remote)
        self.assertIn('-U doadmin -d demo', remote)
        self.assertNotIn('--csv', remote)

    def test_database_and_csv(self) -> None:
        remote = self.run_sql(database='money', csv=True).call_args.args[0][-1]
        self.assertIn('-d money', remote)
        self.assertIn('--csv', remote)


if __name__ == '__main__':
    unittest.main()
