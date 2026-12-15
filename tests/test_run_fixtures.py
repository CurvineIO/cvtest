import importlib.util
import json
import os
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIXTURES = os.path.join(ROOT, "tests", "fixtures")


def _load(module, relpath):
    spec = importlib.util.spec_from_file_location(module, os.path.join(ROOT, relpath))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


render = _load("render_run_summary", os.path.join("tools", "render_run_summary.py"))
lane_common = _load("lane_common", os.path.join("lanes", "lane_common.py"))

try:
    import jsonschema
except ImportError:  # CI installs it; the local stdlib-only run skips validation.
    jsonschema = None


def fixture(name):
    with open(os.path.join(FIXTURES, name), "r", encoding="utf-8") as handle:
        return json.load(handle)


def run_schema():
    with open(os.path.join(ROOT, "schemas", "run.schema.json"), encoding="utf-8") as handle:
        return json.load(handle)


class FixtureSchemaTest(unittest.TestCase):
    @unittest.skipUnless(jsonschema, "jsonschema is not installed")
    def test_legacy_v2_run_is_still_valid(self):
        with open(os.path.join(ROOT, "schemas", "run.schema.json"), encoding="utf-8") as handle:
            schema = json.load(handle)
        jsonschema.validate(fixture("run-legacy-v2.json"), schema)

    @unittest.skipUnless(jsonschema, "jsonschema is not installed")
    def test_v3_run_is_valid(self):
        with open(os.path.join(ROOT, "schemas", "run.schema.json"), encoding="utf-8") as handle:
            schema = json.load(handle)
        jsonschema.validate(fixture("run-v3-known-failures.json"), schema)

    @unittest.skipUnless(jsonschema, "jsonschema is not installed")
    def test_performance_evidence_is_accepted(self):
        schema = run_schema()
        data = fixture("run-v3-known-failures.json")
        data["suites_expected"] = ["ltp:posix-cv-smoke", "ltp:fsx"]
        data["suites"][0]["counts"].update({"real_failed": 0, "report_errors": 0})
        data["performance"] = {
            "status": "degraded",
            "gate_mode": "report_only",
            "context": {"threads": 16, "small_file_count": 200000,
                        "duration_seconds": 60, "mount": "curvine", "fs_type": "fuse"},
            "metadata": [{"item": "Create file", "value": 9706.21,
                          "value_unit": "ops/s", "avg_cost_ms": 4.12, "p50_ms": 8.19,
                          "p95_ms": 8.19, "p99_ms": 8.19, "max_ms": 26.1,
                          "samples": 200000, "errors": 0}],
            "fio": [{"item": "Sequential write 64KB", "speed_gib_s": 1.71,
                     "iops": 28093.88, "p99_ms": 11.21, "samples": 262144,
                     "errors": None}],
            "evidence": {"metadata_json": "perf/metadata.json",
                         "fio_json": "perf/fio.json"},
        }
        jsonschema.validate(data, schema)

    @unittest.skipUnless(jsonschema, "jsonschema is not installed")
    def test_performance_rows_reject_baselines_and_strings(self):
        schema = run_schema()
        data = fixture("run-v3-known-failures.json")
        good = {
            "status": "passed",
            "metadata": [{"item": "Create file", "value": 9706.21}],
            "fio": [],
        }
        for change in (
            lambda perf: perf.pop("metadata"),
            lambda perf: perf["metadata"][0].update(baseline=1000.0),
            lambda perf: perf["metadata"][0].update(status="pass"),
            lambda perf: perf["metadata"][0].update(value="9706.21 ops/s"),
            lambda perf: perf["metadata"][0].update(item="create file"),
            lambda perf: perf.update(gate_mode="warn"),
            lambda perf: perf["metadata"][0].update(samples=-1),
        ):
            perf = json.loads(json.dumps(good))
            change(perf)
            bad = json.loads(json.dumps(data))
            bad["performance"] = perf
            with self.assertRaises(jsonschema.ValidationError):
                jsonschema.validate(bad, schema)


