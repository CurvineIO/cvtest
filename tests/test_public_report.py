import importlib.util
import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIXTURES = os.path.join(ROOT, "tests", "fixtures")


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


rpr = load("render_public_report", os.path.join(ROOT, "tools", "render_public_report.py"))
pub = load("publish_public_report", os.path.join(ROOT, "tools", "publish_public_report.py"))

STARTED = "2026-12-08T01:20:57Z"
IMAGE = "curvine/curvine-tests@sha256:" + "b" * 64
COMMIT = "a" * 40
HOSTNAME = "secret-host-123"


def write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(data, handle)


def suite(tool, name, status, counts, result=None, classified=None, duration_ms=1000,
          failed_cases=None):
    entry = {
        "tool": tool,
        "name": name,
        "status": status,
        "counts": counts,
        "result": result,
        "classified": classified,
        "duration_ms": duration_ms,
    }
    if failed_cases is not None:
        entry["failed_cases"] = failed_cases
    return entry


def make_run(tmp, status="passed", suites=None, deploy=None, attribution=None,
             cleanup=None, started=STARTED, include_build=True):
    run_dir = os.path.join(tmp, "run")
    os.makedirs(run_dir)
    entries = []
    for item in suites or []:
        rel = os.path.join("suites", "%s_%s" % (item["tool"], item["name"]), "result.json")
        if item["result"] is not None:
            write_json(os.path.join(run_dir, rel), item["result"])
        if item["classified"] is not None:
            write_json(os.path.join(run_dir, os.path.dirname(rel), "known_failures.json"),
                       item["classified"])
        entries.append({
            "tool": item["tool"],
            "suite": "%s:%s" % (item["tool"], item["name"]),
            "status": item["status"],
            "json_path": rel.replace(os.sep, "/"),
            "log_path": rel.replace(os.sep, "/").replace("result.json", "run.log"),
            "counts": item["counts"],
            "success_rate": item.get("success_rate", 0.0),
            "duration_ms": item.get("duration_ms", 1000),
            "failed_cases": item.get("failed_cases", []),
        })
    run = {
        "schema_version": 2,
        "run_id": "20261208_012057-p1-main",
        "started_at": started,
        "finished_at": "2026-12-08T01:21:35Z",
        "status": status,
        "host": {
            "os": "Rocky Linux 9.3",
            "kernel": "6.8.0-149-generic",
            "arch": "x86_64",
            "user": "root",
            "cvtest_version": "unknown",
            "hostname": HOSTNAME,
        },
        "deploy": deploy if deploy is not None else [
            {"name": "preflight", "status": "passed", "duration_ms": 10},
            {"name": "deploy", "status": "passed", "duration_ms": 100},
            {"name": "readiness", "status": "passed", "duration_ms": 27600},
        ],
        "suites": entries,
        "failure_attribution": attribution,
        "cleanup": cleanup or {
            "processes_left": 0,
            "mounts_left": 0,
            "state_removed": False,
            "verified_at": "2026-12-08T01:21:35Z",
        },
        "artifacts": ["logs/deploy.log", "suites/nextest_ci-no-ufs/known_failures.json"],
    }
    if include_build:
        run["build"] = {
            "commit": COMMIT,
            "image": IMAGE,
            "toolchain": "rustc 1.98.1",
            "package_version": "main-aaaaaaa",
        }
    write_json(os.path.join(run_dir, "run.json"), run)
    return run_dir, run


LTP_OK = {
    "tool": "ltp",
    "suite": "posix-cv-smoke",
    "status": "completed",
    "return_code": 0,
    "passed_count": 53,
    "failed_count": 0,
    "total_count": 53,
    "test_cases": [{"name": "access01", "status": "PASSED"}],
}
LTP_FAIL = dict(LTP_OK, status="failed", return_code=1, passed_count=52, failed_count=1,
                test_cases=[{"name": "gf20", "status": "FAILED"}])
NEXTEST_FAILED = {
    "status": "failed",
    "counts": {"total": 4020, "passed": 4008, "failed": 12, "skipped": 0},
    "success_rate": 0.99,
    "duration_ms": 1922830,
    "exit_code": 100,
    "known_failures": 11,
    "new_failures": 1,
}
NEXTEST_KNOWN_ONLY = dict(NEXTEST_FAILED, known_failures=12, new_failures=0)


def classified(known, new):
    known_cases = ["pkg::test_file::test_%02d" % index for index in range(known)]
    new_cases = ["pkg::test_file::new_%02d" % index for index in range(new)]
    return {
        "failed": known + new,
        "known": known,
        "new": new,
        "known_cases": known_cases,
        "new_cases": new_cases,
        "stale_entries": [],
    }


PERF_BASELINE = {
    "schema_version": 1,
    "collected_at": "2026-10-05",
    "metadata": [{"item": "Create file", "value": 1000.0, "value_unit": "ops/s",
                  "p99_ms": 12.0}],
    "fio": [{"item": "Sequential write 64KB", "speed_gib_s": 1.0, "p99_ms": 20.0}],
}


def performance(value=1000.0, speed=1.0, p99=12.0, gate_mode="report_only",
                status="passed"):
    return {
        "status": status,
        "gate_mode": gate_mode,
        "context": {"threads": 16, "duration_seconds": 60, "mount": "curvine",
                    "fs_type": "fuse"},
        "metadata": [{"item": "Create file", "value": value, "value_unit": "ops/s",
                      "p99_ms": p99, "samples": 600, "errors": 0}],
        "fio": [{"item": "Sequential write 64KB", "speed_gib_s": speed,
                 "iops": 16000.0, "p99_ms": 20.0, "samples": 30, "errors": 0}],
    }


class RenderTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def render(self, run_dir, run):
        return rpr.render(run, run_dir)

    def assert_public(self, text):
        for needle in ("20261208_012057", HOSTNAME, COMMIT, "b" * 64, IMAGE,
                       "Rocky Linux", "/data/", "~/"):
            self.assertNotIn(needle, text)
        self.assertEqual([], rpr.validate_document(text))

    def test_passed_run_is_go_and_redacted(self):
        run_dir, run = make_run(self.tmp, suites=[
            suite("ltp", "posix-cv-smoke", "passed",
                  {"total": 53, "passed": 53, "failed": 0, "skipped": 0},
                  result=LTP_OK, duration_ms=9267),
        ])
        text, meta = self.render(run_dir, run)
        self.assertEqual("GO", meta["verdict"])
        self.assertIn("> [!TIP]", text)
        self.assertIn("tags: [container-lane, daily, go]", text)
        self.assertIn("| ltp:posix-cv-smoke | PASS | 53 | 53 | 0 | 0 | - | - | 9.3s |", text)
        self.assertNotIn("## Failures and attribution", text)
        self.assertIn("## Publication note", text)
        self.assertEqual([], rpr.validate_document(text, meta["date"]))
        self.assert_public(text)
        self.assertLessEqual(meta["bytes"], rpr.MAX_BYTES)

    def test_new_failure_is_no_go(self):
        run_dir, run = make_run(self.tmp, status="failed", suites=[
            suite("ltp", "posix-cv-smoke", "passed",
                  {"total": 53, "passed": 53, "failed": 0, "skipped": 0}, result=LTP_OK),
            suite("nextest", "ci-no-ufs", "failed",
                  {"total": 4020, "passed": 4008, "failed": 12, "skipped": 0},
                  result=NEXTEST_FAILED, classified=classified(11, 1),
                  duration_ms=1922830),
        ])
        text, meta = self.render(run_dir, run)
        self.assertEqual("NO-GO", meta["verdict"])
        self.assertIn("> [!CAUTION]", text)
        self.assertIn("tags: [container-lane, daily, no-go]", text)
        self.assertIn("pkg::test_file::new_00", text)
        self.assertIn("pkg::test_file::test_00", text)
        self.assertIn("| nextest:ci-no-ufs | FAIL | 4020 | 4008 | 12 | 0 | 11 | 1 | 32m03s |", text)
        self.assertIn("Open a product defect", text)
        self.assertEqual([], rpr.validate_document(text, meta["date"]))
        self.assert_public(text)

    def test_known_failures_only_is_no_go(self):
        run_dir, run = make_run(self.tmp, status="failed", suites=[
            suite("nextest", "ci-no-ufs", "failed",
                  {"total": 4020, "passed": 4008, "failed": 12, "skipped": 0},
                  result=NEXTEST_KNOWN_ONLY, classified=classified(12, 0)),
        ])
        text, meta = self.render(run_dir, run)
        self.assertEqual("NO-GO", meta["verdict"])
        self.assertIn("> [!CAUTION]", text)
        self.assertIn("tags: [container-lane, daily, no-go]", text)
        self.assertIn("12** known failures", text)
        self.assertIn("pre-existing", text)
        self.assertIn("## Failures and attribution", text)
        self.assertIn("Known failures", text)
        self.assertEqual([], rpr.validate_document(text, meta["date"]))
        self.assert_public(text)

    def test_known_only_nextest_with_passing_ltp_is_no_go(self):
        run_dir, run = make_run(self.tmp, status="failed", suites=[
            suite("ltp", "posix-cv-smoke", "passed",
                  {"total": 53, "passed": 53, "failed": 0, "skipped": 0}, result=LTP_OK),
            suite("nextest", "ci-no-ufs", "failed",
                  {"total": 4020, "passed": 4008, "failed": 12, "skipped": 0},
                  result=NEXTEST_KNOWN_ONLY, classified=classified(12, 0),
                  duration_ms=1922830),
        ])
        text, meta = self.render(run_dir, run)
        self.assertEqual("NO-GO", meta["verdict"])
        self.assertIn("| Container lane | Deploy completed and every suite passed | "
                      "1/2 suites passed, 0 skipped | FAIL |", text)
        self.assertIn("| Failures | No failed cases, known or new | "
                      "12 failed: 0 new, 12 known | FAIL |", text)
        self.assertIn("pre-existing", text)
        self.assertEqual([], rpr.validate_document(text, meta["date"]))
        self.assert_public(text)

    def test_inline_known_classification_still_blocks_go(self):
        inline = {"known_cases": ["generic/035", "generic/089"],
                  "new_cases": [], "stale_entries": ["generic/707"]}
        run_dir, run = make_run(self.tmp, status="known_failures", suites=[
            suite("xfstests", "generic", "passed",
                  {"total": 162, "passed": 107, "failed": 2, "skipped": 53},
                  result={"known_failures": inline}),
        ])
        text, meta = self.render(run_dir, run)
        self.assertEqual("NO-GO", meta["verdict"])
        self.assertIn("| xfstests:generic | FAIL | 162 | 107 | 2 | 53 | 2 | 0 |", text)
        self.assertIn("- generic/035", text)
        self.assertIn("pre-existing", text)
        self.assertEqual([], rpr.validate_document(text, meta["date"]))
        self.assert_public(text)

    def test_unclassified_failure_is_no_go_even_with_known_suite(self):
        run_dir, run = make_run(self.tmp, status="failed", suites=[
            suite("ltp", "posix-cv-smoke", "failed",
                  {"total": 53, "passed": 52, "failed": 1, "skipped": 0},
                  result=LTP_FAIL),
            suite("nextest", "ci-no-ufs", "failed",
                  {"total": 4020, "passed": 4008, "failed": 12, "skipped": 0},
                  result=NEXTEST_KNOWN_ONLY, classified=classified(12, 0),
                  duration_ms=1922830),
        ])
        text, meta = self.render(run_dir, run)
        self.assertEqual("NO-GO", meta["verdict"])
        self.assertIn("| Failures | No failed cases, known or new | "
                      "13 failed: 0 new, 12 known, 1 unclassified | FAIL |", text)
        self.assertEqual([], rpr.validate_document(text, meta["date"]))
        self.assert_public(text)

    def test_zero_known_failure_classification_is_no_go(self):
        run_dir, run = make_run(self.tmp, status="failed", suites=[
            suite("ltp", "posix-cv-smoke", "failed",
                  {"total": 53, "passed": 52, "failed": 1, "skipped": 0},
                  result=LTP_FAIL, classified=classified(0, 0)),
            suite("nextest", "ci-no-ufs", "failed",
                  {"total": 4020, "passed": 4008, "failed": 12, "skipped": 0},
                  result=NEXTEST_KNOWN_ONLY, classified=classified(12, 0),
                  duration_ms=1922830),
        ])
        text, meta = self.render(run_dir, run)
        self.assertEqual("NO-GO", meta["verdict"])
        self.assertIn("| Failures | No failed cases, known or new | "
                      "13 failed: 0 new, 12 known, 1 unclassified | FAIL |", text)
        self.assertEqual([], rpr.validate_document(text, meta["date"]))
        self.assert_public(text)

    def test_real_v3_fixture_renders_no_go_for_known_only(self):
        run_dir = os.path.join(self.tmp, "20261208_095727-p1-main")
        suite_dir = os.path.join(run_dir, "suites", "nextest_ci-no-ufs")
        os.makedirs(suite_dir)
        shutil.copy(os.path.join(FIXTURES, "run-v3-known-failures.json"),
                    os.path.join(run_dir, "run.json"))
        shutil.copy(os.path.join(FIXTURES, "nextest-result-v3.json"),
                    os.path.join(suite_dir, "result.json"))
        shutil.copy(os.path.join(FIXTURES, "known-failures-v3.json"),
                    os.path.join(suite_dir, "known_failures.json"))
        with open(os.path.join(run_dir, "run.json"), encoding="utf-8") as handle:
            run = json.load(handle)
        text, meta = self.render(run_dir, run)
        self.assertEqual("NO-GO", meta["verdict"])
        self.assertIn("**11** known failures", text)
        self.assertIn("pre-existing", text)
        self.assertIn("| Failures | No failed cases, known or new | "
                      "11 failed: 0 new, 11 known | FAIL |", text)
        self.assertEqual([], rpr.validate_document(text, meta["date"]))
        self.assert_public(text)

    def test_build_failure_is_no_go_and_hides_message(self):
        run_dir, run = make_run(
            self.tmp, status="build_failed", suites=[], deploy=[],
            attribution={"phase": "build", "reason": "build_failed",
                         "message": "failed at /data/secret on 10.1.2.3"})
        text, meta = self.render(run_dir, run)
        self.assertEqual("NO-GO", meta["verdict"])
        self.assertIn("No suites ran.", text)
        self.assertIn("| Build | Scoped build produced a usable dist | failed | FAIL |", text)
        self.assertIn("Phase: **build**. Reason: **build_failed**.", text)
        self.assertNotIn("/data/secret", text)
        self.assertNotIn("10.1.2.3", text)
        self.assertEqual([], rpr.validate_document(text, meta["date"]))
        self.assert_public(text)

    def test_deploy_failure_reports_phase_only(self):
        run_dir, run = make_run(
            self.tmp, status="deploy_failed", suites=[],
            deploy=[{"name": "readiness", "status": "failed", "duration_ms": 120000}],
            attribution={"phase": "readiness", "reason": "readiness_timeout",
                         "message": "curl /var/lib/curvine-cvtest/x 192.168.1.4"})
        text, meta = self.render(run_dir, run)
        self.assertEqual("NO-GO", meta["verdict"])
        self.assertIn("Phase: **readiness**. Reason: **readiness_timeout**.", text)
        self.assertNotIn("/var/lib", text)
        self.assertNotIn("192.168.1.4", text)
        self.assertEqual([], rpr.validate_document(text, meta["date"]))
        self.assert_public(text)

    def test_tests_phase_attribution_is_rendered(self):
        run_dir, run = make_run(
            self.tmp, status="failed", suites=[
                suite("nextest", "ci-no-ufs", "failed",
                      {"total": 4020, "passed": 4008, "failed": 12, "skipped": 0},
                      result=NEXTEST_FAILED, classified=classified(11, 1)),
            ],
            attribution={"phase": "tests", "reason": "test_failures",
                         "message": "nextest: /data/x 10.0.0.1"})
        text, meta = self.render(run_dir, run)
        self.assertEqual("NO-GO", meta["verdict"])
        self.assertIn("Phase: **tests**. Reason: **test_failures**.", text)
        self.assertIn("failed in the **tests** phase", text)
        self.assertNotIn("/data/x", text)
        self.assertEqual([], rpr.validate_document(text, meta["date"]))
        self.assert_public(text)

    def test_cleanup_leftovers_are_no_go(self):
        run_dir, run = make_run(self.tmp, cleanup={
            "processes_left": 1, "mounts_left": 0, "state_removed": False,
            "verified_at": "2026-12-08T01:21:35Z"}, suites=[
            suite("ltp", "posix-cv-smoke", "passed",
                  {"total": 53, "passed": 53, "failed": 0, "skipped": 0}, result=LTP_OK),
        ])
        text, meta = self.render(run_dir, run)
        self.assertEqual("NO-GO", meta["verdict"])
        self.assertIn("| Resource cleanup | No leftover processes or mounts | 1 processes / 0 mounts | FAIL |", text)
        self.assertEqual([], rpr.validate_document(text, meta["date"]))
        self.assert_public(text)

    def test_underscored_suite_names_survive_sanitizing(self):
        run_dir, run = make_run(self.tmp, suites=[
            suite("ltp", "fs_perms_simple", "passed",
                  {"total": 18, "passed": 18, "failed": 0, "skipped": 0},
                  result=dict(LTP_OK, suite="fs_perms_simple", total_count=18,
                              test_cases=[{"name": "chmod01", "status": "PASSED"}])),
        ])
        text, meta = self.render(run_dir, run)
        self.assertIn("| ltp:fs_perms_simple | PASS | 18 |", text)
        self.assertNotIn("unknown:unknown", text)
        self.assert_public(text)

    def test_profiles_add_a_summary_table(self):
        run_dir, run = make_run(self.tmp, status="known_failures", suites=[
            suite("ltp", "posix-cv-smoke", "passed",
                  {"total": 53, "passed": 53, "failed": 0, "skipped": 0}, result=LTP_OK),
            suite("nextest", "ci-no-ufs", "failed",
                  {"total": 4020, "passed": 4009, "failed": 11, "skipped": 0},
                  result=NEXTEST_KNOWN_ONLY, classified=classified(11, 0)),
        ])
        profiles = [
            {"name": "ltp:posix-cv-smoke", "preflight": "PASS", "result": "PASS",
             "duration_ms": 5000, "class": "passed", "cleanup": "PASSED"},
            {"name": "ltp:posix-io", "preflight": "PASS", "result": "FAIL",
             "duration_ms": 9000, "class": "known_failures", "cleanup": "PASSED"},
        ]
        text, meta = rpr.render(run, run_dir, profiles)
        self.assertIn("### Module summary", text)
        self.assertIn("| LTP | 2 | PASS | FAIL | 14.0s | known_failures | PASSED |", text)
        self.assertIn("Container lane **FAILED**; ran **2** profiles in **1** module, "
                      "**0** of **1** module passed.", text)
        self.assertIn("All **11** failures are pre-existing known-baseline failures", text)
        self.assertIn("| Modules | Every module and every suite passed | "
                      "0/1 modules passed | FAIL |", text)
        self.assertIn("| Failures | No failed cases, known or new | "
                      "11 failed: 0 new, 11 known | FAIL |", text)
        self.assertIn("The release decision is NO-GO because **11** known-baseline failures", text)
        self.assertIn("**1** of **1** module did not pass.", text)
        # The per-run deploy table would claim one profile covered every run.
        self.assertNotIn("### Deploy", text)
        self.assertEqual("NO-GO", meta["verdict"])
        self.assertEqual([], rpr.validate_document(text, meta["date"]))
        self.assert_public(text)

    def test_a_failed_profile_blocks_the_release_decision(self):
        run_dir, run = make_run(self.tmp, status="known_failures", suites=[
            suite("ltp", "posix-cv-smoke", "passed",
                  {"total": 53, "passed": 53, "failed": 0, "skipped": 0}, result=LTP_OK),
        ])
        profiles = [
            {"name": "ltp:posix-cv-smoke", "preflight": "PASS", "result": "PASS",
             "duration_ms": 5000, "class": "passed", "cleanup": "PASSED"},
            {"name": "ltp:posix-io", "preflight": "FAIL", "result": "FAIL",
             "duration_ms": 9000, "class": "deploy_failed", "cleanup": "FAILED"},
        ]
        text, meta = rpr.render(run, run_dir, profiles)
        self.assertEqual("NO-GO", meta["verdict"])
        self.assertIn("> [!CAUTION]", text)
        self.assertIn("**1** of **1** module did not pass", text)
        self.assertEqual([], rpr.validate_document(text, meta["date"]))
        self.assert_public(text)

    def test_repeated_case_names_are_listed_once(self):
        repeated = {"failed": 4, "known": 4, "new": 0,
                    "known_cases": ["pkg::a", "pkg::a", "pkg::b", "pkg::b"],
                    "new_cases": [], "stale_entries": []}
        run_dir, run = make_run(self.tmp, status="known_failures", suites=[
            suite("nextest", "ci-no-ufs", "failed",
                  {"total": 4020, "passed": 4016, "failed": 4, "skipped": 0},
                  result=NEXTEST_KNOWN_ONLY, classified=repeated),
        ])
        text, meta = self.render(run_dir, run)
        self.assertEqual(text.count("- pkg::a"), 1)
        self.assertIn("- pkg::b", text)
        self.assertIn("### Failed case reconciliation", text)
        self.assertIn("| nextest:ci-no-ufs | 4 | 2 | 2 |", text)
        self.assertEqual([], rpr.validate_document(text, meta["date"]))
        self.assert_public(text)

    def test_known_case_record_is_not_listed_as_new(self):
        case = "pkg::test_file::test_00"
        known_only = {"failed": 1, "known": 1, "new": 0,
                      "known_cases": [case], "new_cases": [], "stale_entries": []}
        failed = [{"case": case, "suite": "nextest:ci-no-ufs", "status": "FAIL",
                   "error": "snapshot marker missing", "group": "g-known-snapshot"}]
        run_dir, run = make_run(self.tmp, status="known_failures", suites=[
            suite("nextest", "ci-no-ufs", "failed",
                  {"total": 4020, "passed": 4019, "failed": 1, "skipped": 0},
                  result=NEXTEST_KNOWN_ONLY, classified=known_only,
                  failed_cases=failed),
        ])
        run["failure_groups"] = [{
            "id": "g-known-snapshot", "class": "pre_existing_failure",
            "layer": "product", "confidence": "high",
            "hypothesis": "snapshot marker is rebuilt after restart",
            "recommendation": "rerun the recovery test",
        }]
        text, meta = self.render(run_dir, run)
        self.assertIn("#### g-known-snapshot: 1 failed case (1 known)", text)
        self.assertIn("- Class: **pre_existing_failure**; layer: **product**; "
                      "confidence: **high**", text)
        self.assertIn("| Case | Baseline | Key error |", text)
        self.assertIn("| " + case + " | known | snapshot marker missing |", text)
        self.assertNotIn("### New failures", text)
        self.assertNotIn("### Known failures", text)
        self.assertEqual([], rpr.validate_document(text, meta["date"]))
        self.assert_public(text)

    def test_date_is_utc_start_date(self):
        run_dir, run = make_run(self.tmp, started="2026-12-07T18:30:00Z")
        _, meta = self.render(run_dir, run)
        self.assertEqual("2026-12-07", meta["date"])
        self.assertEqual("2026-12-07", rpr.report_date("2026-12-07T18:30:00"))

    def test_find_run_json_prefers_newest(self):
        older = os.path.join(self.tmp, "older")
        newer = os.path.join(self.tmp, "newer")
        os.makedirs(older)
        os.makedirs(newer)
        write_json(os.path.join(older, "run.json"), {"status": "passed"})
        write_json(os.path.join(newer, "run.json"), {"status": "failed"})
        os.utime(os.path.join(older, "run.json"), (1000, 1000))
        os.utime(os.path.join(newer, "run.json"), (2000, 2000))
        self.assertEqual(os.path.join(newer, "run.json"),
                         rpr.find_run_json(self.tmp))


