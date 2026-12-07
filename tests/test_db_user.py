"""`dc dbuser` / initinfra: the project's own database user, granted in SQL as the cluster admin.

The SQL itself is checked against Postgres 16 by hand (a non-superuser CREATEROLE admin, like
DigitalOcean's doadmin); these tests cover the decisions and the secret handling around it.
Run from the project root: python3.15 -m unittest discover deploy/tests
"""
import base64
import os
import subprocess
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# scripts.constants reads the project environment on import
os.environ.setdefault('PROJECT_NAME', 'demo')
os.environ.setdefault('PROJECT_DOMAIN', 'demo.example.com')

from scripts import db_user  # noqa: E402
from scripts.db_user import DatabaseUserError  # noqa: E402

CONNECTION = {'host': 'db.example.com', 'port': 25060, 'user': 'doadmin', 'password': 'admin-pw', 'database': 'defaultdb'}


def completed(returncode: int = 0, stdout: str = '', stderr: str = '') -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


class ScramTest(unittest.TestCase):
    def test_verifier_format(self) -> None:
        verifier = db_user.scram_sha256('secret', salt=b'0123456789abcdef')
        prefix, keys = verifier.split('$', 1)[1].split('$')
        self.assertTrue(verifier.startswith('SCRAM-SHA-256$4096:'))
        self.assertEqual(prefix, '4096:' + base64.b64encode(b'0123456789abcdef').decode())
        stored, server = keys.split(':')
        self.assertEqual(len(base64.b64decode(stored)), 32)
        self.assertEqual(len(base64.b64decode(server)), 32)
        self.assertEqual(verifier, db_user.scram_sha256('secret', salt=b'0123456789abcdef'))
        self.assertNotEqual(verifier, db_user.scram_sha256('other', salt=b'0123456789abcdef'))

    def test_random_salt(self) -> None:
        self.assertNotEqual(db_user.scram_sha256('secret'), db_user.scram_sha256('secret'))


class SqlTest(unittest.TestCase):
    def test_password_only_as_verifier(self) -> None:
        sql = db_user.access_sql('demo', 'demo', db_user.scram_sha256('plain-password'))
        self.assertNotIn('plain-password', sql)
        self.assertIn("PASSWORD 'SCRAM-SHA-256$", sql)
        self.assertIn('ALTER DATABASE "demo" OWNER TO "demo";', sql)
        self.assertIn('REVOKE ALL ON DATABASE "demo" FROM PUBLIC;', sql)
        self.assertIn('\\connect "demo"', sql)

    def test_connection_limit(self) -> None:
        self.assertIn('NOCREATEROLE CONNECTION LIMIT 10 PASSWORD', db_user.access_sql('demo', 'demo', 'v', 10))
        self.assertIn('CONNECTION LIMIT -1 PASSWORD', db_user.access_sql('demo', 'demo', 'v'))
        for limit in (0, -2, '5; DROP', True):
            with self.subTest(limit=limit), self.assertRaises(DatabaseUserError):
                db_user.access_sql('demo', 'demo', 'v', limit)  # type: ignore[arg-type]

    def test_rejects_unsafe_names_and_the_admin(self) -> None:
        for role, database in (('demo"; DROP', 'demo'), ('demo', "x'y"), ('Demo', 'demo'), ('doadmin', 'demo')):
            with self.subTest(role=role, database=database), self.assertRaises(DatabaseUserError):
                db_user.access_sql(role, database, 'v')


class RoleChoiceTest(unittest.TestCase):
    def test_project_role(self) -> None:
        self.assertEqual(db_user.project_role('', 'demo'), 'demo')
        self.assertEqual(db_user.project_role('doadmin', 'demo'), 'demo')
        self.assertEqual(db_user.project_role('demo_rw', 'demo'), 'demo_rw')

    def test_own_user_keeps_its_password(self) -> None:
        self.assertEqual(db_user.role_password('demo', 'demo', 'kept'), 'kept')

    def test_migration_from_admin_gets_a_new_password(self) -> None:
        password = db_user.role_password('demo', 'doadmin', 'admin-pw')
        self.assertNotEqual(password, 'admin-pw')
        self.assertGreaterEqual(len(password), 40)


