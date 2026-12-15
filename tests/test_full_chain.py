import importlib.util
import json
import os
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


fc = load("full_chain", os.path.join(ROOT, "tools", "full_chain.py"))
report = load("render_full_chain_report", os.path.join(ROOT, "tools", "render_full_chain_report.py"))

STARTED = "2026-12-08T01:20:57Z"


def manifest():
    return {
        "schema_version": 1,
        "baseline": {"required_profiles": ["fast", "ltp"]},
        "profiles": [
            {
                "id": "fast",
                "required": True,
                "runner": "ubuntu-24.04",
                "runner_kind": "hosted",
                "timeout_minutes": 30,
                "report_only": False,
                "executor": {"command": "run fast", "entrypoint": "tools/full_chain.py", "status": "ready"},
                "content": ["nextest"],
                "sources": ["tools/full_chain.py", "lanes/run.sh"],
            },
            {
                "id": "ltp",
                "required": True,
                "runner": "self-hosted",
                "runner_kind": "self-hosted",
                "runner_label_var": "RUNNER",
                "timeout_minutes": 60,
                "report_only": False,
                "executor": {"command": "run ltp", "entrypoint": "tools/full_chain.py", "status": "ready"},
                "content": ["ltp"],
                "sources": ["suites/ltp/runtest/*"],
                "suites": ["ltp:smoketest"],
                "builtin_suites": ["smoketest"],
            },
        ],
        "coverage_roots": [
            {"repo": "cvtest", "path": "suites/ltp/runtest", "pattern": "*", "owner": "ltp"},
            {"repo": "cvtest", "path": "tools", "pattern": "full_chain.py", "owner": "fast"}
        ],
        "known_gaps": [],
    }


def fragment(profile, status="passed", **kwargs):
    data = {
        "profile": profile,
        "started_at": STARTED,
        "finished_at": "2026-12-08T02:00:00Z",
        "status": status,
        "class": "passed" if status == "passed" else "unknown_failure",
        "preflight": "passed",
        "cleanup": "passed",
        "duration_ms": 1000,
        "exit_code": 0 if status == "passed" else 1,
        "suites": [],
        "cases": [],
        "groups": [],
    }
    data.update(kwargs)
    return data


def full_manifest():
    profiles = []
    ids = ["fast", "integration", "daily", "fuse", "ltp", "csi", "perf-benchmark"]
    for pid in ids:
        profiles.append({
            "id": pid,
            "required": True,
            "runner": "ubuntu-24.04" if pid in ("fast", "integration", "csi") else "self-hosted",
            "runner_kind": "hosted" if pid in ("fast", "integration", "csi") else "self-hosted",
            "runner_label_var": None if pid in ("fast", "integration", "csi") else "RUNNER",
            "timeout_minutes": 30,
            "report_only": pid == "perf-benchmark",
            "executor": {"command": "run", "entrypoint": "tools/full_chain.py", "status": "ready"},
            "content": [pid],
            "sources": ["tools/full_chain.py"],
        })
    return {
        "schema_version": 1,
        "baseline": {"required_profiles": ids},
        "profiles": profiles,
        "coverage_roots": [{"repo": "cvtest", "path": "tools", "pattern": "full_chain.py", "owner": "fast"}],
        "known_gaps": [],
    }


