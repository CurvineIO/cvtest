import importlib.util
import json
import os
import shutil
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


agg = load("aggregate_runs", os.path.join(ROOT, "tools", "aggregate_runs.py"))

STARTED = "2026-12-08T01:20:57Z"


def run_doc(status="passed", suite="ltp:posix-cv-smoke", started=STARTED,
            preflight="passed", leftovers=(0, 0), failed=0):
    return {
        "schema_version": 3,
        "status": status,
        "started_at": started,
        "finished_at": "2026-12-08T01:58:49Z",
        "deploy": [{"name": "preflight", "status": preflight, "duration_ms": 2}],
        "suites": [{
            "tool": suite.split(":", 1)[0],
            "suite": suite,
            "status": "failed" if failed or status == "failed" else "passed",
            "json_path": "suites/%s/result.json" % suite.replace(":", "_"),
            "counts": {"total": 10, "passed": 10 - failed, "failed": failed,
                       "skipped": 0},
            "duration_ms": 5000,
        }],
        "cleanup": {"processes_left": leftovers[0], "mounts_left": leftovers[1]},
    }


class ProfileRowTest(unittest.TestCase):
    def test_passed_run_maps_to_a_passing_row(self):
        row = agg.profile_row(run_doc(), "/runs/20261208_012057-p1-main")
        self.assertEqual(row["name"], "ltp:posix-cv-smoke")
        self.assertEqual(row["preflight"], "PASS")
        self.assertEqual(row["result"], "PASS")
        self.assertEqual(row["class"], "passed")
        self.assertEqual(row["cleanup"], "PASSED")
        self.assertEqual(row["duration_ms"], 5002)

    def test_known_failures_still_fail_the_gate(self):
        row = agg.profile_row(run_doc(status="known_failures"), "/runs/x")
        self.assertEqual(row["result"], "FAIL")
        self.assertEqual(row["class"], "known_failures")

    def test_passed_run_with_a_failed_suite_fails_the_gate(self):
        # xfstests keeps the run status passed when every failure is known.
        row = agg.profile_row(run_doc(failed=5), "/runs/x")
        self.assertEqual(row["result"], "FAIL")
        self.assertEqual(row["class"], "known_failures")

    def test_deploy_failure_is_reported_as_a_failed_row(self):
        row = agg.profile_row(run_doc(status="deploy_failed"), "/runs/x")
        self.assertEqual(row["result"], "FAIL")
        self.assertEqual(row["class"], "deploy_failed")

    def test_missing_preflight_is_not_recorded(self):
        run = run_doc()
        run["deploy"] = []
        self.assertEqual(agg.profile_row(run, "/runs/x")["preflight"], "NOT_RECORDED")

    def test_failed_preflight_and_leftovers(self):
        run = run_doc(status="failed", preflight="failed", leftovers=(0, 1))
        row = agg.profile_row(run, "/runs/x")
        self.assertEqual(row["preflight"], "FAIL")
        self.assertEqual(row["cleanup"], "FAILED")

    def test_run_without_suites_falls_back_to_the_directory(self):
        run = run_doc()
        run["suites"] = []
        self.assertEqual(agg.profile_row(run, "/runs/20261208_012057-p1-main")["name"],
                         "20261208_012057-p1-main")

    def test_profile_without_stage_durations_uses_wall_clock_span(self):
        run = run_doc(status="passed")
        run["deploy"] = []
        run["suites"] = []
        run["started_at"] = "2026-12-14T19:20:16Z"
        run["finished_at"] = "2026-12-14T21:10:36Z"
        row = agg.profile_row(run, "/runs/jobs/perf/perf")
        self.assertEqual(row["name"], "perf")
        self.assertEqual(row["duration_ms"], 6620000)

    def test_unusable_wall_clock_timestamps_stay_zero(self):
        run = run_doc(status="passed")
        run["deploy"] = []
        run["suites"] = []
        run["started_at"] = "not-a-time"
        self.assertEqual(agg.profile_row(run, "/runs/x")["duration_ms"], 0)

    def test_negative_wall_clock_span_is_clamped_to_zero(self):
        run = run_doc(status="passed")
        run["deploy"] = []
        run["suites"] = []
        run["started_at"] = "2026-12-14T21:10:36Z"
        run["finished_at"] = "2026-12-14T19:20:16Z"
        self.assertEqual(agg.profile_row(run, "/runs/x")["duration_ms"], 0)

    def test_a_build_failure_record_is_still_named_after_its_run(self):
        run = run_doc(status="build_failed")
        run["suites"] = []
        row = agg.profile_row(run, "/runs/20261208_012057-p1-main/build-failure")
        self.assertEqual(row["name"], "20261208_012057-p1-main")