class EnsureTest(unittest.TestCase):
    def run_ensure(self, results: list[subprocess.CompletedProcess], connection: dict = CONNECTION) -> mock.Mock:
        with mock.patch.object(db_user.subprocess, 'run', side_effect=results) as run, \
                mock.patch.object(db_user.time, 'sleep'), mock.patch('builtins.print'):
            db_user.ensure_database_user('root@1.1.1.1', connection, 'demo', 'demo', 'new-pw', attempts=3)
        return run

    def test_secrets_go_on_stdin_only(self) -> None:
        run = self.run_ensure([completed(), completed(stdout='database demo is owned by demo')])
        argv = run.call_args_list[1].args[0]
        stdin = run.call_args_list[1].kwargs['input']
        self.assertNotIn('admin-pw', ' '.join(argv))
        self.assertNotIn('new-pw', ' '.join(argv))
        self.assertTrue(stdin.startswith('admin-pw\n'))
        self.assertNotIn('new-pw', stdin)
        self.assertIn('-U doadmin', argv[-1])

    def test_retries_until_the_firewall_applies(self) -> None:
        refused = completed(2, stderr='psql: error: could not connect to server: Connection timed out')
        run = self.run_ensure([completed(), refused, completed()])
        self.assertEqual(run.call_count, 3)

    def test_sql_error_is_not_retried(self) -> None:
        with self.assertRaises(DatabaseUserError):
            self.run_ensure([completed(), completed(3, stderr='ERROR:  permission denied to grant role "demo"')])

    def test_no_docker_on_the_server(self) -> None:
        with self.assertRaisesRegex(DatabaseUserError, 'initprod'):
            self.run_ensure([completed(1)])

    def test_admin_password_required(self) -> None:
        with self.assertRaisesRegex(DatabaseUserError, 'view_credentials'):
            self.run_ensure([], connection={**CONNECTION, 'password': ''})


class SetupTest(unittest.TestCase):
    CLUSTER = {'id': 'c1', 'connection': CONNECTION}

    def setup_user(self, user: str, password: str, error: Exception | None = None) -> tuple[mock.Mock, mock.Mock]:
        from scripts import constants, do_utils, helpers
        env = mock.patch.multiple(constants.project_env, do_token='t', pg_username=user, pg_db_name='demo')
        env.start()
        self.addCleanup(env.stop)
        ensure = mock.patch.object(db_user, 'ensure_database_user', side_effect=error).start()
        save = mock.patch.object(helpers, 'save_env_option').start()
        mock.patch.object(do_utils, 'get_or_create_pg_database').start()
        mock.patch.dict(os.environ, {'DATABASE_PASSWORD': password}).start()
        mock.patch('builtins.print').start()
        from scripts import deploy_config
        mock.patch.object(deploy_config, 'get_deploy_config',
                          return_value=deploy_config.DeployConfig(database_connection_limit=7)).start()
        self.addCleanup(mock.patch.stopall)
        db_user.setup_database_user('root@1.1.1.1', self.CLUSTER)
        return ensure, save

    def test_migration_from_admin(self) -> None:
        ensure, save = self.setup_user('doadmin', 'admin-pw')
        role, password = ensure.call_args.args[2], ensure.call_args.args[4]
        self.assertEqual(role, 'demo')
        self.assertEqual(ensure.call_args.kwargs['connection_limit'], 7)
        self.assertNotEqual(password, 'admin-pw')
        save.assert_any_call('DATABASE_USER', 'demo', create=True)
        save.assert_any_call('DATABASE_PASSWORD', password, create=True)
        save.assert_any_call('DATABASE_HOST', 'db.example.com', create=True)

    def test_existing_own_user_is_kept(self) -> None:
        ensure, save = self.setup_user('demo', 'own-pw')
        self.assertEqual(ensure.call_args.args[4], 'own-pw')
        save.assert_any_call('DATABASE_PASSWORD', 'own-pw', create=True)

    def test_nothing_saved_when_sql_fails(self) -> None:
        with self.assertRaises(DatabaseUserError):
            self.setup_user('doadmin', 'admin-pw', error=DatabaseUserError('denied'))
        from scripts import helpers
        helpers.save_env_option.assert_not_called()


if __name__ == '__main__':
    unittest.main()
