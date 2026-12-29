import importlib.util
import os
import tempfile
import unittest
from importlib.machinery import SourceFileLoader
from types import SimpleNamespace
from unittest import mock
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


runner = load("pjdfstest_runner",
              os.path.join(ROOT, "modules", "pjdfstest", "runner.py"))
cvtest = SourceFileLoader("cvtest_entry", os.path.join(ROOT, "cvtest")).load_module()


class CurationTest(unittest.TestCase):
    def test_full_is_the_only_shipped_suite(self):
        self.assertEqual(sorted(p.name for p in runner.CURATION_DIR.iterdir()
                                if p.is_file() and not p.name.endswith(".txt")),
                         ["full"])

    def test_full_suite_covers_every_upstream_test(self):
        tests = runner.load_curation("full")
        self.assertEqual(len(tests), 238)
        self.assertEqual(len(set(tests)), len(tests))
        self.assertIn("unlink/14.t", tests)
        self.assertEqual(tests, sorted(tests))

    def test_comments_and_duplicates(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "s").write_text("# note\nunlink/14.t\n\nrmdir/00.t  # why\nunlink/14.t\n",
                                        encoding="utf-8")
            self.assertEqual(runner.load_curation("s", Path(tmp)),
                             ["unlink/14.t", "rmdir/00.t"])

    def test_rejects_bad_line_and_empty_suite(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "bad").write_text("../tests/unlink/14.t\n", encoding="utf-8")
            (Path(tmp) / "empty").write_text("# nothing\n", encoding="utf-8")
            with self.assertRaises(runner.CurationError):
                runner.load_curation("bad", Path(tmp))
            with self.assertRaises(runner.CurationError):
                runner.load_curation("empty", Path(tmp))


class TapTest(unittest.TestCase):
    def test_pass_fail_and_todo(self):
        cases = runner.parse_tap(
            "1..4\n"
            "ok 1\n"
            "ok 2 # TODO chflags is UFS only\n"
            "not ok 3 - tried 'rmdir', expected 0, got ENOTEMPTY\n"
            "not ok 4 # TODO known FUSE gap\n",
            "unlink/14.t")
        self.assertEqual([c["status"] for c in cases],
                         ["PASSED", "SKIPPED", "FAILED", "SKIPPED"])
        self.assertEqual(cases[2]["name"], "unlink/14.t::3")

    def test_no_tap_output_is_a_failure_not_a_disappeared_case(self):
        cases = runner.parse_tap("not ok - could not find pjdfstest app\n", "open/00.t")
        self.assertEqual(cases, [{"name": "open/00.t::0", "status": "FAILED"}])

    def test_last_result_for_a_repeated_number_wins(self):
        cases = runner.parse_tap("ok 1\nnot ok 1 - later result\n", "a/00.t")
        self.assertEqual(cases, [{"name": "a/00.t::1", "status": "FAILED"}])