class MergeTest(unittest.TestCase):
    def test_worst_status_and_time_span_win(self):
        first = run_doc(status="passed", started="2026-12-08T01:00:00Z")
        first["finished_at"] = "2026-12-08T01:30:00Z"
        second = run_doc(status="failed", started="2026-12-08T02:00:00Z")
        second["finished_at"] = "2026-12-08T02:10:00Z"
        merged = agg.merge([("/runs/a", first), ("/runs/b", second)])
        self.assertEqual(merged["status"], "failed")
        self.assertEqual(merged["started_at"], "2026-12-08T01:00:00Z")
        self.assertEqual(merged["finished_at"], "2026-12-08T02:10:00Z")
        self.assertEqual(len(merged["profiles"]), 2)

    def test_deploy_detail_is_dropped_in_favour_of_profiles(self):
        merged = agg.merge([("/runs/a", run_doc())])
        self.assertEqual(merged["deploy"], [])

    def test_duplicate_profiles_get_a_suffix(self):
        runs = [("/runs/%d" % i, run_doc(started="2026-12-08T0%d:00:00Z" % i)) for i in (1, 2, 3)]
        names = [row["name"] for row in agg.merge(runs)["profiles"]]
        self.assertEqual(names, ["ltp:posix-cv-smoke", "ltp:posix-cv-smoke-2",
                                 "ltp:posix-cv-smoke-3"])

    def test_suites_keep_their_own_run_directory(self):
        merged = agg.merge([("/runs/a", run_doc()), ("/runs/b", run_doc(suite="ltp:posix-io"))])
        self.assertEqual([entry["suite"] for entry in merged["suites"]],
                         ["ltp:posix-cv-smoke", "ltp:posix-io"])
        self.assertTrue(os.path.isabs(merged["suites"][0]["run_dir"]))

    def test_cleanup_counts_are_summed(self):
        merged = agg.merge([
            ("/runs/a", run_doc(leftovers=(1, 0))),
            ("/runs/b", run_doc(leftovers=(0, 2))),
        ])
        self.assertEqual(merged["cleanup"], {"processes_left": 1, "mounts_left": 2})

    def test_attribution_and_build_are_carried_once(self):
        first = run_doc()
        first["failure_attribution"] = {"phase": "tests", "reason": "test_failures"}
        first["build"] = {"commit": "a" * 40}
        merged = agg.merge([("/runs/a", first), ("/runs/b", run_doc())])
        self.assertEqual(merged["failure_attribution"]["reason"], "test_failures")
        self.assertEqual(merged["build"]["commit"], "a" * 40)

    def test_failure_groups_merge_by_id_and_union_cases(self):
        first = run_doc()
        first["failure_groups"] = [{
            "id": "g-eio", "class": "pre_existing_failure", "confidence": "medium",
            "hypothesis": "first hypothesis", "cases": ["ftest01"],
        }]
        second = run_doc(suite="ltp:fs-jfs")
        second["failure_groups"] = [{
            "id": "g-eio", "layer": "product", "hypothesis": "second hypothesis",
            "cases": ["ftest01", "ftest02"],
        }]
        merged = agg.merge([("/runs/a", first), ("/runs/b", second)])
        self.assertEqual(len(merged["failure_groups"]), 1)
        group = merged["failure_groups"][0]
        self.assertEqual(group["hypothesis"], "first hypothesis")
        self.assertEqual(group["layer"], "product")
        self.assertEqual(group["cases"], ["ftest01", "ftest02"])

    def test_risks_are_unioned_and_capped(self):
        first = run_doc()
        first["risks"] = ["risk one"]
        second = run_doc(started="2026-12-08T02:00:00Z")
        second["risks"] = ["risk one", "risk two"]
        merged = agg.merge([("/runs/a", first), ("/runs/b", second)])
        self.assertEqual(merged["risks"], ["risk one", "risk two"])

    def test_performance_rows_are_collected_into_one_block(self):
        first = run_doc(suite="ltp:posix-cv-smoke")
        first["performance"] = {
            "status": "passed",
            "gate_mode": "report_only",
            "context": {"threads": 16},
            "metadata": [{"item": "Create file", "value": 1000.0}],
            "fio": [],
        }
        second = run_doc(suite="ltp:fs-jfs")
        second["performance"] = {
            "status": "degraded",
            "gate_mode": "blocking",
            "metadata": [],
            "fio": [{"item": "Sequential write 64KB", "speed_gib_s": 0.9}],
        }
        merged = agg.merge([("/runs/a", first), ("/runs/b", second)])
        perf = merged["performance"]
        self.assertEqual(perf["status"], "degraded")
        self.assertEqual(perf["gate_mode"], "blocking")
        self.assertEqual(perf["context"], {"threads": 16})
        self.assertEqual([row["item"] for row in perf["metadata"]], ["Create file"])
        self.assertEqual([row["item"] for row in perf["fio"]], ["Sequential write 64KB"])

    def test_a_skipped_benchmark_does_not_hide_a_measured_one(self):
        first = run_doc(suite="ltp:posix-cv-smoke")
        first["performance"] = {"status": "not_run", "metadata": [], "fio": []}
        second = run_doc(suite="ltp:fs-jfs")
        second["performance"] = {"status": "passed", "metadata": [
            {"item": "Create file", "value": 1000.0}], "fio": []}
        merged = agg.merge([("/runs/a", first), ("/runs/b", second)])
        self.assertEqual(merged["performance"]["status"], "passed")
        self.assertEqual(len(merged["performance"]["metadata"]), 1)

    def test_no_performance_block_stays_absent(self):
        merged = agg.merge([("/runs/a", run_doc())])
        self.assertNotIn("performance", merged)

    def test_expected_suites_are_unioned(self):
        first = run_doc()
        first["suites_expected"] = ["ltp:posix-cv-smoke", "ltp:fsx"]
        second = run_doc(suite="ltp:fsx")
        second["suites_expected"] = ["ltp:fsx", "ltp:io"]
        merged = agg.merge([("/runs/a", first), ("/runs/b", second)])
        self.assertEqual(merged["suites_expected"],
                         ["ltp:posix-cv-smoke", "ltp:fsx", "ltp:io"])

    def test_empty_input_is_an_error(self):
        with self.assertRaises(ValueError):
            agg.merge([])


class DiscoverTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _write(self, name, doc):
        run_dir = os.path.join(self.tmp, name)
        os.makedirs(run_dir)
        with open(os.path.join(run_dir, "run.json"), "w", encoding="utf-8") as handle:
            json.dump(doc, handle)
        return run_dir

    def test_only_directories_with_run_json(self):
        self._write("20261208_020000-p1-main", run_doc(started="2026-12-08T02:00:00Z"))
        self._write("20261208_010000-p1-main", run_doc(started="2026-12-08T01:00:00Z"))
        os.makedirs(os.path.join(self.tmp, "work"))
        os.makedirs(os.path.join(self.tmp, "build-failure"))
        found = agg.discover(self.tmp)
        self.assertEqual([os.path.basename(run_dir) for run_dir, _ in found],
                         ["20261208_010000-p1-main", "20261208_020000-p1-main"])

    def test_missing_root_is_empty(self):
        self.assertEqual(agg.discover(os.path.join(self.tmp, "nope")), [])

    def test_cli_writes_the_aggregate(self):
        self._write("20261208_010000-p1-main", run_doc())
        out = os.path.join(self.tmp, "aggregate.json")
        self.assertEqual(agg.main([self.tmp, "--out", out]), 0)
        with open(out, "r", encoding="utf-8") as handle:
            merged = json.load(handle)
        self.assertEqual(len(merged["profiles"]), 1)

    def test_nested_run_keeps_its_evidence_reachable(self):
        # The container writes run.json under runs/<id>/<id>/, so the profile
        # directory walked here is not the base of the suite paths.
        inner = os.path.join(self.tmp, "20261208_010000-p1-main", "20261208_010000-p1-main")
        suite_dir = os.path.join(inner, "suites", "ltp_posix-cv-smoke")
        os.makedirs(suite_dir)
        with open(os.path.join(inner, "run.json"), "w", encoding="utf-8") as handle:
            json.dump(run_doc(), handle)
        with open(os.path.join(suite_dir, "result.json"), "w", encoding="utf-8") as handle:
            json.dump({"status": "passed", "return_code": 3}, handle)
        out = os.path.join(self.tmp, "aggregate.json")
        self.assertEqual(agg.main([self.tmp, "--out", out]), 0)
        with open(out, "r", encoding="utf-8") as handle:
            merged = json.load(handle)
        self.assertEqual(merged["suites"][0]["run_dir"], inner)
        details = agg.report._suite_details(merged, inner)
        self.assertEqual(details[0]["return_code"], 3)

    def test_cli_reports_nothing_to_merge(self):
        empty = os.path.join(self.tmp, "empty")
        os.makedirs(empty)
        self.assertEqual(agg.main([empty, "--out", os.path.join(empty, "agg.json")]), 1)


class ReportContractTest(unittest.TestCase):
    def test_aggregate_output_still_validates_as_a_report(self):
        runs = [("/runs/a", run_doc()), ("/runs/b", run_doc(status="known_failures"))]
        merged = agg.merge(runs)
        text, meta = agg.report.render(merged, "/runs", merged["profiles"])
        self.assertEqual([], agg.report.validate_document(text, meta["date"]))
        self.assertIn("### Module summary", text)
