import importlib.util
import json
import os
import re
import shutil
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SPEC = importlib.util.spec_from_file_location(
    "nextest_merge", os.path.join(ROOT, "lanes", "nextest_merge.py")
)
nextest_merge = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(nextest_merge)


def summary(total, passed, failed, skipped=0):
    return {
        "total_tests": total,
        "passed_tests": passed,
        "failed_tests": failed,
        "skipped_tests": skipped,
    }


CASE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}$")
GROUP_ID_RE = re.compile(r"^g-[a-z0-9][a-z0-9._-]{0,60}$")

# The crate path, the thread name and the compared addresses are what a public
# report may not quote, so the bodies are shaped the way nextest writes them.
JUNIT = """<?xml version="1.0" encoding="UTF-8"?>
<testsuites name="nextest-run" tests="3" failures="2">
  <testsuite name="curvine-proto" tests="2" failures="1">
    <testcase name="round_trip" classname="curvine-proto" time="0.1">
      <failure message="test failed">thread &#39;round_trip&#39; (33867) panicked at crates/common/curvine-proto/tests/proto_pipeline_test.rs:73:5:
assertion `left == right` failed
  left: "192.168.1.2"
 right: "192.0.2.2"
note: run with `RUST_BACKTRACE=1` environment variable</failure>
    </testcase>
    <testcase name="ok" classname="curvine-proto" time="0.1"/>
  </testsuite>
  <testsuite name="curvine-raft" tests="1" failures="1">
    <testcase name="lib::leader_step_down" classname="curvine-raft" time="0.2">
      <failure message="test failed">Error: NotLeaderMaster( (curvine-master/src/master.rs:159) )
</failure>
    </testcase>
  </testsuite>
</testsuites>
"""

FAILED_SUMMARY = dict(
    summary(3, 1, 2),
    test_cases=[
        {"package": "curvine-proto", "test_file": "proto_pipeline_test",
         "test_case": "round_trip", "status": "FAILED"},
        {"package": "curvine-raft", "test_file": "lib",
         "test_case": "leader_step_down", "status": "FAILED"},
        {"package": "curvine-proto", "test_file": "proto_pipeline_test",
         "test_case": "ok", "status": "PASSED"},
    ],
)
MIXED_CLASSIFICATION = {
    "known": 1, "new": 1,
    "known_cases": ["curvine-proto::proto_pipeline_test::round_trip"],
    "new_cases": ["curvine-raft::lib::leader_step_down"],
    "stale_entries": [],
}


class JunitTest(unittest.TestCase):
    def test_names_are_unescaped_and_counted(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "junit.xml")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(JUNIT)
            bodies, failures = nextest_merge.junit_failures(path)
        self.assertEqual(failures, 2)
        self.assertEqual(sorted(bodies), ["lib::leader_step_down", "round_trip"])
        self.assertIn("thread 'round_trip'", bodies["round_trip"])

    def test_a_missing_report_is_not_a_failure(self):
        self.assertEqual(nextest_merge.junit_failures("/nonexistent/junit.xml"),
                         ({}, None))

    def test_the_rerun_body_is_the_attempt_whose_verdict_stands(self):
        junit = (
            '<testsuites><testsuite name="curvine-server::serving_gate_failover_test"'
            ' tests="1" failures="1">\n'
            '  <testcase name="abrupt_failover"'
            ' classname="curvine-server::serving_gate_failover_test">\n'
            '    <failure message="first">thread \'abrupt_failover\' (1) panicked'
            ' at t.rs:1:1:\nstatus never succeeded\ndaemon 2 log tail:\n'
            '2026/12/13 18:56:15.327 ERROR old daemon line</failure>\n'
            '    <rerunFailure message="final">thread \'abrupt_failover\' (3)'
            ' panicked at t.rs:258:9:\nthe failover never rejected a write\n'
            'note: run with RUST_BACKTRACE=1\ndaemon 4 log tail:\n'
            '2026/12/13 18:56:55.320 ERROR new daemon line</rerunFailure>\n'
            '  </testcase>\n'
            '</testsuite></testsuites>\n'
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "junit.xml")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(junit)
            bodies, failures = nextest_merge.junit_failures(path)
        self.assertEqual(failures, 1)
        self.assertIn("the failover never rejected a write", bodies["abrupt_failover"])
        self.assertNotIn("status never succeeded", bodies["abrupt_failover"])
        verdict = nextest_merge.classify(
            dict(summary(1, 0, 1), test_cases=[{
                "package": "curvine-server",
                "test_file": "serving_gate_failover_test",
                "test_case": "abrupt_failover",
                "status": "FAILED",
            }]),
            {"known": 1, "new": 0},
            1,
            (bodies, failures),
            "nextest:ci",
        )
        self.assertEqual(verdict["failed_cases"][0]["error"],
                         "the failover never rejected a write")
        # The context for the analyst carries the final attempt's line and is
        # cut at the daemon tail, so the corrupt first attempt cannot leak in.
        detail = verdict["contexts"][
            "curvine-server::serving_gate_failover_test::abrupt_failover"]
        self.assertEqual(detail["context"], ["the failover never rejected a write"])


