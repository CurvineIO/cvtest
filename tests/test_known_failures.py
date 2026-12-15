import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest

TOOLS_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools")
_spec = importlib.util.spec_from_file_location(
    "known_failures", os.path.join(TOOLS_DIR, "known_failures.py")
)
known_failures = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(known_failures)

SCRIPT = os.path.join(TOOLS_DIR, "known_failures.py")

SUMMARY = {
    "test_cases": [
        {"package": "curvine-raft", "test_file": "lib",
         "test_case": "raft::tests::a", "status": "FAILED"},
        {"package": "curvine-server", "test_file": "journal_test",
         "test_case": "test_b", "status": "FAILED"},
        {"package": "curvine-proto", "test_file": "proto_test",
         "test_case": "test_c", "status": "PASSED"},
    ]
}


class BaselineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def tearDown(self):
        for name in os.listdir(self.tmp):
            os.unlink(os.path.join(self.tmp, name))
        os.rmdir(self.tmp)

    def write(self, name, text):
        path = os.path.join(self.tmp, name)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)
        return path

    def test_comments_blank_lines_and_module_paths(self):
        path = self.write("baseline.txt",
                          "# comment\n\ncurvine-raft::lib::raft::tests::a\n")
        self.assertEqual(
            known_failures.load_baseline(path),
            {"curvine-raft::lib::raft::tests::a"},
        )

    def test_malformed_entry_is_an_error(self):
        path = self.write("baseline.txt", "not-enough-parts\n")
        with self.assertRaises(ValueError):
            known_failures.load_baseline(path)

    def test_missing_file_is_an_empty_baseline(self):
        self.assertEqual(
            known_failures.load_baseline(os.path.join(self.tmp, "absent.txt")),
            set(),
        )

    def test_classify_splits_known_new_and_stale(self):
        baseline = {
            "curvine-raft::lib::raft::tests::a",
            "curvine-server::journal_test::retired",
        }
        result = known_failures.classify(SUMMARY, baseline)
        self.assertEqual(result["failed"], 2)
        self.assertEqual(result["known"], 1)
        self.assertEqual(result["new"], 1)
        self.assertEqual(result["known_cases"], ["curvine-raft::lib::raft::tests::a"])
        self.assertEqual(result["new_cases"], ["curvine-server::journal_test::test_b"])
        self.assertEqual(
            result["stale_entries"],
            ["curvine-server::journal_test::retired"],
        )

    def test_cli_writes_output_and_missing_baseline_fails_closed(self):
        summary_path = self.write("test_summary.json", json.dumps(SUMMARY))
        output = os.path.join(self.tmp, "known_failures.json")
        completed = subprocess.run(
            [sys.executable, SCRIPT,
             "--summary", summary_path,
             "--baseline", os.path.join(self.tmp, "absent.txt"),
             "--output", output],
            check=False, capture_output=True, text=True,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        with open(output, encoding="utf-8") as handle:
            result = json.load(handle)
        self.assertEqual(result["known"], 0)
        self.assertEqual(result["new"], 2)


if __name__ == "__main__":
    unittest.main()