class AttributionEvidenceTest(unittest.TestCase):
    GOOD = {
        "counts": {"source_failed": 1},
        "failed_cases": [{
            "case": "gf01", "suite": "fs-jfs", "status": "FAILED",
            "error": "read fail at offset, errno 5", "group": "g-ltp-eio",
        }],
        "failure_groups": [{
            "id": "g-ltp-eio", "class": "pre_existing_failure", "layer": "product",
            "confidence": "high",
            "hypothesis": "Worker flush regression returns EIO on writes",
            "recommendation": "Re-test fs-jfs after the flush fix",
            "issue": "1701", "cases": ["gf01"],
        }],
        "risks": ["Report only regressions still need a human decision"],
    }

    def document(self):
        data = fixture("run-v3-known-failures.json")
        good = json.loads(json.dumps(self.GOOD))
        data["suites"][0]["counts"].update(good["counts"])
        data["suites"][0]["failed_cases"] = good["failed_cases"]
        data["failure_groups"] = good["failure_groups"]
        data["risks"] = good["risks"]
        return data

    @unittest.skipUnless(jsonschema, "jsonschema is not installed")
    def test_attribution_evidence_is_accepted(self):
        jsonschema.validate(self.document(), run_schema())

    @unittest.skipUnless(jsonschema, "jsonschema is not installed")
    def test_attribution_evidence_rejects_leaky_shapes(self):
        schema = run_schema()
        for label, change in (
            ("group id without the g- prefix",
             lambda run: run["failure_groups"][0].update(id="ltp-eio")),
            ("issue written as a URL",
             lambda run: run["failure_groups"][0].update(issue="https://gh.invalid/1701")),
            ("an unlisted group field",
             lambda run: run["failure_groups"][0].update(profiles=["ltp"])),
            ("an unknown failure class",
             lambda run: run["failure_groups"][0].update({"class": "flake"})),
            ("a case name that is a path",
             lambda run: run["suites"][0]["failed_cases"][0].update(case="/data/gf01")),
            ("a lowercase case status",
             lambda run: run["suites"][0]["failed_cases"][0].update(status="failed")),
            ("a raw log line on a case",
             lambda run: run["suites"][0]["failed_cases"][0].update(stdout="TFAIL")),
            ("a negative source count",
             lambda run: run["suites"][0]["counts"].update(source_failed=-1)),
            ("an oversized risk sentence",
             lambda run: run["risks"].append("x" * 161)),
            ("risks as a bare string",
             lambda run: run.update(risks="one string")),
        ):
            bad = self.document()
            change(bad)
            with self.subTest(case=label):
                with self.assertRaises(jsonschema.ValidationError):
                    jsonschema.validate(bad, schema)

    def test_attribution_evidence_never_changes_the_lane_exit_code(self):
        data = self.document()
        self.assertEqual(lane_common.result_exit_code(data), 0)


class FixtureVerdictTest(unittest.TestCase):
    def test_legacy_failed_run_is_red(self):
        data = fixture("run-legacy-v2.json")
        self.assertEqual(data["status"], "failed")
        self.assertEqual(lane_common.result_exit_code(data), 1)

    def test_v3_known_failures_is_green(self):
        data = fixture("run-v3-known-failures.json")
        self.assertEqual(lane_common.result_exit_code(data), 0)

    def test_a_degraded_benchmark_never_changes_the_exit_code(self):
        # The lane exit code follows the functional verdict only; performance rows
        # gate the release decision in the report, not the container result.
        data = fixture("run-v3-known-failures.json")
        data["performance"] = {
            "status": "degraded", "gate_mode": "report_only",
            "metadata": [{"item": "Create file", "value": 1.0}], "fio": [],
        }
        self.assertEqual(lane_common.result_exit_code(data), 0)


class FixtureRenderTest(unittest.TestCase):
    def test_legacy_run_renders_provenance(self):
        data = fixture("run-legacy-v2.json")
        text = render.render(data)
        self.assertIn(data["build"]["package_version"], text)
        self.assertIn(data["build"]["commit"], text)
        self.assertIn("| nextest |", text)

    def test_v3_run_renders_lane_and_known_verdict(self):
        data = fixture("run-v3-known-failures.json")
        text = render.render(data)
        self.assertIn("## CV container lane: PASSED (known failures)", text)
        self.assertIn(data["lane"]["host_run_id"], text)


if __name__ == "__main__":
    unittest.main()
