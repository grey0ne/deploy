"""The cleanup of a stack after a deploy (scripts/cleanup.py), run with a fake docker.
Run from the project root: python3.15 -m unittest discover deploy/tests"""
import os
import stat
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from scripts.cleanup import cleanup_script  # noqa: E402

# The server: money's two old task containers (one image version), its running image "cur", an
# old untagged money version, and odaq's images that must never be touched.
FAKE_DOCKER = r'''#!/bin/sh
echo "$*" >> "$LOG"
case "$1" in
  ps)
    case "$*" in *"label=com.docker.stack.namespace=money"*) printf 'c1\nc2\n' ;; esac ;;
  inspect) printf 'sha256:old1\nsha256:old1\n' ;;
  rm) ;;
  images)
    printf 'ghcr.io/ns/money-go sha256:cur\n'
    printf 'ghcr.io/ns/money-nextjs sha256:old2\n'
    printf 'ghcr.io/ns/odaq-go sha256:odaq\n'
    printf 'ghcr.io/ns/moneyx-go sha256:moneyx\n' ;;
  rmi)
    [ "$2" = "sha256:cur" ] && { echo "image is being used by running container" >&2; exit 1; }
    exit 0 ;;
esac
'''


class CleanupTest(unittest.TestCase):
    def run_script(self, stack: str) -> tuple[str, list[str]]:
        with tempfile.TemporaryDirectory() as tmp:
            docker = os.path.join(tmp, 'docker')
            with open(docker, 'w') as f:
                f.write(FAKE_DOCKER)
            os.chmod(docker, os.stat(docker).st_mode | stat.S_IEXEC)
            log = os.path.join(tmp, 'log')
            env = {**os.environ, 'PATH': f'{tmp}:{os.environ["PATH"]}', 'LOG': log}
            result = subprocess.run(['bash', '-s'], input=cleanup_script(stack, f'ghcr.io/ns/{stack}-'),
                                    text=True, capture_output=True, env=env, check=True)
            with open(log) as f:
                return result.stdout, f.read().splitlines()

    def test_removes_only_the_stack_leftovers(self) -> None:
        out, calls = self.run_script('money')
        self.assertIn('rm c1 c2', calls)
        rmi = sorted(c.split()[1] for c in calls if c.startswith('rmi '))
        # The old versions and the running one (refused by docker); never odaq's or moneyx's.
        self.assertEqual(rmi, ['sha256:cur', 'sha256:old1', 'sha256:old2'])
        self.assertIn('Cleanup of money: 2 stopped containers and 2 images removed', out)

    def test_nothing_to_remove(self) -> None:
        out, calls = self.run_script('greyid')
        self.assertFalse([c for c in calls if c.startswith(('rm ', 'rmi '))])
        self.assertIn('Cleanup of greyid: 0 stopped containers and 0 images removed', out)

    def test_quoting(self) -> None:
        script = cleanup_script("a'b", "x y-")
        self.assertIn("stack='a'\"'\"'b'", script)
        self.assertIn("prefix='x y-'", script)


if __name__ == '__main__':
    unittest.main()
