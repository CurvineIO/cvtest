import importlib.util
import json
import os
import shutil
import tempfile
import time
import unittest
from importlib.machinery import SourceFileLoader
from types import SimpleNamespace
from pathlib import Path
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_script(name, path):
    """Load an extensionless entrypoint (the cvtest script) as a module."""
    loader = SourceFileLoader(name, path)
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


ltp = load("ltp_runner", os.path.join(ROOT, "lanes", "profiles", "ltp_runner.py"))
cvtest = load_script("cvtest_entry", os.path.join(ROOT, "cvtest"))


class ParseTest(unittest.TestCase):
    def parse(self, text, return_code=0):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "run.log"
            log.write_text(text, encoding="utf-8")
            return ltp._parse_log(log, return_code)

    def test_status_bits_map_to_pass_skip_and_fail(self):
        cases = self.parse(
            "startup='now'\n"
            "tag=a stime=1 stat=0 core=no\n"
            "tag=b stime=1 stat=32 core=no\n"
            "tag=c stime=1 stat=2 core=no\n"
            "tag=d stime=1 stat=4 core=no\n"
            "tag=e stime=1 stat=36 core=no\n"
        )
        self.assertEqual(cases["a"][0], "PASSED")
        self.assertEqual(cases["b"][0], "SKIPPED")
        self.assertEqual(cases["c"][0], "FAILED")
        # TWARN alone passes; TCONF with TWARN still skips.
        self.assertEqual(cases["d"][0], "PASSED")
        self.assertEqual(cases["e"][0], "SKIPPED")

    def test_last_run_wins(self):
        cases = self.parse(
            "startup='old'\ntag=a stime=1 stat=1 core=no\n"
            "startup='new'\ntag=a stime=2 stat=0 core=no\n"
        )
        self.assertEqual(cases["a"][0], "PASSED")

    def test_empty_log_falls_back_to_return_code(self):
        self.assertEqual(self.parse("", 0)["suite"][0], "PASSED")
        self.assertEqual(self.parse("", 1)["suite"][0], "FAILED")


class CuratedSuiteTest(unittest.TestCase):
    """LTP dropped runtest/fsx and runtest/io after 20230929; the repo restores both."""

    def entries(self, name):
        path = Path(ROOT) / "suites" / "ltp" / "runtest" / name
        lines = []
        for raw in path.read_text(encoding="utf-8").splitlines():
            stripped = raw.strip()
            if not stripped or stripped.startswith("#"):
                continue
            tag, _, command = stripped.partition(" ")
            lines.append((tag, command.strip()))
        return lines

    def test_io_restores_the_legacy_two_case_definition(self):
        self.assertEqual([tag for tag, _ in self.entries("io")], ["aio01", "aio02"])

    def test_fsx_uses_the_aiodio_case_the_image_still_ships(self):
        self.assertEqual(
            self.entries("fsx"),
            [("fsx01", "fsx-linux -l 500000 -r 4096 -t 4096 -w 4096 -N 10000")],
        )


class StatusTest(unittest.TestCase):
    def test_skip_only_suite_passes_on_nonzero_exit(self):
        self.assertEqual(ltp._suite_status(0, 5, 1), "passed")

    def test_real_failure_fails(self):
        self.assertEqual(ltp._suite_status(1, 5, 1), "failed")

    def test_nonzero_without_skips_fails(self):
        self.assertEqual(ltp._suite_status(0, 0, 1), "failed")


class MissingSuiteTest(unittest.TestCase):
    def test_missing_definition_is_an_attributed_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            args = SimpleNamespace(cvtest=tmp, ltp=tmp, mount=tmp)
            suite, failures = ltp.run_suite("fs-jfs", args, Path(tmp))
        self.assertEqual(suite["status"], "failed")
        self.assertEqual(failures[0]["error"], "missing suite definition")
        self.assertEqual(failures[0]["group"], "g-ltp-missing-suite-definition")


