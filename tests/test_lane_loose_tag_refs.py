import os
import subprocess
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
HELPER = os.path.join(os.path.dirname(HERE), "tools", "ensure-loose-tag-refs.sh")

IDENTITY = ["-c", "user.name=Lane Test", "-c", "user.email=lane@test.invalid"]


class EnsureLooseTagRefsTest(unittest.TestCase):
    def setUp(self):
        self.repo = tempfile.mkdtemp()
        self.addCleanup(subprocess.run, ["rm", "-rf", self.repo])
        self.git("init", "-q", ".")
        with open(os.path.join(self.repo, "f.txt"), "w", encoding="utf-8") as f:
            f.write("x\n")
        self.git("add", "f.txt")
        self.git("commit", "-q", "-m", "init")
        self.git("tag", "-a", "v1.0", "-m", "annotated")
        self.git("tag", "v2/rc")
        self.git("pack-refs", "--all", "--prune")
        self.assertEqual(self.loose_tag_files(), [])

    def git(self, *args):
        return subprocess.run(
            ["git", *IDENTITY, *args],
            cwd=self.repo,
            check=True,
            capture_output=True,
            text=True,
        ).stdout

    def run_helper(self):
        return subprocess.run(
            ["bash", HELPER, self.repo], capture_output=True, text=True
        )

    def loose_tag_files(self):
        tags_dir = os.path.join(self.repo, ".git", "refs", "tags")
        found = []
        for root, _dirs, files in os.walk(tags_dir):
            found.extend(os.path.join(root, name) for name in files)
        return sorted(found)

    def oid(self, ref):
        return self.git("rev-parse", ref).strip()

    def test_restores_packed_tags_with_their_values(self):
        before = {name: self.oid(f"refs/tags/{name}") for name in ("v1.0", "v2/rc")}
        result = self.run_helper()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "2")
        self.assertEqual(len(self.loose_tag_files()), 2)
        self.assertEqual(
            {name: self.oid(f"refs/tags/{name}") for name in before}, before
        )
        self.assertEqual(self.git("tag", "-l").split(), ["v1.0", "v2/rc"])

    def test_second_run_is_a_no_op(self):
        self.assertEqual(self.run_helper().stdout.strip(), "2")
        result = self.run_helper()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "0")

    def test_existing_loose_refs_are_untouched(self):
        self.git("tag", "v3.0")
        loose = os.path.join(self.repo, ".git", "refs", "tags", "v3.0")
        before_mtime = os.stat(loose).st_mtime_ns
        self.assertEqual(self.run_helper().stdout.strip(), "2")
        self.assertEqual(os.stat(loose).st_mtime_ns, before_mtime)

    def test_fails_outside_a_repository(self):
        outside = tempfile.mkdtemp()
        self.addCleanup(subprocess.run, ["rm", "-rf", outside])
        result = subprocess.run(
            ["bash", HELPER, outside], capture_output=True, text=True
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not a git repository", result.stderr)


if __name__ == "__main__":
    unittest.main()