class ManifestCheckTest(unittest.TestCase):
    def test_plan_splits_hosted_and_self_hosted_runners(self):
        data = manifest()
        matrix = fc.plan(data, "self-hosted,linux,x64")
        by_id = {item["profile"]: item for item in matrix["include"]}
        self.assertEqual(by_id["fast"]["runner"], "ubuntu-24.04")
        self.assertEqual(by_id["ltp"]["runner"], ["self-hosted", "linux", "x64"])

    def test_check_reports_unmapped_and_missing_sources(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.join(tmp, "cvtest")
            os.makedirs(os.path.join(root, "lanes"))
            os.makedirs(os.path.join(root, "suites", "ltp", "runtest"))
            for path in ("tools/full_chain.py", "lanes/run.sh", "suites/ltp/runtest/smoketest"):
                full = os.path.join(root, path)
                os.makedirs(os.path.dirname(full), exist_ok=True)
                open(full, "w").close()
            open(os.path.join(root, "suites", "ltp", "runtest", "new-suite"), "w").close()
            result = fc.check_manifest(manifest(), {"cvtest": root, "curvine": root})
            self.assertTrue(result["ok"])
            self.assertEqual(result["unmapped_sources"], [])

            os.remove(os.path.join(root, "lanes", "run.sh"))
            result = fc.check_manifest(manifest(), {"cvtest": root, "curvine": root})
            self.assertFalse(result["ok"])
            self.assertEqual(len(result["missing_sources"]), 1)
            self.assertEqual(result["missing_sources"][0]["path"], "lanes/run.sh")

    def test_blocking_gap_is_reported(self):
        data = manifest()
        data["known_gaps"] = [{
            "id": "ltp-missing",
            "profile": "ltp",
            "kind": "missing_suite_definition",
            "blocking": True,
            "reason": "suite definition is absent",
        }]
        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.join(tmp, "cvtest")
            os.makedirs(os.path.join(root, "lanes"))
            os.makedirs(os.path.join(root, "suites", "ltp", "runtest"))
            for path in ("tools/full_chain.py", "suites/ltp/runtest/smoketest"):
                full = os.path.join(root, path)
                os.makedirs(os.path.dirname(full), exist_ok=True)
                open(full, "w").close()
            result = fc.check_manifest(data, {"cvtest": root, "curvine": root})
            self.assertFalse(result["ok"])
            self.assertEqual(result["blocking_gaps"][0]["id"], "ltp-missing")


class AggregateTest(unittest.TestCase):
    def test_all_passed_is_go(self):
        result = fc.aggregate(full_manifest(), [
            fragment("fast"),
            fragment("integration"),
            fragment("daily"),
            fragment("fuse"),
            fragment("ltp"),
            fragment("csi"),
            fragment("perf-benchmark", performance={"status": "passed", "gate_mode": "report_only"}),
        ])
        self.assertEqual(result["verdict"], "GO")
        self.assertEqual(result["blocking"], [])
        self.assertEqual(result["missing_profiles"], [])

    def test_missing_required_profile_is_no_go(self):
        result = fc.aggregate(full_manifest(), [fragment("fast")])
        self.assertEqual(result["verdict"], "NO-GO")
        self.assertIn("integration", result["missing_profiles"])
        self.assertIn("integration", [p["profile"] for p in result["profiles"] if p["status"] == "not_run"])

    def test_failed_report_only_performance_does_not_block(self):
        result = fc.aggregate(full_manifest(), [
            fragment("fast"),
            fragment("integration"),
            fragment("daily"),
            fragment("fuse"),
            fragment("ltp"),
            fragment("csi"),
            fragment("perf-benchmark", status="failed",
                     performance={"status": "failed", "gate_mode": "report_only"}),
        ])
        self.assertEqual(result["verdict"], "GO")
        self.assertEqual(result["performance"]["status"], "failed")

    def test_cleanup_failure_blocks(self):
        result = fc.aggregate(full_manifest(), [
            fragment("fast", cleanup="failed"),
            fragment("integration"),
            fragment("daily"),
            fragment("fuse"),
            fragment("ltp"),
            fragment("csi"),
            fragment("perf-benchmark"),
        ])
        self.assertEqual(result["verdict"], "NO-GO")
        self.assertIn("fast", result["blocking"])

    def test_ltp_stats_and_cases_are_aggregated(self):
        ltp = fragment("ltp", suites=[{
            "tool": "ltp", "suite": "ltp:fsx", "status": "failed",
            "counts": {"total": 10, "passed": 9, "failed": 1, "skipped": 0},
            "duration_ms": 1000,
        }], cases=[{
            "case": "fsx01", "suite": "ltp:fsx", "status": "FAIL",
            "error": "verification mismatch", "group": "g-fsx",
        }], groups=[{
            "id": "g-fsx", "profiles": ["ltp"], "hypothesis": "write mismatch",
            "recommendation": "check worker flush", "unique_failures": 1,
            "class": "product_regression", "confidence": "medium", "issue": "#1",
            "verification": "rerun ltp", "cases": ["fsx01"],
        }])
        result = fc.aggregate(full_manifest(), [
            fragment("fast"), fragment("integration"), fragment("daily"),
            fragment("fuse"), ltp, fragment("csi"), fragment("perf-benchmark"),
        ])
        self.assertEqual(result["verdict"], "NO-GO")
        self.assertEqual(result["ltp"]["stats"]["failed"], 1)
        self.assertEqual(result["cases"][0]["case"], "fsx01")
        self.assertEqual(result["groups"][0]["id"], "g-fsx")


class ReportTest(unittest.TestCase):
    def _aggregate(self, **overrides):
        fragments = [
            fragment("fast"), fragment("integration"), fragment("daily"),
            fragment("fuse"), fragment("ltp"), fragment("csi"),
            fragment("perf-benchmark", performance={
                "status": "passed", "gate_mode": "report_only",
                "metadata": [{
                    "item": "Create file", "value": 21000.0, "value_unit": "ops/s",
                    "avg_cost_ms": 1.9, "p50_ms": 2.0, "p95_ms": 4.0, "p99_ms": 4.0,
                    "max_ms": 20.0, "samples": 200000, "errors": 0,
                }],
                "fio": [{
                    "item": "Sequential write 64KB", "speed_gib_s": 1.7, "iops": 28000.0,
                    "avg_cost_ms": 9.0, "p50_ms": 8.9, "p95_ms": 10.5, "p99_ms": 11.0,
                    "max_ms": 18.0, "samples": 262144, "errors": 0,
                }],
            }),
        ]
        return fc.aggregate(full_manifest(), fragments)

    def test_go_report_matches_full_chain_skeleton(self):
        text, meta = report.render(self._aggregate(), {})
        self.assertEqual(meta["verdict"], "GO")
        self.assertEqual(report.validate_document(text, meta["date"]), [])
        for heading in ("## Quality conclusion", "## Test results", "## Follow-up"):
            self.assertIn(heading, text)
        self.assertNotIn("## Failures and attribution", text)
        self.assertIn("### Profile summary", text)
        self.assertIn("### Performance", text)
        self.assertIn("> [!TIP]", text)

    def _perf_row(self, text, item):
        for line in text.splitlines():
            if line.startswith("| %s |" % item):
                return [cell.strip() for cell in line.strip("|").split("|")]
        self.fail("no %s row in the report" % item)

    def test_perf_verdicts_are_computed_from_the_baseline(self):
        # The lane writes measured values only, so the report chain owns the
        # baseline columns, the average cost column and the row verdict.
        baseline = {
            "metadata": [{"item": "Create file", "value": 21500.0, "p99_ms": 4.0}],
            "fio": [{"item": "Sequential write 64KB", "speed_gib_s": 2.2, "p99_ms": 11.0}],
        }
        text, meta = report.render(self._aggregate(), baseline)
        self.assertEqual(report.validate_document(text, meta["date"]), [])
        metadata = self._perf_row(text, "Create file")
        self.assertEqual(metadata[1], "21000.0 ops/s")
        self.assertEqual(metadata[2], "1.9")
        self.assertEqual(metadata[-4], "-2.3%")
        self.assertEqual(metadata[-1], "pass")
        fio = self._perf_row(text, "Sequential write 64KB")
        self.assertEqual(fio[-4], "-22.7%")
        self.assertEqual(fio[-1], "fail")

    def test_perf_rows_without_a_baseline_stay_unknown(self):
        text, meta = report.render(self._aggregate(), {})
        self.assertEqual(self._perf_row(text, "Create file")[-1], "unknown")
        self.assertEqual(self._perf_row(text, "Sequential write 64KB")[-1], "unknown")

    def test_failed_profile_renders_attribution_and_no_go(self):
        fragments = [
            fragment("fast"), fragment("integration", status="failed",
                     cases=[{
                         "case": "follower_runtime_test", "suite": "cargo",
                         "status": "FAIL", "error": "assertion failed",
                         "group": "g-follower",
                     }],
                     groups=[{
                         "id": "g-follower", "profiles": ["integration"],
                         "hypothesis": "stale master address", "recommendation": "fix routing",
                         "unique_failures": 1, "class": "product_regression",
                         "confidence": "high", "issue": "#42",
                         "verification": "rerun integration", "cases": ["follower_runtime_test"],
                     }]),
            fragment("daily"), fragment("fuse"), fragment("ltp"),
            fragment("csi"), fragment("perf-benchmark"),
        ]
        aggregate = fc.aggregate(full_manifest(), fragments)
        text, meta = report.render(aggregate, {})
        self.assertEqual(meta["verdict"], "NO-GO")
        self.assertEqual(report.validate_document(text, meta["date"]), [])
        self.assertIn("## Failures and attribution", text)
        self.assertIn("#### g-follower", text)
        self.assertIn("Attribution coverage: **1/1 (100.0%)**", text)
        self.assertIn("> [!CAUTION]", text)

    def test_report_never_publishes_paths_or_run_ids(self):
        aggregate = self._aggregate()
        aggregate["profiles"][0]["cases"] = [{
            "case": "bad_case", "suite": "ltp:fsx", "status": "FAIL",
            "error": "open /data/secret/run-20261208_012057 failed",
            "group": "g-bad",
        }]
        text, meta = report.render(aggregate, {})
        self.assertEqual(report.validate_document(text, meta["date"]), [])
        self.assertNotIn("/data/secret", text)
        self.assertNotIn("20261208_012057", text)


if __name__ == "__main__":
    unittest.main()