class CvtestTimeoutTest(unittest.TestCase):
    """cvtest must end a hanging runltp itself so result.json still lands."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.ltp = Path(self.tmp) / "ltp"
        (self.ltp / "runtest").mkdir(parents=True)
        self.mount = Path(self.tmp) / "mnt"
        self.mount.mkdir()
        self.json = Path(self.tmp) / "result.json"
        self.log = Path(self.tmp) / "run.log"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _runltp(self, body):
        script = self.ltp / "runltp"
        script.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
        script.chmod(0o755)

    def _run(self, timeout):
        args = SimpleNamespace(
            suite="ltp:fake", mount=str(self.mount), ltp=str(self.ltp),
            json=str(self.json), log=str(self.log), timeout=timeout,
        )
        # Pretend to be root so cmd_run does not wrap the fake runltp in sudo.
        with mock.patch.object(os, "geteuid", return_value=0):
            return cvtest.cmd_run(args)

    def test_completed_run_keeps_the_flat_contract(self):
        self._runltp(
            'echo "startup=\'now\'" > "$6"\n'
            'echo "tag=fake01 stime=1 stat=0 core=no" >> "$6"\n'
            "exit 0"
        )
        self.assertEqual(self._run(0), 0)
        payload = json.loads(self.json.read_text(encoding="utf-8"))
        self.assertEqual(payload["status"], "completed")
        self.assertNotIn("timed_out", payload)
        self.assertEqual(payload["passed_count"], 1)

    def test_deadline_writes_timed_out_result_and_fails_the_suite(self):
        self._runltp("sleep 30")
        started = time.monotonic()
        self.assertEqual(self._run(1), 1)
        self.assertLess(time.monotonic() - started, 15)
        payload = json.loads(self.json.read_text(encoding="utf-8"))
        self.assertEqual(payload["status"], "timed_out")
        self.assertTrue(payload["timed_out"])
        self.assertEqual(payload["return_code"], 124)

    def test_negative_deadline_is_a_usage_error(self):
        self._runltp("exit 0")
        self.assertEqual(self._run(-5), 2)


class XfstestsDispatchTest(unittest.TestCase):
    def args(self, mount, **overrides):
        values = dict(
            suite="xfstests:generic", mount=mount, ltp="/opt/ltp",
            xfstests="/opt/xfstests", scratch="/tmp/xfstests-scratch",
            fuse_subtype=".curvine",
            mount_options="-oallow_other,default_permissions",
            json=None, log=None, timeout=0)
        values.update(overrides)
        return SimpleNamespace(**values)

    def test_cmd_run_delegates_to_the_module_runner(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "result.json")
            log = os.path.join(tmp, "check.log")
            args = self.args(tmp, json=out, log=log, timeout=42)
            with mock.patch.object(cvtest.subprocess, "run") as run:
                run.return_value = SimpleNamespace(returncode=7)
                code = cvtest.cmd_run(args)

        self.assertEqual(code, 7)
        argv = run.call_args[0][0]
        self.assertTrue(argv[1].endswith("modules/xfstests/runner.py"))
        self.assertEqual(argv[argv.index("--suite") + 1], "xfstests:generic")
        self.assertEqual(argv[argv.index("--xfstests") + 1], "/opt/xfstests")
        self.assertIn("--mount-options=-oallow_other,default_permissions", argv)
        self.assertEqual(argv[argv.index("--json") + 1], out)
        self.assertEqual(argv[argv.index("--log") + 1], log)
        self.assertEqual(argv[argv.index("--timeout") + 1], "42")

    def test_a_non_directory_mount_is_rejected_before_dispatch(self):
        args = self.args("/nonexistent/cvtest-mount")
        with mock.patch.object(cvtest.subprocess, "run") as run:
            code = cvtest.cmd_run(args)
        self.assertEqual(code, 2)
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