class KnownFailuresTest(unittest.TestCase):
    def test_shipped_baseline_parses_and_covers_unlink_14(self):
        known = runner.load_known_failures()
        self.assertIn("unlink/14.t", known)
        self.assertEqual(runner._baseline_key("unlink/14.t::7", known), "unlink/14.t")

    def test_missing_baseline_means_no_accepted_failures(self):
        self.assertEqual(runner.load_known_failures("/tmp/no-such-baseline-file"), set())

    def test_exact_and_file_level_entries(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "known.txt"
            path.write_text("# note\nrename/06.t::3\nunlink/14.t\n", encoding="utf-8")
            self.assertEqual(runner.load_known_failures(path),
                             {"rename/06.t::3", "unlink/14.t"})

    def test_malformed_baseline_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "known.txt"
            path.write_text("../etc/passwd\n", encoding="utf-8")
            with self.assertRaises(runner.CurationError):
                runner.load_known_failures(path)

    def test_classify_splits_known_new_and_stale(self):
        cases = [{"name": "unlink/14.t::7", "status": "FAILED"},
                 {"name": "symlink/03.t::1", "status": "FAILED"},
                 {"name": "unlink/14.t::1", "status": "PASSED"}]
        result = runner.classify_failures(cases, {"unlink/14.t", "chmod/00.t::2"})
        self.assertEqual(result["known_cases"], ["unlink/14.t::7"])
        self.assertEqual(result["new_cases"], ["symlink/03.t::1"])
        self.assertEqual(result["stale_entries"], ["chmod/00.t::2"])

    def test_baselined_failure_keeps_lane_green(self):
        payload = {"status": "completed_with_failures",
                   "known_failures": {"known_cases": ["unlink/14.t::7"],
                                      "new_cases": []}}
        self.assertEqual(runner.suite_exit_code(payload), 0)
        payload["known_failures"]["new_cases"] = ["symlink/03.t::1"]
        self.assertEqual(runner.suite_exit_code(payload), 1)
        self.assertEqual(runner.suite_exit_code({"status": "error"}), 1)
        self.assertEqual(runner.suite_exit_code({"status": "timed_out"}), 1)


class PayloadTest(unittest.TestCase):
    def test_counts_and_success_rate(self):
        cases = [{"name": "a/00.t::1", "status": "PASSED"},
                 {"name": "a/00.t::2", "status": "FAILED"},
                 {"name": "a/00.t::3", "status": "SKIPPED"}]
        payload = runner.payload_for("s", cases, "completed_with_failures", 1, "/tmp/x.log")
        self.assertEqual(payload["counts"],
                         {"total": 3, "passed": 1, "failed": 1, "skipped": 1})
        self.assertEqual(payload["success_rate"], 33.33)
        self.assertEqual(payload["tool"], "pjdfstest")


class RunSuiteTest(unittest.TestCase):
    def args(self, **kwargs):
        base = dict(suite="pjdfstest:full", mount="", pjdfstest="/opt/pjdfstest",
                    json=None, log=None, timeout=0,
                    known_failures="/tmp/no-such-pjdfstest-baseline")
        base.update(kwargs)
        return SimpleNamespace(**base)

    def test_missing_mount_is_error_not_success(self):
        payload, code = runner.run_suite(self.args(mount="/does/not/exist"))
        self.assertEqual(code, 2)
        self.assertEqual(payload["status"], "error")

    @mock.patch.object(runner.shutil, "which", return_value=None)
    def test_missing_prove_is_error(self, _which):
        with tempfile.TemporaryDirectory() as tmp:
            payload, code = runner.run_suite(self.args(mount=tmp))
            self.assertEqual(code, 2)
            self.assertIn("prove not found", payload["error"])

    @mock.patch.object(runner.subprocess, "run")
    @mock.patch.object(runner.shutil, "which", return_value="/usr/bin/prove")
    def test_baselined_failure_is_reported_but_does_not_fail_the_run(self, _which, run):
        run.return_value = SimpleNamespace(
            returncode=1, stdout="1..2\nok 1\nnot ok 2 - expected 0, got ENOTEMPTY\n")
        with tempfile.TemporaryDirectory() as tmp:
            prefix = Path(tmp) / "pjd"
            (prefix / "tests" / "unlink").mkdir(parents=True)
            binary = prefix / "pjdfstest"
            binary.touch()
            binary.chmod(0o755)
            (prefix / "tests" / "conf").touch()
            (prefix / "tests" / "unlink" / "14.t").touch()
            baseline = Path(tmp) / "known.txt"
            baseline.write_text("unlink/14.t\n", encoding="utf-8")
            with mock.patch.object(runner, "load_curation", return_value=["unlink/14.t"]):
                payload, code = runner.run_suite(
                    self.args(mount=tmp, pjdfstest=str(prefix),
                              known_failures=str(baseline)))
            self.assertEqual(code, 0)
            self.assertEqual(payload["status"], "completed_with_failures")
            self.assertEqual(payload["failed_count"], 1)
            self.assertEqual(payload["known_failures"]["known_cases"],
                             ["unlink/14.t::2"])
            self.assertTrue(any(c["status"] == "FAILED" for c in payload["test_cases"]))

    @mock.patch.object(runner.subprocess, "run")
    @mock.patch.object(runner.shutil, "which", return_value="/usr/bin/prove")
    def test_todo_assertions_are_skipped_and_do_not_fail_the_gate(self, _which, run):
        run.return_value = SimpleNamespace(
            returncode=1,
            stdout="1..3\nok 1\nnot ok 2 # TODO known FUSE gap\nok 3 # TODO unexpected success\n")
        with tempfile.TemporaryDirectory() as tmp:
            prefix = Path(tmp) / "pjd"
            (prefix / "tests" / "unlink").mkdir(parents=True)
            binary = prefix / "pjdfstest"
            binary.touch()
            binary.chmod(0o755)
            (prefix / "tests" / "conf").touch()
            (prefix / "tests" / "unlink" / "14.t").touch()
            with mock.patch.object(runner, "load_curation", return_value=["unlink/14.t"]):
                payload, code = runner.run_suite(
                    self.args(mount=tmp, pjdfstest=str(prefix)))
            self.assertEqual(code, 0)
            self.assertEqual(payload["status"], "completed")
            self.assertEqual(payload["skipped_count"], 2)
            self.assertEqual(payload["failed_count"], 0)

    @mock.patch.object(runner.subprocess, "run")
    @mock.patch.object(runner.shutil, "which", return_value="/usr/bin/prove")
    def test_run_reports_failures_from_mount_root(self, _which, run):
        run.return_value = SimpleNamespace(
            returncode=1, stdout="1..2\nok 1\nnot ok 2 - expected 0, got ENOTEMPTY\n")
        with tempfile.TemporaryDirectory() as tmp:
            prefix = Path(tmp) / "pjd"
            (prefix / "tests" / "unlink").mkdir(parents=True)
            binary = prefix / "pjdfstest"
            binary.touch()
            binary.chmod(0o755)
            (prefix / "tests" / "conf").touch()
            (prefix / "tests" / "unlink" / "14.t").touch()
            log = Path(tmp) / "run.log"
            with mock.patch.object(runner, "load_curation", return_value=["unlink/14.t"]):
                payload, code = runner.run_suite(
                    self.args(mount=tmp, pjdfstest=str(prefix), log=str(log)))
            self.assertEqual(code, 1)
            self.assertEqual(payload["status"], "completed_with_failures")
            self.assertEqual(payload["failed_count"], 1)
            self.assertEqual(payload["passed_count"], 1)
            # Run from the mount root: a nested scratch dir would add a
            # mount-relative prefix to dirgen_max's PATH_MAX - 1 path.
            self.assertEqual(run.call_args.kwargs["cwd"], tmp)
            self.assertTrue(Path(tmp).is_dir())
            self.assertIn("not ok 2", log.read_text(encoding="utf-8"))


class CvtestDispatchTest(unittest.TestCase):
    @mock.patch.object(cvtest.subprocess, "run")
    def test_pjdfstest_is_dispatched_to_module_runner(self, run):
        run.return_value.returncode = 0
        # cmd_run requires an existing mount directory; do not depend on a
        # host-specific path like /curvine-fuse being present on the runner.
        with tempfile.TemporaryDirectory() as mount:
            args = SimpleNamespace(suite="pjdfstest:full", mount=mount,
                                  pjdfstest="/opt/pjdfstest", json=None, log=None, timeout=0,
                                  ltp="/opt/ltp", xfstests="/opt/xfstests", scratch=None,
                                  fuse_subtype=".curvine", mount_options="")
            self.assertEqual(cvtest.cmd_run(args), 0)
        cmd = run.call_args.args[0]
        self.assertIn("modules/pjdfstest/runner.py", " ".join(cmd))
        self.assertIn("pjdfstest:full", cmd)

    def test_unknown_tool_still_rejected(self):
        with tempfile.TemporaryDirectory() as mount:
            args = SimpleNamespace(suite="madeup:s", mount=mount)
            self.assertEqual(cvtest.cmd_run(args), 2)


if __name__ == "__main__":
    unittest.main()
