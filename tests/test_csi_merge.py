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
VERSION = "test-abcdef1"
PKG = "github.com/curvineio/curvine-csi/pkg/csi"


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


seed = load("run_json_seed", os.path.join(ROOT, "lanes", "run_json_seed.py"))
merge = load("csi_merge", os.path.join(ROOT, "lanes", "csi_merge.py"))


def go_events(*events):
    return "".join(json.dumps(event) + "\n" for event in events)


PASSING_UNIT = go_events(
    {"Action": "run", "Package": PKG, "Test": "TestAlpha"},
    {"Action": "pass", "Package": PKG, "Test": "TestAlpha", "Elapsed": 0.01},
    {"Action": "run", "Package": PKG, "Test": "TestBeta"},
    {"Action": "run", "Package": PKG, "Test": "TestBeta/read_only"},
    {"Action": "pass", "Package": PKG, "Test": "TestBeta/read_only",
     "Elapsed": 0.02},
    {"Action": "pass", "Package": PKG, "Test": "TestBeta", "Elapsed": 0.03},
    {"Action": "pass", "Package": PKG},
)


class CsiMergeTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = os.path.join(self._tmp.name, "csi")
        self.suite_dir = os.path.join(self.root, "suites", "csi_gates")
        os.makedirs(self.suite_dir)
        self.run_json = os.path.join(self.root, "run.json")
        run = seed.build("csi", COMMIT, IMAGE, VERSION, status="aborted")
        with open(self.run_json, "w", encoding="utf-8") as handle:
            json.dump(run, handle)

    def write_gates(self, *rows, duration=100):
        with open(os.path.join(self.suite_dir, "gates.tsv"), "w",
                  encoding="utf-8") as handle:
            for name, exit_code in rows:
                handle.write("%s\t%d\t%d\n" % (name, exit_code, duration))

    def write_log(self, name, text):
        with open(os.path.join(self.suite_dir, name + ".log"), "w",
                  encoding="utf-8") as handle:
            handle.write(text)

    def write_default_logs(self, unit=PASSING_UNIT, fmt="", vet=""):
        self.write_log("fmt", fmt)
        self.write_log("vet", vet)
        self.write_log("unit", unit)

    def run_merge(self, duration=250, race=False):
        rc = merge.merge(self.suite_dir, self.run_json, duration, race=race)
        with open(self.run_json, "r", encoding="utf-8") as handle:
            return rc, json.load(handle)

    def validate_schema(self, run):
        if jsonschema is None:
            return
        with open(os.path.join(ROOT, "schemas", "run.schema.json"),
                  encoding="utf-8") as handle:
            schema = json.load(handle)
        jsonschema.validate(run, schema)

    def test_all_gates_pass_and_entries_match_the_schema(self):
        self.write_gates(("fmt", 0), ("vet", 0), ("unit", 0))
        self.write_default_logs()
        rc, run = self.run_merge()

        self.assertEqual(rc, merge.PASSED)
        self.assertEqual(run["status"], "passed")
        self.assertIsNone(run["failure_attribution"])
        self.assertEqual([entry["suite"] for entry in run["suites"]],
                         ["csi:fmt", "csi:vet", "csi:unit"])
        for entry in run["suites"]:
            self.assertEqual(entry["tool"], "csi")
            self.assertEqual(entry["status"], "passed")
            self.assertEqual(entry["json_path"],
                             "suites/csi_gates/result.json")
        entries = {entry["suite"]: entry for entry in run["suites"]}
        for name in ("csi:fmt", "csi:vet"):
            self.assertEqual(entries[name]["counts"],
                             {"total": 1, "passed": 1, "failed": 0,
                              "skipped": 0})
            self.assertEqual(entries[name]["success_rate"], 1.0)
        unit = entries["csi:unit"]
        # The subtest folds into its parent; only top-level tests count.
        self.assertEqual(unit["counts"],
                         {"total": 2, "passed": 2, "failed": 0, "skipped": 0})
        self.assertEqual(unit["success_rate"], 1.0)
        self.assertNotIn("failed_cases", unit)
        rels = set(run["artifacts"])
        self.assertIn("suites/csi_gates/result.json", rels)
        self.assertIn("suites/csi_gates/gates.tsv", rels)
        self.assertIn("suites/csi_gates/unit.log", rels)
        with open(os.path.join(self.suite_dir, "result.json"),
                  encoding="utf-8") as handle:
            result = json.load(handle)
        self.assertEqual(result["duration_ms"], 250)
        gates = {gate["name"]: gate for gate in result["gates"]}
        self.assertEqual([case["name"] for case in gates["unit"]["test_cases"]],
                         ["TestAlpha", "TestBeta"])
        self.validate_schema(run)

    def test_a_failing_go_test_is_red_and_keeps_the_case_error(self):
        self.write_gates(("fmt", 0), ("vet", 0), ("unit", 1))
        self.write_default_logs(unit=go_events(
            {"Action": "run", "Package": PKG, "Test": "TestMount"},
            {"Action": "run", "Package": PKG, "Test": "TestMount/read_only"},
            {"Action": "output", "Package": PKG, "Test": "TestMount/read_only",
             "Output": "    mount_test.go:42: expected ready, got error\n"},
            {"Action": "fail", "Package": PKG, "Test": "TestMount/read_only",
             "Elapsed": 0.02},
            {"Action": "fail", "Package": PKG, "Test": "TestMount",
             "Elapsed": 0.03},
            {"Action": "run", "Package": PKG, "Test": "TestOther"},
            {"Action": "pass", "Package": PKG, "Test": "TestOther",
             "Elapsed": 0.01},
            {"Action": "output", "Package": PKG,
             "Output": "FAIL\t%s\t0.2s\n" % PKG},
            {"Action": "fail", "Package": PKG},
        ))
        rc, run = self.run_merge()

        self.assertEqual(rc, merge.FAILED)
        self.assertEqual(run["status"], "failed")
        self.assertEqual(run["failure_attribution"], {
            "phase": "tests",
            "reason": "test_failures",
            "message": "csi: unit failed",
        })
        entries = {entry["suite"]: entry for entry in run["suites"]}
        self.assertEqual(entries["csi:fmt"]["status"], "passed")
        self.assertEqual(entries["csi:vet"]["status"], "passed")
        unit = entries["csi:unit"]
        self.assertEqual(unit["status"], "failed")
        self.assertEqual(unit["counts"],
                         {"total": 2, "passed": 1, "failed": 1, "skipped": 0})
        self.assertEqual(unit["success_rate"], 0.5)
        failed = unit["failed_cases"]
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0]["case"], "TestMount")
        self.assertEqual(failed[0]["suite"], "csi:unit")
        self.assertEqual(failed[0]["status"], "FAIL")
        self.assertIn("mount_test.go:42", failed[0]["error"])
        self.assertLessEqual(len(failed[0]["error"]), merge.MAX_ERROR)
        self.validate_schema(run)

    def test_a_skipped_subtest_does_not_replace_the_parent_status(self):
        self.write_gates(("fmt", 0), ("vet", 0), ("unit", 0))
        self.write_default_logs(unit=go_events(
            {"Action": "run", "Package": PKG, "Test": "TestSuite"},
            {"Action": "run", "Package": PKG, "Test": "TestSuite/a"},
            {"Action": "pass", "Package": PKG, "Test": "TestSuite/a"},
            {"Action": "skip", "Package": PKG, "Test": "TestSuite/b"},
            {"Action": "pass", "Package": PKG, "Test": "TestSuite"},
        ))
        rc, run = self.run_merge()
        self.assertEqual(rc, merge.PASSED)
        unit = {entry["suite"]: entry for entry in run["suites"]}["csi:unit"]
        self.assertEqual(unit["counts"],
                         {"total": 1, "passed": 1, "failed": 0, "skipped": 0})

    def test_a_fmt_diff_reports_the_unformatted_file(self):
        self.write_gates(("fmt", 1), ("vet", 0), ("unit", 0))
        self.write_default_logs(
            fmt="These files are not gofmt-formatted:\npkg/csi/mount.go\n")
        rc, run = self.run_merge()

        self.assertEqual(rc, merge.FAILED)
        self.assertEqual(run["failure_attribution"]["reason"], "test_failures")
        self.assertEqual(run["failure_attribution"]["message"], "csi: fmt failed")
        fmt = run["suites"][0]
        self.assertEqual(fmt["suite"], "csi:fmt")
        self.assertEqual(fmt["status"], "failed")
        self.assertEqual(fmt["failed_cases"][0]["case"], "fmt")
        self.assertIn("pkg/csi/mount.go", fmt["failed_cases"][0]["error"])
        self.assertEqual([entry["status"] for entry in run["suites"][1:]],
                         ["passed", "passed"])
        self.validate_schema(run)

    def test_a_vet_failure_reports_the_go_file_line(self):
        self.write_gates(("fmt", 0), ("vet", 1), ("unit", 0))
        self.write_default_logs(
            vet="pkg/csi/mount.go:12:2: fmt.Sprintf call needs 1 arg but has 2 args\n")
        rc, run = self.run_merge()

        self.assertEqual(rc, merge.FAILED)
        vet = {entry["suite"]: entry for entry in run["suites"]}["csi:vet"]
        self.assertEqual(vet["status"], "failed")
        self.assertEqual(vet["failed_cases"][0]["case"], "vet")
        self.assertIn("pkg/csi/mount.go:12:2", vet["failed_cases"][0]["error"])
        self.assertEqual(run["failure_attribution"]["reason"], "test_failures")
        self.validate_schema(run)

    def test_a_compile_failure_is_a_harness_failure(self):
        self.write_gates(("fmt", 0), ("vet", 0), ("unit", 1))
        self.write_default_logs(unit=go_events(
            {"Action": "build-output", "Package": PKG,
             "Output": "# %s\n" % PKG},
            {"Action": "build-output", "Package": PKG,
             "Output": "pkg/csi/mount.go:10:2: undefined: foo\n"},
            {"Action": "build-fail", "Package": PKG},
        ))
        rc, run = self.run_merge()

        self.assertEqual(rc, merge.FAILED)
        self.assertEqual(run["failure_attribution"]["phase"], "tests")
        self.assertEqual(run["failure_attribution"]["reason"],
                         "test_harness_failed")
        unit = {entry["suite"]: entry for entry in run["suites"]}["csi:unit"]
        self.assertEqual(unit["counts"],
                         {"total": 1, "passed": 0, "failed": 1, "skipped": 0})
        self.assertEqual(unit["failed_cases"][0]["case"], "unit")
        self.assertIn("pkg/csi/mount.go:10:2", unit["failed_cases"][0]["error"])
        with open(os.path.join(self.suite_dir, "result.json"),
                  encoding="utf-8") as handle:
            result = json.load(handle)
        gate = {item["name"]: item for item in result["gates"]}["unit"]
        self.assertEqual(gate["reason"], "test_harness_failed")
        self.validate_schema(run)

    def test_missing_test_events_is_a_harness_failure(self):
        self.write_gates(("fmt", 0), ("vet", 0), ("unit", 0))
        self.write_default_logs(unit="")
        rc, run = self.run_merge()

        self.assertEqual(rc, merge.FAILED)
        self.assertEqual(run["status"], "failed")
        self.assertEqual(run["failure_attribution"]["reason"],
                         "test_harness_failed")
        unit = {entry["suite"]: entry for entry in run["suites"]}["csi:unit"]
        self.assertEqual(unit["status"], "failed")
        self.assertEqual(unit["failed_cases"][0]["case"], "unit")
        self.assertIn("no test results", unit["failed_cases"][0]["error"])
        self.validate_schema(run)

    def test_a_failure_after_passing_tests_is_a_harness_failure(self):
        self.write_gates(("fmt", 0), ("vet", 0), ("unit", 1))
        self.write_default_logs(unit=go_events(
            {"Action": "run", "Package": PKG, "Test": "TestAlpha"},
            {"Action": "pass", "Package": PKG, "Test": "TestAlpha"},
            {"Action": "fail", "Package": PKG},
        ))
        rc, run = self.run_merge()

        self.assertEqual(rc, merge.FAILED)
        self.assertEqual(run["failure_attribution"]["reason"],
                         "test_harness_failed")
        unit = {entry["suite"]: entry for entry in run["suites"]}["csi:unit"]
        self.assertEqual(unit["counts"],
                         {"total": 2, "passed": 1, "failed": 1, "skipped": 0})
        self.assertEqual(unit["failed_cases"][0]["case"], "unit")
        self.validate_schema(run)

    def test_race_gate_runs_only_when_requested(self):
        self.write_gates(("fmt", 0), ("vet", 0), ("unit", 0), ("race", 0))
        self.write_default_logs()
        self.write_log("race", go_events(
            {"Action": "run", "Package": PKG, "Test": "TestRace"},
            {"Action": "pass", "Package": PKG, "Test": "TestRace"},
        ))
        rc, run = self.run_merge(race=True)
        self.assertEqual(rc, merge.PASSED)
        self.assertEqual([entry["suite"] for entry in run["suites"]],
                         ["csi:fmt", "csi:vet", "csi:unit", "csi:race"])
        self.assertEqual(run["suites"][-1]["counts"],
                         {"total": 1, "passed": 1, "failed": 0, "skipped": 0})
        self.validate_schema(run)

    def test_a_race_failure_is_red(self):
        self.write_gates(("fmt", 0), ("vet", 0), ("unit", 0), ("race", 1))
        self.write_default_logs()
        self.write_log("race", go_events(
            {"Action": "run", "Package": PKG, "Test": "TestRace"},
            {"Action": "output", "Package": PKG, "Test": "TestRace",
             "Output": "race_test.go:9: data race: write and read\n"},
            {"Action": "fail", "Package": PKG, "Test": "TestRace"},
        ))
        rc, run = self.run_merge(race=True)
        self.assertEqual(rc, merge.FAILED)
        self.assertEqual(run["failure_attribution"]["message"],
                         "csi: race failed")
        race = run["suites"][-1]
        self.assertEqual(race["suite"], "csi:race")
        self.assertEqual(race["failed_cases"][0]["case"], "TestRace")
        self.validate_schema(run)

    def test_race_gate_config_must_match_the_request(self):
        self.write_gates(("fmt", 0), ("vet", 0), ("unit", 0))
        self.write_default_logs()
        with self.assertRaises(merge.GateError):
            merge.load_gates(self.suite_dir, race=True)
        rc = merge.main(["--suite-dir", self.suite_dir,
                         "--run-json", self.run_json,
                         "--duration-ms", "10", "--race", "1"])
        self.assertEqual(rc, merge.FAILED)

        self.write_gates(("fmt", 0), ("vet", 0), ("unit", 0), ("race", 0))
        with self.assertRaises(merge.GateError):
            merge.load_gates(self.suite_dir, race=False)

    def test_a_gate_that_never_ran_is_a_contract_error(self):
        self.write_gates(("fmt", 0))
        with self.assertRaises(merge.GateError):
            merge.load_gates(self.suite_dir)
        rc = merge.main(["--suite-dir", self.suite_dir,
                         "--run-json", self.run_json, "--duration-ms", "10"])
        self.assertEqual(rc, merge.FAILED)

    def test_an_unknown_gate_name_is_a_contract_error(self):
        self.write_gates(("fmt", 0), ("vet", 0), ("unit", 0), ("sed", 0))
        with self.assertRaises(merge.GateError):
            merge.load_gates(self.suite_dir)

    def test_a_duplicate_gate_row_is_a_contract_error(self):
        self.write_gates(("fmt", 0), ("vet", 0), ("unit", 0), ("unit", 0))
        with self.assertRaises(merge.GateError):
            merge.load_gates(self.suite_dir)


if __name__ == "__main__":
    unittest.main()