GROUP_EIO = {
    "id": "g-ltp-eio",
    "class": "pre_existing_failure",
    "layer": "product",
    "confidence": "medium",
    "hypothesis": "Replay returns EIO on the journal path",
    "recommendation": "Rerun after the replay fix lands",
    "issue": "1701",
    "cases": ["fetch01", "fetch02"],
}


class AttributionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _render(self, failed_cases, groups=(GROUP_EIO,), risks=None):
        run_dir, run = make_run(self.tmp, status="failed", suites=[suite(
            "ltp", "posix-cv-smoke", "failed",
            {"total": 53, "passed": 51, "failed": 2, "skipped": 0, "source_failed": 3},
            result=LTP_FAIL, failed_cases=failed_cases)])
        run["failure_groups"] = list(groups)
        if risks is not None:
            run["risks"] = risks
        return rpr.render(run, run_dir)

    def test_timestamped_key_error_is_dropped(self):
        text, meta = self._render([
            {"case": "fetch01", "status": "FAILED",
             "error": "2026/12/13 18:56:15.327 WARN client session heartbeat",
             "group": "g-ltp-eio"},
        ])
        self.assertNotIn("18:56:15", text)
        self.assertIn("| fetch01 | unclassified | - |", text)
        self.assertEqual([], rpr.validate_document(text, meta["date"]))

    def test_failure_analysis_reaches_the_report(self):
        text, meta = self._render([
            {"case": "fetch01", "status": "FAILED", "error": "EIO on replay",
             "group": "g-ltp-eio"},
            {"case": "fetch02", "status": "FAILED", "error": "/data/secret/path leaked",
             "group": "g-ltp-eio"},
        ], risks=["Replay path still returns EIO"])
        self.assertEqual("NO-GO", meta["verdict"])
        self.assertIn("### Failure analysis", text)
        self.assertIn("#### g-ltp-eio: 2 failed cases (2 unclassified)", text)
        self.assertIn("- Class: **pre_existing_failure**; layer: **product**; "
                      "confidence: **medium**; issue: **1701**", text)
        self.assertIn("- Root cause: Replay returns EIO on the journal path", text)
        self.assertIn("- Recommendation: Rerun after the replay fix lands", text)
        self.assertIn("- Suite: **ltp:posix-cv-smoke**", text)
        self.assertIn("| Case | Baseline | Key error |", text)
        self.assertIn("| fetch01 | unclassified | EIO on replay |", text)
        self.assertIn("| fetch02 | unclassified | - |", text)
        self.assertNotIn("### New failures", text)
        self.assertNotIn("### Known failures", text)
        self.assertNotIn("### Failed case summary", text)
        self.assertNotIn("### Common root-cause groups", text)
        self.assertIn("| Suite | Reported failures | Source failures | Delta |", text)
        self.assertIn("| ltp:posix-cv-smoke | 2 | 3 | -1 |", text)
        self.assertIn("- Related issue: **1701**", text)
        self.assertIn("- Replay path still returns EIO", text)
        self.assertIn("| Failure attribution | "
                      "Every failed case record is assigned to a root-cause group "
                      "| 2/2 failed case records attributed; 1 root-cause group | PASS |", text)
        self.assertEqual([], rpr.validate_document(text, meta["date"]))
        self.assertNotIn("/data/", text)

    def test_ungrouped_case_fails_the_attribution_gate(self):
        text, _ = self._render([
            {"case": "fetch01", "status": "FAILED", "group": "g-ltp-eio"},
            {"case": "fetch02", "status": "FAILED"},
        ])
        self.assertIn("1/2 failed case records attributed; 1 root-cause group | FAIL |", text)
        self.assertIn("#### g-ltp-eio: 1 failed case (1 unclassified)", text)
        self.assertIn("### Unattributed failures", text)
        self.assertIn("| fetch02 | unclassified | - |", text)
        self.assertEqual(1, text.count("| fetch02 |"))

    def test_unpublishable_text_is_dropped_not_escaped(self):
        group = dict(GROUP_EIO, hypothesis="See http://example.com issue",
                     recommendation="Path /var/log/replay is involved")
        text, _ = self._render([
            {"case": "fetch01", "status": "FAILED", "error": "grep <b>hit</b>",
             "group": "g-ltp-eio"},
        ], groups=(group,), risks=["See https://example.com before rerunning"])
        self.assertNotIn("- Root cause:", text)
        self.assertNotIn("- Recommendation:", text)
        self.assertIn("| fetch01 | unclassified | - |", text)
        self.assertIn("No known risks were recorded.", text)
        self.assertEqual([], rpr.validate_document(text))

    def test_a_hex_blob_in_evidence_text_is_dropped(self):
        # 7+ hex characters with at least one letter is the shape of a commit or a
        # digest; FORBIDDEN only catches the exact 40 and 64 character forms.
        text, _ = self._render([
            {"case": "fetch01", "status": "FAILED",
             "error": "worker matched " + "c" * 64 + " on the journal",
             "group": "g-ltp-eio"},
        ])
        self.assertNotIn("c" * 64, text)
        self.assertIn("| fetch01 | unclassified | - |", text)

    def test_an_unlisted_mount_root_is_still_an_absolute_path(self):
        # The lane invents mount names, so the rule cannot list known roots.
        text, _ = self._render([
            {"case": "fetch01", "status": "FAILED",
             "error": "chown(/nvme1/acl01) returned errno 13", "group": "g-ltp-eio"},
        ])
        self.assertIn("| fetch01 | unclassified | - |", text)
        self.assertNotIn("/nvme1", text)

    def test_a_unit_slash_is_not_a_path(self):
        text, _ = self._render([
            {"case": "fetch01", "status": "FAILED", "error": "throughput under 10 GiB/s",
             "group": "g-ltp-eio"},
        ])
        self.assertIn("| fetch01 | unclassified | throughput under 10 GiB/s |", text)

    def test_no_evidence_keeps_every_attribution_block_absent(self):
        run_dir, run = make_run(self.tmp, status="failed", suites=[suite(
            "ltp", "posix-cv-smoke", "failed",
            {"total": 53, "passed": 51, "failed": 2, "skipped": 0},
            result=LTP_FAIL, failed_cases=[])])
        text, meta = rpr.render(run, run_dir)
        for heading in ("### Failure analysis", "### Unattributed failures",
                        "### Failed case summary", "### Common root-cause groups"):
            self.assertNotIn(heading, text)
        self.assertNotIn("| Failure attribution |", text)
        self.assertNotIn("- Related issue:", text)
        self.assertIn("| Suite | Reported failures | Case names | Delta |", text)
        self.assertEqual("NO-GO", meta["verdict"])
        self.assertEqual([], rpr.validate_document(text, meta["date"]))

    def test_empty_evidence_blocks_render_like_absent_ones(self):
        text, _ = self._render([], groups=[])
        self.assertNotIn("### Failure analysis", text)
        self.assertNotIn("| Failure attribution |", text)
        # _render always carries source_failed, so only the attribution blocks
        # disappear here; the reconciliation column switch is its own test.
        self.assertIn("| Suite | Reported failures | Source failures | Delta |", text)


class PerformanceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.run_dir = None
        self.run = None

    def build(self, perf=None, suites=None, expected=None):
        entries = suites or [
            suite("ltp", "posix-cv-smoke", "passed",
                  {"total": 53, "passed": 53, "failed": 0, "skipped": 0}, result=LTP_OK),
        ]
        self.run_dir, self.run = make_run(self.tmp, suites=entries)
        if perf is not None:
            self.run["performance"] = perf
        if expected is not None:
            self.run["suites_expected"] = expected
        write_json(os.path.join(self.run_dir, "run.json"), self.run)
        return self.run_dir, self.run

    def render(self, baseline=PERF_BASELINE):
        return rpr.render(self.run, self.run_dir, None, baseline)

    def assert_public(self, text):
        for needle in ("20261208_012057", HOSTNAME, COMMIT, "b" * 64, IMAGE,
                       "Rocky Linux", "/data/", "~/"):
            self.assertNotIn(needle, text)
        self.assertEqual([], rpr.validate_document(text))

    def test_report_only_numbers_never_change_the_verdict(self):
        self.build(performance(value=100.0))
        text, meta = self.render()
        self.assertEqual("GO", meta["verdict"])
        self.assertIn("> [!NOTE]", text)
        self.assertIn("- Gate mode: **report_only**", text)
        self.assertIn("- Baseline: frozen **2026-10-05**", text)
        self.assertIn("- Conditions: threads **16**, duration seconds **60**", text)
        self.assertIn("| Create file | 100.00 | ops/s |", text)
        self.assertIn("| 1000.00 | -90.0% | 12.00 | +0.0% | fail |", text)
        self.assertIn("| Performance | Report only; the numbers never block a release | "
                      "2 measured rows; 0 degraded, 1 below the baseline threshold | PASS |",
                      text)
        self.assert_public(text)

    def test_a_blocking_gate_turns_a_slow_row_into_no_go(self):
        self.build(performance(value=100.0, gate_mode="blocking"))
        text, meta = self.render()
        self.assertEqual("NO-GO", meta["verdict"])
        self.assertIn("> [!CAUTION]", text)
        self.assertIn("tags: [container-lane, daily, no-go]", text)
        self.assertIn("| Performance | Every measured row stays within the frozen baseline | "
                      "2 measured rows; 0 degraded, 1 below the baseline threshold | FAIL |",
                      text)
        self.assertIn("**1** measured row fell below the frozen baseline", text)
        self.assert_public(text)

    def test_a_degraded_row_is_marked_but_stays_passing(self):
        self.build(performance(value=850.0, gate_mode="blocking"))
        text, meta = self.render()
        self.assertEqual("GO", meta["verdict"])
        self.assertIn("| 850.00 | ops/s |", text)
        self.assertIn("2 measured rows; 1 degraded, 0 below the baseline threshold", text)
        self.assert_public(text)

    def test_without_a_frozen_baseline_rows_have_no_verdict(self):
        self.build(performance(value=100.0))
        text, meta = self.render(baseline={})
        self.assertIn("- Baseline: none frozen yet; rows carry no verdict.", text)
        self.assertIn("| 100.00 | ops/s |", text)
        self.assertIn("| - | - | - | - | unknown |", text)
        self.assertEqual("GO", meta["verdict"])
        self.assert_public(text)

    def test_ltp_detail_table_carries_every_suite(self):
        self.build(suites=[
            suite("ltp", "fs_perms_simple", "passed",
                  {"total": 18, "passed": 18, "failed": 0, "skipped": 0,
                   "real_failed": 0, "report_errors": 0},
                  result=dict(LTP_OK, suite="fs_perms_simple", total_count=18)),
            suite("ltp", "fs-jfs", "failed",
                  {"total": 29, "passed": 10, "failed": 17, "skipped": 2,
                   "real_failed": 17, "report_errors": 0},
                  result=dict(LTP_OK, status="failed", return_code=1, suite="fs-jfs",
                              passed_count=10, failed_count=17, total_count=29,
                              test_cases=[{"name": "gf20", "status": "FAILED"}]),
                  classified=classified(0, 17)),
        ])
        text, meta = self.render()
        self.assertIn("### LTP", text)
        self.assertIn("| Suite | Status | Passed | Real failed | Skipped | Report errors "
                      "| Return code |", text)
        self.assertIn("| fs_perms_simple | PASS | 18 | 0 | 0 | 0 | 0 |", text)
        self.assertIn("| fs-jfs | FAIL | 10 | 17 | 2 | 0 | 1 |", text)
        self.assertIn("- Suites completed: **2**", text)
        self.assertIn("- Status: **FAIL**", text)
        self.assertEqual("NO-GO", meta["verdict"])
        self.assert_public(text)

    def test_a_repeated_suite_gets_a_distinct_label(self):
        one = suite("ltp", "posix-cv-smoke", "passed",
                    {"total": 53, "passed": 53, "failed": 0, "skipped": 0}, result=LTP_OK)
        two = suite("ltp", "posix-cv-smoke", "failed",
                    {"total": 53, "passed": 52, "failed": 1, "skipped": 0},
                    result=dict(LTP_FAIL, suite="posix-cv-smoke"),
                    classified=classified(0, 1))
        self.build(suites=[one, two])
        text, meta = self.render()
        self.assertIn("| posix-cv-smoke | PASS | 53 | 0 | 0 |", text)
        self.assertIn("| posix-cv-smoke-2 | FAIL | 52 | 1 | 0 |", text)
        self.assert_public(text)

    def test_counts_without_the_ltp_detail_fall_back(self):
        self.build()
        text, meta = self.render()
        self.assertIn("- Suites completed: **1**", text)
        self.assertIn("| posix-cv-smoke | PASS | 53 | 0 | 0 | - | 0 |", text)
        self.assertNotIn("- Suites remaining:", text)
        self.assert_public(text)

    def test_suites_remaining_comes_from_the_expected_list(self):
        self.build(expected=["ltp:posix-cv-smoke", "ltp:fsx", "ltp:io"])
        text, meta = self.render()
        self.assertIn("- Suites completed: **1**", text)
        self.assertIn("- Suites remaining: **2**", text)
        self.assert_public(text)

    def test_a_repeated_suite_does_not_consume_the_remaining_plan(self):
        # Two profiles ran the same planned suite, so two rows are not two suites
        # done: the unrun plan entry is still outstanding.
        twice = [suite("ltp", "posix-cv-smoke", "passed",
                       {"total": 53, "passed": 53, "failed": 0, "skipped": 0},
                       result=LTP_OK)] * 2
        self.build(suites=twice, expected=["ltp:posix-cv-smoke", "ltp:cv-metadata"])
        text, meta = self.render()
        self.assertIn("- Suites completed: **2**", text)
        self.assertIn("- Suites remaining: **1**", text)
        self.assert_public(text)

    def test_missing_performance_block_keeps_the_report_unchanged(self):
        self.build()
        text, meta = self.render()
        self.assertNotIn("### Performance", text)
        self.assertNotIn("| Performance |", text)
        self.assertEqual("GO", meta["verdict"])
        self.assert_public(text)


class ValidatorTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        run_dir, run = make_run(self.tmp, suites=[
            suite("ltp", "posix-cv-smoke", "passed",
                  {"total": 53, "passed": 53, "failed": 0, "skipped": 0}, result=LTP_OK),
        ])
        self.text, self.meta = rpr.render(run, run_dir)

    def assert_rejected(self, text, fragment):
        errors = rpr.validate_document(text)
        self.assertTrue(any(fragment in error for error in errors), errors)

    def test_rejects_backtick(self):
        self.assert_rejected(self.text.replace("### Conclusion", "### `Conclusion`"), "backticks")

    def test_allows_the_performance_unit_headers(self):
        text = self.text.replace(
            "| Suite | Result | Total | Passed | Failed | Skipped | Known | New | Duration |",
            "| Suite | Speed GiB/s | Baseline Speed GiB/s | Result | Total | Passed | "
            "Failed | Skipped | Duration |")
        self.assertNotIn(text, self.text)
        self.assertEqual([], [error for error in rpr.validate_document(text)
                              if "header" in error and "width" not in error])

    def test_rejects_any_other_slashed_header(self):
        self.assert_rejected(
            self.text.replace(
                "| Suite | Result | Total | Passed | Failed | Skipped | Known | New | Duration |",
                "| Suite | GiB/day | Result | Total | Passed | Failed | Skipped | Known | "
                "New |"),
            "unsupported character in table header")

    def test_rejects_cjk(self):
        self.assert_rejected(self.text.replace("Conclusion", "结论"), "CJK")

    def test_rejects_absolute_path(self):
        self.assert_rejected(self.text.replace("No defects", "/data/x No defects"), "absolute path")

    def test_rejects_ip(self):
        self.assert_rejected(self.text.replace("No defects", "10.0.0.1 No defects"), "IPv4")

    def test_rejects_precise_timestamp(self):
        self.assert_rejected(
            self.text.replace("No defects", "2026/12/13 18:56:15.327 No defects"),
            "timestamp")

    def test_rejects_h1(self):
        self.assert_rejected(self.text.replace("## Test results", "# Test results"), "H1")

    def test_rejects_raw_html(self):
        self.assert_rejected(self.text.replace("No defects", "<script>x</script>"), "angle")

    def test_rejects_bad_table(self):
        self.assert_rejected(self.text.replace("| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
                                               "| --- | --- | --- |"), "table header/separator")

    def test_rejects_tag_mismatch(self):
        self.assert_rejected(self.text.replace("daily, go]", "daily, no-go]"), "tags disagree")

    def test_rejects_future_date(self):
        future = self.text.replace("2026-12-08", "2099-01-01")
        self.assert_rejected(future, "future")

    def test_rejects_bad_weight(self):
        self.assert_rejected(self.text.replace("weight: -20261208", "weight: -1"), "weight")


class PublisherTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        run_dir, run = make_run(self.tmp, suites=[
            suite("ltp", "posix-cv-smoke", "passed",
                  {"total": 53, "passed": 53, "failed": 0, "skipped": 0}, result=LTP_OK),
        ])
        self.text, self.meta = rpr.render(run, run_dir)
        self.report = os.path.join(self.tmp, "report.md")
        self.meta_path = os.path.join(self.tmp, "meta.json")
        with open(self.report, "w", encoding="utf-8") as handle:
            handle.write(self.text)
        write_json(self.meta_path, self.meta)

    def test_payload_shape(self):
        payload, filename = pub.build_payload(self.text, self.meta)
        data = json.loads(payload.decode("utf-8"))
        self.assertEqual("curvine-container-report", data["event_type"])
        self.assertEqual("container-lane", data["client_payload"]["slug"])
        self.assertEqual(self.meta["date"], data["client_payload"]["date"])
        self.assertEqual("release", data["client_payload"]["channel"])
        self.assertEqual(self.text, data["client_payload"]["content"])
        self.assertEqual("%s-container-lane.md" % self.meta["date"], filename)
        self.assertLessEqual(len(payload), pub.MAX_PAYLOAD_BYTES)

    def test_probe_channel_is_tagged(self):
        payload, _ = pub.build_payload(self.text, self.meta, "probe")
        data = json.loads(payload.decode("utf-8"))
        self.assertEqual("probe", data["client_payload"]["channel"])

    def test_rejects_unknown_channel(self):
        with self.assertRaises(ValueError):
            pub.build_payload(self.text, self.meta, "staging")

    def test_withdraw_payload_carries_no_content(self):
        payload, filename = pub.build_withdraw_payload(self.meta, "probe")
        data = json.loads(payload.decode("utf-8"))
        self.assertEqual("curvine-container-report-withdraw", data["event_type"])
        self.assertEqual("probe", data["client_payload"]["channel"])
        self.assertNotIn("content", data["client_payload"])
        self.assertEqual("%s-container-lane.md" % self.meta["date"], filename)

    def test_withdraw_dry_run_needs_only_meta(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            code = pub.main(["--meta", self.meta_path, "--withdraw", "--dry-run"])
        self.assertEqual(0, code)

    def test_repo_and_channel_come_from_environment(self):
        proc = mock.Mock(returncode=0, stdout=b"", stderr=b"")
        env = {"GH_TOKEN": "t", "TEST_REPORTS_REPO": "szbr00/test-reports",
               "TEST_REPORTS_CHANNEL": "probe"}
        with mock.patch.object(pub.shutil, "which", return_value="/usr/bin/gh"), \
             mock.patch.object(pub.subprocess, "run", return_value=proc) as run, \
             mock.patch.dict(os.environ, env, clear=True):
            code = pub.main(["--report", self.report, "--meta", self.meta_path])
        self.assertEqual(0, code)
        self.assertIn("repos/szbr00/test-reports/dispatches", run.call_args.args[0])
        sent = json.loads(run.call_args.kwargs["input"].decode("utf-8"))
        self.assertEqual("probe", sent["client_payload"]["channel"])

    def test_rejects_wrong_slug(self):
        meta = dict(self.meta, slug="full-chain")
        with self.assertRaises(ValueError):
            pub.build_payload(self.text, meta)

    def test_rejects_oversize_payload(self):
        with self.assertRaises(ValueError):
            pub.build_payload("x" * (pub.MAX_PAYLOAD_BYTES + 1), self.meta)

    def test_dry_run_needs_no_gh_or_token(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            code = pub.main(["--report", self.report, "--meta", self.meta_path, "--dry-run"])
        self.assertEqual(0, code)

    def test_dispatch_uses_gh_without_printing_token(self):
        proc = mock.Mock(returncode=0, stdout=b"", stderr=b"")
        with mock.patch.object(pub.shutil, "which", return_value="/usr/bin/gh"), \
             mock.patch.object(pub.subprocess, "run", return_value=proc) as run, \
             mock.patch.dict(os.environ, {"GH_TOKEN": "secret-token"}, clear=True):
            code = pub.main(["--report", self.report, "--meta", self.meta_path])
        self.assertEqual(0, code)
        self.assertEqual("secret-token", run.call_args.kwargs["env"]["GH_TOKEN"])
        self.assertIn("repos/CurvineIO/test-reports/dispatches", run.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
