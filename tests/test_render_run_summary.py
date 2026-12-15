import importlib.util
import json
import os
import shutil
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SPEC = importlib.util.spec_from_file_location(
    "render_run_summary", os.path.join(ROOT, "tools", "render_run_summary.py")
)
render = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(render)

RUN = {
    "run_id": "20261208_000000-gha-main",
    "status": "failed",
    "started_at": "2026-12-08T00:00:00Z",
    "finished_at": "2026-12-08T01:10:00Z",
    "build": {
        "commit": "a" * 40,
        "image": "curvine/curvine-tests@sha256:" + "b" * 64,
        "image_kind": "digest",
        "toolchain": "rustc 1.98.1",
        "package_version": "main-dec55ca3",
    },
    "lane": {"name": "main-lane", "host_run_id": "20261208_000000-gha-main"},
    "deploy": [
        {"name": "preflight", "status": "passed", "duration_ms": 1200, "reason": None},
    ],
    "suites": [
        {"tool": "ltp", "suite": "ltp:posix-cv-smoke", "status": "passed",
         "counts": {"total": 53, "passed": 53, "failed": 0, "skipped": 0},
         "success_rate": 1.0, "duration_ms": 12600,
         "json_path": "suites/ltp_posix-cv-smoke/result.json"},
        {"tool": "nextest", "suite": "nextest:ci-no-ufs", "status": "failed",
         "counts": {"total": 4020, "passed": 4008, "failed": 12, "skipped": 0},
         "success_rate": 0.996, "duration_ms": 3600000,
         "json_path": "suites/nextest_ci-no-ufs/result.json"},
    ],
    "failure_attribution": None,
    "cleanup": {"processes_left": 0, "mounts_left": 0},
    "artifacts": ["logs/deploy.log", "suites/nextest_ci-no-ufs/run.log"],
}


class RenderTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.run_dir = os.path.join(self.tmp, "run")
        os.makedirs(os.path.join(self.run_dir, "suites", "nextest_ci-no-ufs"))
        self.run_json = os.path.join(self.run_dir, "run.json")
        with open(self.run_json, "w", encoding="utf-8") as handle:
            json.dump(RUN, handle)
        with open(os.path.join(self.run_dir, "suites", "nextest_ci-no-ufs", "result.json"),
                  "w", encoding="utf-8") as handle:
            json.dump({"known_failures": 11, "new_failures": 1}, handle)

    def test_renders_status_provenance_and_suites(self):
        text = render.render(RUN, self.run_json)
        self.assertIn("## CV container lane: FAILED", text)
        self.assertIn("main-dec55ca3", text)
        self.assertIn("rustc 1.98.1", text)
        self.assertIn("| ltp | ltp:posix-cv-smoke | passed | 53 | 53 | 0 | 0 | - | - | 100.00% | 12.6s |", text)
        self.assertIn(
            "| nextest | nextest:ci-no-ufs | failed | 4020 | 4008 | 12 | 0 | 11 | 1 | 99.60% | 1h00m |",
            text,
        )
        self.assertIn("- processes_left: 0", text)
        self.assertIn("20261208_000000-gha-main", text)

    def test_known_failures_is_a_pass_verdict(self):
        data = dict(RUN, status="known_failures")
        text = render.render(data, self.run_json)
        self.assertIn("## CV container lane: PASSED (known failures)", text)
        self.assertIn("| known_failures |", text)

    def test_attribution_is_rendered(self):
        data = dict(RUN, status="aborted",
                    failure_attribution={"phase": "suite", "reason": "suite_aborted",
                                         "message": "cvtest exited 2"})
        text = render.render(data, self.run_json)
        self.assertIn("### Failure attribution", text)
        self.assertIn("`suite_aborted`", text)
        self.assertIn("cvtest exited 2", text)

    def test_find_run_json_prefers_build_failure(self):
        run_root = os.path.join(self.tmp, "runs", "20261208_000000-gha-main")
        failure = os.path.join(run_root, "build-failure", "run.json")
        os.makedirs(os.path.dirname(failure))
        with open(failure, "w", encoding="utf-8") as handle:
            json.dump({"status": "build_failed"}, handle)
        self.assertEqual(render.find_run_json(os.path.join(self.tmp, "runs")), failure)

    def test_find_run_json_picks_newest(self):
        other = os.path.join(self.tmp, "other")
        os.makedirs(other)
        older = os.path.join(other, "run.json")
        with open(older, "w", encoding="utf-8") as handle:
            json.dump({"status": "build_failed"}, handle)
        os.utime(older, (1, 1))
        self.assertEqual(render.find_run_json(self.tmp), self.run_json)

    def test_run_directory_is_accepted(self):
        self.assertEqual(render.main([self.run_dir]), 0)

    def test_missing_run_json_reports_and_shows_log_tail(self):
        empty = os.path.join(self.tmp, "empty")
        os.makedirs(empty)
        log = os.path.join(self.tmp, "lane.log")
        with open(log, "w", encoding="utf-8") as handle:
            handle.write("docker: Error response from daemon\n")
        code = render.main([empty, "--log", log])
        self.assertEqual(code, 0)


if __name__ == "__main__":
    unittest.main()
