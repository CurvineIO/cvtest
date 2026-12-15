import json
import os
import shutil
import stat
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from cvdeploy import result  # noqa: E402


class AtomicWriteTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.path = os.path.join(self.tmp, "cluster.json")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_writes_complete_json_and_no_temp_file(self):
        result.atomic_write_json(self.path, {"state": "ready", "n": 1})
        with open(self.path, "r", encoding="utf-8") as handle:
            self.assertEqual(json.load(handle), {"state": "ready", "n": 1})
        self.assertEqual(os.listdir(self.tmp), ["cluster.json"])

    def test_mode_is_applied(self):
        result.atomic_write_json(self.path, {"state": "ready"})
        mode = stat.S_IMODE(os.stat(self.path).st_mode)
        self.assertEqual(mode, 0o644)

    def test_failure_keeps_previous_file_and_cleans_temp(self):
        with open(self.path, "w", encoding="utf-8") as handle:
            handle.write('{"state": "ready"}\n')
        with self.assertRaises(TypeError):
            result.atomic_write_json(self.path, {"state": object()})
        with open(self.path, "r", encoding="utf-8") as handle:
            self.assertEqual(handle.read(), '{"state": "ready"}\n')
        self.assertEqual(os.listdir(self.tmp), ["cluster.json"])

    def test_creates_missing_parent_directories(self):
        nested = os.path.join(self.tmp, "a", "b", "run.json")
        result.atomic_write_json(nested, {"schema_version": 1})
        self.assertTrue(os.path.exists(nested))


if __name__ == "__main__":
    unittest.main()
