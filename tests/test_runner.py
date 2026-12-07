import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from cvdeploy import runner  # noqa: E402


class DeployListTest(unittest.TestCase):
    def test_order_and_skipped_names(self):
        stages = {
            "readiness": {"status": "passed", "duration_ms": 5, "reason": None},
            "preflight": {"status": "passed", "duration_ms": 1, "reason": None},
            "deploy": {"status": "failed", "duration_ms": 2, "reason": "process_start_failed"},
        }
        names = [entry["name"] for entry in runner._deploy_list(stages)]
        self.assertEqual(names, ["preflight", "deploy", "readiness"])
        failed = [entry for entry in runner._deploy_list(stages) if entry["status"] == "failed"][0]
        self.assertEqual(failed["reason"], "process_start_failed")


class SuiteStatsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def tearDown(self):
        for name in os.listdir(self.tmp):
            os.unlink(os.path.join(self.tmp, name))
        os.rmdir(self.tmp)

    def _write(self, payload):
        path = os.path.join(self.tmp, "result.json")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
        return path

    def test_counts_and_derived_rate(self):
        path = self._write({"counts": {"total": 4, "passed": 3, "failed": 1, "skipped": 0}})
        counts, rate = runner._suite_stats(path)
        self.assertEqual(counts, {"total": 4, "passed": 3, "failed": 1, "skipped": 0})
        self.assertAlmostEqual(rate, 0.75)

    def test_explicit_rate_is_clamped(self):
        path = self._write({"counts": {"total": 2, "passed": 2, "failed": 0, "skipped": 0},
                            "success_rate": 0.9})
        _, rate = runner._suite_stats(path)
        self.assertAlmostEqual(rate, 0.9)
        path = self._write({"counts": {"total": 2, "passed": 2, "failed": 0, "skipped": 0},
                            "success_rate": 1.5})
        _, rate = runner._suite_stats(path)
        self.assertEqual(rate, 1.0)

    def test_cvtest_flat_counts(self):
        path = self._write({
            "tool": "ltp", "suite": "ltp:posix-cv-smoke", "status": "completed",
            "passed_count": 7, "failed_count": 2, "total_count": 10, "success_rate": 70.0,
        })
        counts, rate = runner._suite_stats(path)
        self.assertEqual(counts, {"total": 10, "passed": 7, "failed": 2, "skipped": 1})
        self.assertAlmostEqual(rate, 0.7)

    def test_missing_or_broken_json_defaults_to_zero(self):
        counts, rate = runner._suite_stats(os.path.join(self.tmp, "absent.json"))
        self.assertEqual(counts["total"], 0)
        self.assertEqual(rate, 0.0)
        path = os.path.join(self.tmp, "broken.json")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("{not json")
        self.assertEqual(runner._suite_stats(path)[1], 0.0)


class ExitCodeTest(unittest.TestCase):
    def _result(self, status, phase=None, reason=None):
        attribution = None
        if phase:
            attribution = {"phase": phase, "reason": reason, "message": "x"}
        return {"status": status, "failure_attribution": attribution}

    def test_passed(self):
        self.assertEqual(runner.exit_code(self._result("passed")), 0)

    def test_preflight_is_environment_error(self):
        self.assertEqual(
            runner.exit_code(self._result("deploy_failed", "preflight", "host_unsupported")), 2
        )

    def test_deploy_failure_is_operation_error(self):
        self.assertEqual(
            runner.exit_code(self._result("deploy_failed", "readiness", "startup_timeout")), 1
        )

    def test_suite_failure(self):
        self.assertEqual(runner.exit_code(self._result("failed", "suite", "suite_failed")), 1)

    def test_aborted_suite_is_environment_error(self):
        self.assertEqual(runner.exit_code(self._result("aborted", "suite", "suite_aborted")), 2)


if __name__ == "__main__":
    unittest.main()
