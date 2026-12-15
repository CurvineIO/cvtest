import importlib.util
import json
import os
import tempfile
import unittest

try:
    import jsonschema
except ImportError:  # pragma: no cover - optional dependency
    jsonschema = None

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
COMMIT = "a" * 40
IMAGE = "sha256:" + "b" * 64


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


seed = load("run_json_seed", os.path.join(ROOT, "lanes", "run_json_seed.py"))
merge = load("curvine_ci_merge", os.path.join(ROOT, "lanes", "curvine_ci_merge.py"))


class CurvineCiMergeTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = os.path.join(self._tmp.name, "curvine-ci")
        self.suite_dir = os.path.join(
            self.root, "suites", "curvine-ci_gates")
        os.makedirs(self.suite_dir)
        self.run_json = os.path.join(self.root, "run.json")
        run = seed.build("curvine-ci", COMMIT, IMAGE, "test-abcdef1")
        with open(self.run_json, "w", encoding="utf-8") as handle:
            json.dump(run, handle)

    def write_gates(self, exits, duration=100):
        lines = []
        for name, exit_code in zip(merge.GATES, exits):
            lines.append("%s\t%d\t%d\n" % (name, exit_code, duration))
        with open(os.path.join(self.suite_dir, "gates.tsv"), "w",
                  encoding="utf-8") as handle:
            handle.writelines(lines)

    def write_log(self, name, text):
        with open(os.path.join(self.suite_dir, name + ".log"), "w",
                  encoding="utf-8") as handle:
            handle.write(text)

    def run_merge(self, duration=250):
        rc = merge.merge(self.suite_dir, self.run_json, duration)
        with open(self.run_json, "r", encoding="utf-8") as handle:
            return rc, json.load(handle)

    def test_all_gates_pass_and_entries_match_the_schema(self):
        self.write_gates((0, 0, 0))
        rc, run = self.run_merge()
        self.assertEqual(rc, merge.PASSED)
        self.assertEqual(run["status"], "passed")
        self.assertIsNone(run["failure_attribution"])
        self.assertEqual([entry["suite"] for entry in run["suites"]],
                         ["curvine-ci:fmt", "curvine-ci:clippy",
                          "curvine-ci:clippy-etcd"])
        for entry in run["suites"]:
            self.assertEqual(entry["tool"], "curvine-ci")
            self.assertEqual(entry["status"], "passed")
            self.assertEqual(entry["counts"],
                             {"total": 1, "passed": 1, "failed": 0, "skipped": 0})
            self.assertEqual(entry["success_rate"], 1.0)
        rels = set(run["artifacts"])
        self.assertIn("suites/curvine-ci_gates/result.json", rels)
        self.assertIn("suites/curvine-ci_gates/gates.tsv", rels)
        if jsonschema is not None:
            with open(os.path.join(ROOT, "schemas", "run.schema.json"),
                      encoding="utf-8") as handle:
                schema = json.load(handle)
            jsonschema.validate(run, schema)

    def test_a_clippy_failure_is_red_and_keeps_the_error_line(self):
        self.write_gates((0, 101, 0))
        self.write_log("clippy", "Checking curvine-client\n"
                                  "error: this `if` has identical blocks\n")
        rc, run = self.run_merge()
        self.assertEqual(rc, merge.FAILED)
        self.assertEqual(run["status"], "failed")
        self.assertEqual(run["failure_attribution"]["phase"], "tests")
        self.assertEqual(run["failure_attribution"]["reason"], "test_failures")
        self.assertEqual(run["failure_attribution"]["message"],
                         "curvine-ci: clippy failed")
        entries = {entry["suite"]: entry for entry in run["suites"]}
        self.assertEqual(entries["curvine-ci:fmt"]["status"], "passed")
        clippy = entries["curvine-ci:clippy"]
        self.assertEqual(clippy["status"], "failed")
        self.assertEqual(clippy["counts"]["failed"], 1)
        self.assertEqual(clippy["failed_cases"][0]["case"], "clippy")
        self.assertIn("identical blocks", clippy["failed_cases"][0]["error"])
        self.assertEqual(entries["curvine-ci:clippy-etcd"]["status"], "passed")
        if jsonschema is not None:
            with open(os.path.join(ROOT, "schemas", "run.schema.json"),
                      encoding="utf-8") as handle:
                schema = json.load(handle)
            jsonschema.validate(run, schema)

    def test_a_fmt_diff_reports_the_rustfmt_line(self):
        self.write_gates((1, 0, 0))
        self.write_log("fmt", "Diff in /workspace/crates/curvine-client/src/lib.rs\n")
        rc, run = self.run_merge()
        self.assertEqual(rc, merge.FAILED)
        fmt = run["suites"][0]
        self.assertEqual(fmt["suite"], "curvine-ci:fmt")
        self.assertIn("Diff in ", fmt["failed_cases"][0]["error"])

    def test_the_aborted_seed_is_replaced_when_the_merge_runs(self):
        # The container seeds aborted so a mid-gate kill is red; a completed
        # merge always writes the real verdict over it.
        run = seed.build("curvine-ci", COMMIT, IMAGE, "test-abcdef1",
                         status="aborted")
        with open(self.run_json, "w", encoding="utf-8") as handle:
            json.dump(run, handle)
        self.write_gates((0, 0, 0))
        rc, run = self.run_merge()
        self.assertEqual(rc, merge.PASSED)
        self.assertEqual(run["status"], "passed")
        self.assertIsNone(run["failure_attribution"])

    def test_a_gate_that_never_ran_is_a_contract_error(self):
        with open(os.path.join(self.suite_dir, "gates.tsv"), "w",
                  encoding="utf-8") as handle:
            handle.write("fmt\t0\t10\n")
        with self.assertRaises(merge.GateError):
            merge.load_gates(self.suite_dir)
        rc = merge.main(["--suite-dir", self.suite_dir,
                         "--run-json", self.run_json, "--duration-ms", "10"])
        self.assertEqual(rc, merge.FAILED)

    def test_an_unknown_gate_name_is_a_contract_error(self):
        with open(os.path.join(self.suite_dir, "gates.tsv"), "w",
                  encoding="utf-8") as handle:
            handle.write("fmt\t0\t10\nclippy\t0\t10\n"
                         "clippy-etcd\t0\t10\nsed\t0\t10\n")
        with self.assertRaises(merge.GateError):
            merge.load_gates(self.suite_dir)


if __name__ == "__main__":
    unittest.main()