class CaseEvidenceTest(unittest.TestCase):
    def verdict(self, junit=True, suite_name="nextest:ci"):
        payload = None
        if junit:
            with tempfile.TemporaryDirectory() as tmp:
                path = os.path.join(tmp, "junit.xml")
                with open(path, "w", encoding="utf-8") as handle:
                    handle.write(JUNIT)
                payload = nextest_merge.junit_failures(path)
        return nextest_merge.classify(FAILED_SUMMARY, MIXED_CLASSIFICATION, 100,
                                      payload, suite_name)

    def test_every_failed_case_carries_a_key_error(self):
        verdict = self.verdict()
        cases = {item["case"]: item for item in verdict["failed_cases"]}
        self.assertEqual(sorted(cases), [
            "curvine-proto::proto_pipeline_test::round_trip",
            "curvine-raft::lib::leader_step_down",
        ])
        self.assertEqual(cases["curvine-proto::proto_pipeline_test::round_trip"]["error"],
                         "assertion left right failed")
        self.assertEqual(cases["curvine-raft::lib::leader_step_down"]["error"],
                         "Error: NotLeaderMaster")
        for case in verdict["failed_cases"]:
            self.assertTrue(CASE_NAME_RE.match(case["case"]), case["case"])
            self.assertTrue(GROUP_ID_RE.match(case["group"]), case["group"])
            self.assertEqual(case["suite"], "nextest:ci")

    def test_the_log_side_count_is_reported_for_reconciliation(self):
        self.assertEqual(self.verdict()["source_failed"], 2)
        self.assertIsNone(self.verdict(junit=False)["source_failed"])

    def test_a_package_groups_known_and_new_cases_apart(self):
        verdict = self.verdict()
        groups = {group["id"]: group for group in verdict["groups"]}
        self.assertEqual(len(groups), 2)
        proto = groups["g-nextest-curvine-proto"]
        self.assertEqual(proto["class"], "pre_existing_failure")
        self.assertEqual(proto["confidence"], "high")
        self.assertEqual(proto["cases"],
                         ["curvine-proto::proto_pipeline_test::round_trip"])
        raft = groups["g-nextest-curvine-raft"]
        self.assertEqual(raft["class"], "unknown_failure")
        self.assertEqual(raft["confidence"], "low")
        self.assertIn("curvine-raft reports 1 failing tests", raft["hypothesis"])
        self.assertTrue(raft["recommendation"])

    def test_a_run_without_failures_has_no_case_detail(self):
        verdict = nextest_merge.classify(summary(3, 3, 0), {}, 0)
        self.assertEqual(verdict["failed_cases"], [])
        self.assertEqual(verdict["groups"], [])


class ClassifyTest(unittest.TestCase):
    def test_clean_run_passes(self):
        verdict = nextest_merge.classify(summary(10, 10, 0), {}, 0)
        self.assertEqual(verdict["status"], "passed")
        self.assertIsNone(verdict["reason"])
        self.assertEqual(verdict["new"], 0)

    def test_known_only_failures_pass(self):
        verdict = nextest_merge.classify(
            summary(10, 9, 1), {"known": 1, "new": 0}, 100
        )
        self.assertEqual(verdict["status"], "passed")
        self.assertEqual(verdict["known"], 1)

    def test_new_failure_fails(self):
        verdict = nextest_merge.classify(
            summary(10, 9, 1), {"known": 0, "new": 1}, 100
        )
        self.assertEqual(verdict["status"], "failed")
        self.assertEqual(verdict["reason"], "test_failures")

    def test_unclassified_failure_fails(self):
        verdict = nextest_merge.classify(
            summary(10, 8, 2), {"known": 1, "new": 0}, 100
        )
        self.assertEqual(verdict["status"], "failed")
        self.assertEqual(verdict["reason"], "test_failures")

    def test_missing_summary_is_harness_failure(self):
        verdict = nextest_merge.classify({}, {"known": 0, "new": 0}, 101)
        self.assertEqual(verdict["status"], "failed")
        self.assertEqual(verdict["reason"], "test_harness_failed")
        self.assertIsNone(verdict["success_rate"])

    def test_harness_exit_with_no_known_failures_fails(self):
        verdict = nextest_merge.classify(summary(10, 10, 0), {}, 101)
        self.assertEqual(verdict["status"], "failed")
        self.assertEqual(verdict["reason"], "test_harness_failed")

    def test_success_rate_is_normalized(self):
        verdict = nextest_merge.classify(
            dict(summary(4, 3, 1), success_rate=75.0), {"known": 1, "new": 0}, 100
        )
        self.assertAlmostEqual(verdict["success_rate"], 0.75)


