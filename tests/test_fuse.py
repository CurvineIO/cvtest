import importlib.util
import json
import os
import tempfile
import time
import unittest
from importlib.machinery import SourceFileLoader
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from orchestrator import modules, plan

ROOT = Path(__file__).resolve().parent.parent
COMMIT = "a" * 40
REGISTRY = modules.load_registry(ROOT)


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_script(name, path):
    loader = SourceFileLoader(name, path)
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


fuse = load("fuse_runner", str(ROOT / "modules" / "fuse" / "runner.py"))
cvtest = load_script("cvtest_entry", str(ROOT / "cvtest"))

FAKE_SCRIPT = """#!/usr/bin/env python3
import argparse
import json
import os
import sys
import time

p = argparse.ArgumentParser()
p.add_argument("--suite", default="fuse:reload")
p.add_argument("--binary")
p.add_argument("--master-addrs")
p.add_argument("--master-conf")
p.add_argument("--json")
p.add_argument("--log", default="")
a = p.parse_args()

argv_log = os.environ.get("FAKE_ARGV_LOG")
if argv_log:
    with open(argv_log, "w", encoding="utf-8") as handle:
        json.dump(sys.argv[1:], handle)
body = os.environ.get("FAKE_PAYLOAD")
if body and a.json:
    with open(a.json, "w", encoding="utf-8") as handle:
        handle.write(body)
sleep = float(os.environ.get("FAKE_SLEEP", "0") or 0)
if sleep:
    time.sleep(sleep)
sys.exit(int(os.environ.get("FAKE_EXIT", "0") or 0))
"""


def write_executable(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)


def payload_json(status, cases, **extra):
    passed = sum(1 for case in cases if case["status"] == "PASSED")
    failed = sum(1 for case in cases if case["status"] == "FAILED")
    data = {
        "tool": "fuse",
        "suite": "fuse:reload",
        "status": status,
        "passed_count": passed,
        "failed_count": failed,
        "skipped_count": 0,
        "total_count": len(cases),
        "test_cases": cases,
    }
    data.update(extra)
    return json.dumps(data)


class ContractTest(unittest.TestCase):
    def test_module_loads_from_its_directory(self):
        data = modules.load_module(ROOT / "modules" / "fuse" / "module.json")
        self.assertEqual(data["module"], "fuse")
        self.assertEqual(data["kind"], "suite")
        self.assertTrue(data["deploy"])
        self.assertEqual(data["build"], ["core", "fuse"])
        self.assertEqual(data["suites"], ["fuse:reload"])
        self.assertEqual(data["suite_budgets"]["fuse:reload"], 600)
        self.assertEqual(data["max_parallel"], 1)

    def test_fuse_plan_builds_core_and_fuse_then_runs_reload(self):
        data = plan.build_plan(REGISTRY, ["fuse"], None, COMMIT, concurrency=2)
        self.assertEqual(plan.validate(data, REGISTRY), [])
        self.assertEqual([job["id"] for job in data["jobs"]],
                         ["build", "fuse:reload"])
        self.assertEqual(data["jobs"][0]["targets"], ["core", "fuse"])
        suite = data["jobs"][1]
        self.assertEqual(suite["module"], "fuse")
        self.assertTrue(suite["deploy"])
        self.assertEqual(suite["budget"], 600)
        self.assertEqual(suite["depends_on"], ["build"])


class RunnerTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.script = self.tmp / "handoff.py"
        write_executable(self.script, FAKE_SCRIPT)
        self.binary = self.tmp / "curvine-fuse"
        write_executable(self.binary, "#!/bin/sh\nexit 0\n")
        self.conf = self.tmp / "curvine-cluster.toml"
        self.conf.write_text(
            '[client]\nmaster_addrs = [{hostname = "127.0.0.1", port = 18995}]\n',
            encoding="utf-8")
        self.out = self.tmp / "result.json"
        self.log = self.tmp / "run.log"
        self.argv_log = self.tmp / "argv.json"
        shield = {key: "" for key in (
            "CURVINE_FUSE_BIN", "CURVINE_FUSE_TEST_MASTER",
            "CURVINE_FUSE_TEST_CONF", "CURVINE_FUSE_HANDOFF_SCRIPT")}
        self._env = mock.patch.dict(os.environ, shield, clear=False)
        self._env.start()
        self.addCleanup(self._env.stop)

    def run_main(self, extra_args=None, env=None):
        argv = [
            "--script", str(self.script),
            "--binary", str(self.binary),
            "--conf", str(self.conf),
            "--json", str(self.out),
            "--log", str(self.log),
        ] + list(extra_args or [])
        with mock.patch.dict(os.environ, env or {}, clear=False):
            return fuse.main(argv)

    def test_success_payload_matches_the_cvtest_contract(self):
        cases = [
            {"name": "T-HR-01-09", "status": "PASSED"},
            {"name": "T-HR-02", "status": "PASSED"},
        ]
        code = self.run_main(env={
            "FAKE_ARGV_LOG": str(self.argv_log),
            "FAKE_PAYLOAD": payload_json("completed", cases),
        })
        self.assertEqual(code, 0)
        payload = json.loads(self.out.read_text(encoding="utf-8"))
        self.assertEqual(payload["tool"], "fuse")
        self.assertEqual(payload["suite"], "fuse:reload")
        self.assertEqual(payload["status"], "completed")
        self.assertEqual(payload["counts"],
                         {"total": 2, "passed": 2, "failed": 0, "skipped": 0})
        self.assertEqual(payload["passed_count"], 2)
        self.assertEqual(payload["total_count"], 2)
        self.assertEqual(payload["success_rate"], 100.0)
        self.assertEqual(payload["test_cases"], cases)
        self.assertEqual(payload["log_file"], str(self.log))
        argv = json.loads(self.argv_log.read_text(encoding="utf-8"))
        self.assertEqual(argv[argv.index("--suite") + 1], "fuse:reload")
        self.assertEqual(argv[argv.index("--binary") + 1], str(self.binary))
        self.assertEqual(argv[argv.index("--master-conf") + 1], str(self.conf))
        self.assertEqual(argv[argv.index("--json") + 1], str(self.out))
        self.assertEqual(argv[argv.index("--log") + 1], str(self.log))

    def test_explicit_master_addrs_are_forwarded(self):
        cases = [{"name": "T-HR-08", "status": "PASSED"}]
        code = self.run_main(
            extra_args=["--master-addrs", "10.0.0.1:18995"],
            env={
                "FAKE_ARGV_LOG": str(self.argv_log),
                "FAKE_PAYLOAD": payload_json("completed", cases),
            })
        self.assertEqual(code, 0)
        argv = json.loads(self.argv_log.read_text(encoding="utf-8"))
        self.assertEqual(argv[argv.index("--master-addrs") + 1],
                         "10.0.0.1:18995")
        self.assertNotIn("--master-conf", argv)

    def test_default_deployed_layout_is_resolved(self):
        dist = self.tmp / "dist"
        write_executable(dist / "lib" / "curvine-fuse", "#!/bin/sh\nexit 0\n")
        (dist / "conf").mkdir(parents=True)
        (dist / "conf" / "curvine-cluster.toml").write_text(
            '[client]\nmaster_addrs = [{hostname = "127.0.0.1", port = 18995}]\n',
            encoding="utf-8")
        deployed_script = dist / "tests" / "scripts" / "fuse_reload_handoff_test.py"
        write_executable(deployed_script, FAKE_SCRIPT)
        cases = [{"name": "T-HR-01-09", "status": "PASSED"}]
        with mock.patch.object(fuse, "DEFAULT_DIST", dist), \
                mock.patch.dict(os.environ, {
                    "FAKE_ARGV_LOG": str(self.argv_log),
                    "FAKE_PAYLOAD": payload_json("completed", cases),
                }, clear=False):
            code = fuse.main(["--json", str(self.out), "--log", str(self.log)])
        self.assertEqual(code, 0)
        argv = json.loads(self.argv_log.read_text(encoding="utf-8"))
        self.assertEqual(argv[argv.index("--binary") + 1],
                         str((dist / "lib" / "curvine-fuse").resolve()))
        self.assertEqual(argv[argv.index("--master-conf") + 1],
                         str((dist / "conf" / "curvine-cluster.toml").resolve()))

    def test_failed_case_writes_completed_with_failures_and_exits_1(self):
        cases = [
            {"name": "T-HR-01-09", "status": "PASSED"},
            {"name": "T-HR-04", "status": "FAILED"},
        ]
        code = self.run_main(env={
            "FAKE_EXIT": "1",
            "FAKE_PAYLOAD": payload_json("completed_with_failures", cases),
        })
        self.assertEqual(code, 1)
        payload = json.loads(self.out.read_text(encoding="utf-8"))
        self.assertEqual(payload["status"], "completed_with_failures")
        self.assertEqual(payload["counts"],
                         {"total": 2, "passed": 1, "failed": 1, "skipped": 0})
        self.assertEqual(payload["success_rate"], 50.0)
        self.assertEqual(payload["failed_count"], 1)
        self.assertEqual(payload["test_cases"], cases)

    def test_timeout_kills_the_script_and_reports_timed_out(self):
        cases = [{"name": "T-HR-01-09", "status": "PASSED"}]
        started = time.monotonic()
        code = self.run_main(
            extra_args=["--timeout", "1"],
            env={
                "FAKE_SLEEP": "30",
                "FAKE_PAYLOAD": payload_json("completed", cases),
            })
        self.assertEqual(code, 1)
        self.assertLess(time.monotonic() - started, 10)
        payload = json.loads(self.out.read_text(encoding="utf-8"))
        self.assertEqual(payload["status"], "timed_out")
        self.assertTrue(payload["timed_out"])
        self.assertEqual(payload["return_code"], 124)
        self.assertEqual(payload["counts"],
                         {"total": 1, "passed": 1, "failed": 0, "skipped": 0})

    def test_missing_binary_is_a_usage_error_with_an_error_payload(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            code = fuse.main([
                "--script", str(self.script),
                "--binary", str(self.tmp / "missing-fuse"),
                "--conf", str(self.conf),
                "--json", str(self.out),
            ])
        self.assertEqual(code, 2)
        payload = json.loads(self.out.read_text(encoding="utf-8"))
        self.assertEqual(payload["status"], "error")
        self.assertIn("not executable", payload["error"])

    def test_missing_config_is_a_usage_error_with_an_error_payload(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            code = fuse.main([
                "--script", str(self.script),
                "--binary", str(self.binary),
                "--conf", str(self.tmp / "missing.toml"),
                "--json", str(self.out),
            ])
        self.assertEqual(code, 2)
        payload = json.loads(self.out.read_text(encoding="utf-8"))
        self.assertEqual(payload["status"], "error")
        self.assertIn("master config not found", payload["error"])

    def test_unsupported_suite_is_a_usage_error(self):
        code = fuse.main([
            "--suite", "fuse:nope",
            "--json", str(self.out),
        ])
        self.assertEqual(code, 2)
        payload = json.loads(self.out.read_text(encoding="utf-8"))
        self.assertEqual(payload["status"], "error")
        self.assertIn("unsupported fuse suite", payload["error"])

    def test_missing_script_json_is_reported_as_error(self):
        code = self.run_main(env={"FAKE_EXIT": "0"})
        self.assertEqual(code, 1)
        payload = json.loads(self.out.read_text(encoding="utf-8"))
        self.assertEqual(payload["status"], "error")
        self.assertIn("no result JSON", payload["error"])


class CvtestDispatchTest(unittest.TestCase):
    def args(self, mount, **overrides):
        values = dict(
            suite="fuse:reload", mount=mount,
            fuse_binary="/opt/curvine-fuse",
            fuse_conf="/etc/curvine/curvine-cluster.toml",
            fuse_master_addrs="127.0.0.1:18995",
            json=None, log=None, timeout=0)
        values.update(overrides)
        return SimpleNamespace(**values)

    def test_cmd_run_delegates_to_the_fuse_runner(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "result.json")
            log = os.path.join(tmp, "run.log")
            args = self.args(tmp, json=out, log=log, timeout=42)
            with mock.patch.object(cvtest.subprocess, "run") as run:
                run.return_value = SimpleNamespace(returncode=7)
                code = cvtest.cmd_run(args)
        self.assertEqual(code, 7)
        argv = run.call_args[0][0]
        self.assertTrue(argv[1].endswith("modules/fuse/runner.py"))
        self.assertEqual(argv[argv.index("--suite") + 1], "fuse:reload")
        self.assertEqual(argv[argv.index("--binary") + 1], "/opt/curvine-fuse")
        self.assertEqual(argv[argv.index("--conf") + 1],
                         "/etc/curvine/curvine-cluster.toml")
        self.assertEqual(argv[argv.index("--master-addrs") + 1],
                         "127.0.0.1:18995")
        self.assertEqual(argv[argv.index("--json") + 1], out)
        self.assertEqual(argv[argv.index("--log") + 1], log)
        self.assertEqual(argv[argv.index("--timeout") + 1], "42")

    def test_non_directory_mount_is_rejected_before_dispatch(self):
        args = self.args("/nonexistent/cvtest-mount")
        with mock.patch.object(cvtest.subprocess, "run") as run:
            code = cvtest.cmd_run(args)
        self.assertEqual(code, 2)
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