class ApplyToRunTest(unittest.TestCase):
    def _verdict(self, status, reason=None, known=0, new=0):
        return {
            "status": status,
            "reason": reason,
            "counts": {"total": 4, "passed": 3, "failed": 1, "skipped": 0},
            "success_rate": 0.75,
            "known": known,
            "new": new,
            "stale": 0,
            "has_summary": True,
        }

    def _run(self, status="passed"):
        return {
            "status": status,
            "failure_attribution": None,
            "suites": [],
            "artifacts": [],
        }

    def test_known_only_marks_run_green(self):
        run = self._run()
        status = nextest_merge.apply_to_run(
            run, self._verdict("passed", known=1), "nextest:ci", "r.json", "run.log", 5
        )
        self.assertEqual(status, "known_failures")
        self.assertEqual(run["status"], "known_failures")
        self.assertIsNone(run["failure_attribution"])
        self.assertEqual(run["suites"][0]["classification"]["known"], 1)

    def test_clean_run_stays_passed(self):
        run = self._run()
        nextest_merge.apply_to_run(
            run, self._verdict("passed"), "nextest:ci", "r.json", "run.log", 5
        )
        self.assertEqual(run["status"], "passed")

    def test_new_failure_attributes_to_tests_phase(self):
        run = self._run()
        nextest_merge.apply_to_run(
            run,
            self._verdict("failed", "test_failures", known=0, new=1),
            "nextest:ci",
            "r.json",
            "run.log",
            5,
        )
        self.assertEqual(run["status"], "failed")
        self.assertEqual(run["failure_attribution"]["phase"], "tests")
        self.assertEqual(run["failure_attribution"]["reason"], "test_failures")

    def test_existing_failure_status_is_preserved(self):
        run = self._run("deploy_failed")
        nextest_merge.apply_to_run(
            run, self._verdict("failed", "test_failures", new=1),
            "nextest:ci", "r.json", "run.log", 5,
        )
        self.assertEqual(run["status"], "deploy_failed")
        self.assertEqual(len(run["suites"]), 1)

    def test_the_aborted_seed_is_replaced_by_the_verdict(self):
        # A container killed before the merge leaves the seeded aborted file;
        # reaching the merge means the suite verdict is real.
        run = self._run("aborted")
        nextest_merge.apply_to_run(
            run, self._verdict("passed", known=1),
            "nextest:ci", "r.json", "run.log", 5,
        )
        self.assertEqual(run["status"], "known_failures")
        self.assertIsNone(run["failure_attribution"])

    def test_baseline_counts_become_risks(self):
        run = self._run()
        nextest_merge.apply_to_run(
            run, self._verdict("failed", "test_failures", known=2, new=1),
            "nextest:ci", "r.json", "run.log", 5,
        )
        self.assertEqual(len(run["risks"]), 2)
        self.assertTrue(run["risks"][0].startswith("2 nextest cases"))
        self.assertLessEqual(max(len(risk) for risk in run["risks"]), 160)

    def test_case_detail_and_groups_reach_the_run(self):
        run = self._run()
        verdict = self._verdict("failed", "test_failures", known=0, new=1)
        case = {"case": "pkg::lib::one", "suite": "nextest:ci", "status": "FAIL",
                "error": "assertion left right failed", "group": "g-nextest-pkg"}
        group = {"id": "g-nextest-pkg", "class": "unknown_failure", "layer": "product",
                 "confidence": "low", "hypothesis": "pkg reports 1 failing tests",
                 "recommendation": "rerun pkg and check it against the baseline",
                 "cases": ["pkg::lib::one"]}
        verdict.update({"failed_cases": [case], "groups": [group], "source_failed": 2})
        nextest_merge.apply_to_run(run, verdict, "nextest:ci", "r.json", "run.log", 5)
        self.assertEqual(run["suites"][0]["failed_cases"], [case])
        self.assertEqual(run["suites"][0]["counts"]["source_failed"], 2)
        self.assertEqual(run["failure_groups"], [group])

    def test_a_preexisting_group_is_not_duplicated(self):
        run = self._run()
        run["failure_groups"] = [{"id": "g-ltp-abc", "class": "environment"}]
        verdict = self._verdict("failed", "test_failures", known=1)
        verdict.update({
            "groups": [{"id": "g-ltp-abc", "class": "environment"},
                       {"id": "g-nextest-pkg", "class": "pre_existing_failure"}],
        })
        nextest_merge.apply_to_run(run, verdict, "nextest:ci", "r.json", "run.log", 5)
        self.assertEqual([group["id"] for group in run["failure_groups"]],
                         ["g-ltp-abc", "g-nextest-pkg"])


class MergeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.suite = os.path.join(self.tmp, "suites", "nextest_ci")
        os.makedirs(self.suite)
        self.run_json = os.path.join(self.tmp, "run.json")

    def _write(self, path, payload):
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)

    def test_known_only_merge_is_green_and_records_artifacts(self):
        self._write(os.path.join(self.suite, "test_summary.json"), summary(4, 3, 1))
        self._write(
            os.path.join(self.suite, "known_failures.json"),
            {"known": 1, "new": 0, "stale_entries": []},
        )
        self._write(os.path.join(self.suite, "run.log"), {})
        self._write(self.run_json, {"status": "passed", "suites": [], "artifacts": []})

        rc = nextest_merge.merge(self.suite, self.run_json, 1234, 100, "ci")

        self.assertEqual(rc, 0)
        with open(self.run_json, "r", encoding="utf-8") as handle:
            run = json.load(handle)
        self.assertEqual(run["status"], "known_failures")
        entry = run["suites"][0]
        self.assertEqual(entry["suite"], "nextest:ci")
        self.assertEqual(entry["classification"], {"known": 1, "new": 0, "stale": 0})
        self.assertIn(os.path.join("suites", "nextest_ci", "result.json"), run["artifacts"])
        result = json.load(open(os.path.join(self.suite, "result.json"), encoding="utf-8"))
        self.assertEqual(result["known_failures"], 1)
        self.assertEqual(result["new_failures"], 0)
        self.assertEqual(result["exit_code"], 100)

    def test_new_failure_merge_is_red(self):
        self._write(os.path.join(self.suite, "test_summary.json"), summary(4, 3, 1))
        self._write(os.path.join(self.suite, "known_failures.json"), {"known": 0, "new": 1})
        self._write(self.run_json, {"status": "passed", "suites": [], "artifacts": []})

        rc = nextest_merge.merge(self.suite, self.run_json, 10, 100, "ci")

        self.assertEqual(rc, 1)
        with open(self.run_json, "r", encoding="utf-8") as handle:
            run = json.load(handle)
        self.assertEqual(run["status"], "failed")
        self.assertEqual(run["failure_attribution"]["phase"], "tests")

    def test_missing_run_json_still_returns_verdict(self):
        self._write(os.path.join(self.suite, "test_summary.json"), summary(4, 4, 0))
        rc = nextest_merge.merge(self.suite, self.run_json, 10, 0, "ci")
        self.assertEqual(rc, 0)
        self.assertTrue(os.path.isfile(os.path.join(self.suite, "result.json")))

    def test_merge_publishes_case_detail_and_the_log_side_count(self):
        self._write(os.path.join(self.suite, "test_summary.json"), FAILED_SUMMARY)
        self._write(os.path.join(self.suite, "known_failures.json"), MIXED_CLASSIFICATION)
        with open(os.path.join(self.suite, "junit.xml"), "w", encoding="utf-8") as handle:
            handle.write(JUNIT)
        self._write(self.run_json, {"status": "passed", "suites": [], "artifacts": []})

        self.assertEqual(nextest_merge.merge(self.suite, self.run_json, 10, 100, "ci"), 1)
        with open(self.run_json, encoding="utf-8") as handle:
            run = json.load(handle)
        entry = run["suites"][0]
        self.assertEqual(len(entry["failed_cases"]), 2)
        self.assertEqual(entry["counts"]["source_failed"], 2)
        self.assertEqual(len(run["failure_groups"]), 2)
        self.assertIn(os.path.join("suites", "nextest_ci", "junit.xml"), run["artifacts"])
        self.assertIn(os.path.join("suites", "nextest_ci", "error_candidates.json"),
                      run["artifacts"])
        with open(os.path.join(self.suite, "error_candidates.json"),
                  encoding="utf-8") as handle:
            candidates = json.load(handle)
        self.assertEqual(candidates["suite"], "nextest:ci")
        self.assertEqual(
            candidates["cases"]["curvine-proto::proto_pipeline_test::round_trip"]
            ["context"][0], "assertion left right failed")


if __name__ == "__main__":
    unittest.main()
