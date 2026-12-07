import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from cvdeploy import lifecycle, runner  # noqa: E402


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


class BuildProvenanceTest(unittest.TestCase):
    def test_manifest_build_becomes_run_provenance(self):
        data = {
            "artifact": {"version": "main-dec55ca3"},
            "build": {
                "commit": "dec55ca3" + "0" * 32,
                "image": "img@sha256:" + "b" * 64,
                "toolchain": "rustc test",
                "dirty": False,
            },
        }
        self.assertEqual(
            runner._build_provenance(data),
            {
                "commit": "dec55ca3" + "0" * 32,
                "image": "img@sha256:" + "b" * 64,
                "toolchain": "rustc test",
                "package_version": "main-dec55ca3",
            },
        )

    def test_release_manifest_has_no_provenance(self):
        self.assertIsNone(runner._build_provenance({"artifact": {"version": "0.6.1-alpha"}}))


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

    def test_build_failure_is_operation_error(self):
        self.assertEqual(runner.exit_code(self._result("build_failed", "build", "build_failed")), 1)


class RecordBuildFailureTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.run_dir = os.path.join(self.tmp, "runs", "20261207_010203-p1")
        self.manifest_path = os.path.join(self.tmp, "manifest.json")
        data = {
            "schema_version": 1,
            "instance": {
                "id": "p1",
                "work_dir": os.path.join(self.tmp, "p1"),
                "mount_path": os.path.join(self.tmp, "p1", "mnt"),
                "worker_count": 1,
                "reset_policy": "restart",
            },
            "artifact": {
                "source": "build_dir",
                "version": "main-dec55ca3",
                "path": os.path.join(self.tmp, "dist"),
                "arch": "x86_64",
            },
            "build": {
                "commit": "dec55ca3" + "0" * 32,
                "image": "curvine/curvine-tests@sha256:" + "b" * 64,
                "toolchain": "rustc test",
                "dirty": False,
            },
            "ports": {"master_rpc": 18995, "worker_rpc": 18997, "web": 19001},
            "dirs": {
                "meta": os.path.join(self.tmp, "p1", "meta"),
                "journal": os.path.join(self.tmp, "p1", "journal"),
                "worker_data": [os.path.join(self.tmp, "p1", "data")],
                "logs": os.path.join(self.tmp, "p1", "logs"),
            },
            "fuse": {"enabled": True},
            "timeouts": {"startup": 10, "readiness": 10, "teardown": 5},
        }
        with open(self.manifest_path, "w", encoding="utf-8") as handle:
            json.dump(data, handle)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_writes_schema_v2_build_failed_evidence(self):
        build_log = os.path.join(self.tmp, "build.log")
        with open(build_log, "w", encoding="utf-8") as handle:
            handle.write("error: linker failed\n")
        build_version = os.path.join(self.tmp, "build-version")
        with open(build_version, "w", encoding="utf-8") as handle:
            handle.write("commit=dec55ca3\npackage_version=main-dec55ca3\n")

        code, result, run_dir = runner.record_build_failure(
            self.manifest_path,
            self.run_dir,
            reason="build_failed",
            message="make build exited 101",
            build_exit_code=101,
            started_at="2026-12-07T01:00:00Z",
            finished_at="2026-12-07T01:05:00Z",
            build_log=build_log,
            build_version=build_version,
        )

        self.assertEqual(code, 1)
        self.assertEqual(result["schema_version"], 2)
        self.assertEqual(result["status"], "build_failed")
        self.assertEqual(result["deploy"], [])
        self.assertEqual(result["suites"], [])
        self.assertEqual(
            result["failure_attribution"],
            {"phase": "build", "reason": "build_failed", "message": "make build exited 101"},
        )
        self.assertEqual(result["cleanup"]["processes_left"], 0)
        self.assertEqual(result["cleanup"]["mounts_left"], 0)
        self.assertEqual(result["build"]["exit_code"], 101)
        self.assertEqual(result["build"]["package_version"], "main-dec55ca3")
        self.assertIn(os.path.join("logs", "build.log"), result["artifacts"])
        self.assertIn("build-version", result["artifacts"])
        on_disk = os.path.join(run_dir, "run.json")
        self.assertTrue(os.path.isfile(on_disk))
        with open(on_disk, "r", encoding="utf-8") as handle:
            self.assertEqual(json.load(handle)["status"], "build_failed")
        self.assertTrue(os.path.isfile(os.path.join(run_dir, "logs", "build.log")))
        self.assertTrue(os.path.isfile(os.path.join(run_dir, "build-version")))

    def test_rejects_non_build_manifest(self):
        data = json.load(open(self.manifest_path, encoding="utf-8"))
        data["artifact"] = {
            "source": "file",
            "version": "0.6.1-alpha",
            "path": os.path.join(self.tmp, "curvine.tar.gz"),
            "sha256": "a" * 64,
            "arch": "x86_64",
        }
        data.pop("build")
        with open(self.manifest_path, "w", encoding="utf-8") as handle:
            json.dump(data, handle)
        with self.assertRaises(runner.manifest_mod.ManifestError):
            runner.record_build_failure(self.manifest_path, self.run_dir)


class ArchiveServiceLogsTest(unittest.TestCase):
    def test_copies_regular_files_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            logs = os.path.join(tmp, "logs")
            run_dir = os.path.join(tmp, "run")
            os.makedirs(logs)
            os.makedirs(run_dir)
            with open(os.path.join(logs, "master.out"), "w", encoding="utf-8") as handle:
                handle.write("master\n")
            os.makedirs(os.path.join(logs, "nested"))
            os.symlink(os.path.join(logs, "master.out"), os.path.join(logs, "link.out"))

            archived = runner._archive_service_logs(logs, run_dir)

            self.assertEqual(archived, [os.path.join("logs", "services", "master.out")])
            with open(
                os.path.join(run_dir, "logs", "services", "master.out"), "r", encoding="utf-8"
            ) as handle:
                self.assertEqual(handle.read(), "master\n")

    def test_missing_logs_dir_is_not_an_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(
                runner._archive_service_logs(os.path.join(tmp, "absent"), tmp), []
            )


class RotateServiceLogsTest(unittest.TestCase):
    def test_truncates_sources_after_copying(self):
        with tempfile.TemporaryDirectory() as tmp:
            logs = os.path.join(tmp, "logs")
            run_dir = os.path.join(tmp, "run")
            os.makedirs(logs)
            os.makedirs(run_dir)
            with open(os.path.join(logs, "audit.log"), "w", encoding="utf-8") as handle:
                handle.write("audit lines\n")

            archived = runner._archive_service_logs(logs, run_dir)
            problems = []
            runner._rotate_service_logs(logs, archived, problems.append)

            self.assertEqual(problems, [])
            self.assertEqual(os.path.getsize(os.path.join(logs, "audit.log")), 0)
            with open(
                os.path.join(run_dir, "logs", "services", "audit.log"), "r", encoding="utf-8"
            ) as handle:
                self.assertEqual(handle.read(), "audit lines\n")

    def test_missing_source_is_logged(self):
        with tempfile.TemporaryDirectory() as tmp:
            problems = []
            runner._rotate_service_logs(
                tmp, [os.path.join("logs", "services", "absent.log")], problems.append
            )
            self.assertEqual(len(problems), 1)
            self.assertIn("absent.log", problems[0])


class RunnerFlowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.runs = os.path.join(self.tmp, "runs")
        os.makedirs(self.runs)
        self.argv_log = os.path.join(self.tmp, "argv.log")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _manifest(self):
        work = os.path.join(self.tmp, "p1")
        return {
            "schema_version": 1,
            "instance": {
                "id": "p1",
                "work_dir": work,
                "mount_path": os.path.join(work, "mnt"),
                "worker_count": 1,
                "reset_policy": "restart",
            },
            "artifact": {
                "source": "file",
                "version": "0.6.1-alpha",
                "path": os.path.join(self.tmp, "curvine.tar.gz"),
                "sha256": "a" * 64,
                "arch": "x86_64",
            },
            "ports": {"master_rpc": 18995, "worker_rpc": 18997, "web": 19001},
            "dirs": {
                "meta": os.path.join(work, "meta"),
                "journal": os.path.join(work, "journal"),
                "worker_data": [os.path.join(work, "data")],
                "logs": os.path.join(work, "logs"),
            },
            "fuse": {"enabled": True, "mount_options": []},
            "timeouts": {"startup": 10, "readiness": 10, "teardown": 5},
        }

    def _cleanup(self):
        return {
            "processes_left": 0,
            "mounts_left": 0,
            "state_removed": False,
            "verified_at": "2026-12-04T00:00:00Z",
        }

    def _stub(self, code):
        path = os.path.join(self.tmp, "stub-cvtest")
        script = (
            "#!/bin/sh\n"
            'printf "invocation:%%s\\n" "$*" >> "$STUB_ARGV"\n'
            "exit %d\n" % code
        )
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(script)
        os.chmod(path, 0o755)
        return path

    def _run(self, code, up_error=None, down_error=None, keep_cluster=False, cleanup=None):
        data = self._manifest()
        ports = {
            "master_rpc": 18995,
            "journal_rpc": 18996,
            "worker_rpc": 18997,
            "master_web": 19001,
            "worker_web": 19002,
        }
        stub = self._stub(code)
        service_logs = data["dirs"]["logs"]
        os.makedirs(service_logs, exist_ok=True)
        with open(os.path.join(service_logs, "master.out"), "w", encoding="utf-8") as handle:
            handle.write("service log\n")
        from contextlib import ExitStack

        with ExitStack() as stack:
            stack.enter_context(
                mock.patch.object(runner.manifest_mod, "load", return_value=(data, ports))
            )
            if up_error is not None:
                stack.enter_context(
                    mock.patch.object(runner.lifecycle, "up", side_effect=up_error)
                )
            else:
                stack.enter_context(mock.patch.object(runner.lifecycle, "up", return_value=None))
            if down_error is not None:
                stack.enter_context(
                    mock.patch.object(runner.lifecycle, "down", side_effect=down_error)
                )
            else:
                stack.enter_context(
                    mock.patch.object(
                        runner.lifecycle, "down", return_value=cleanup or self._cleanup()
                    )
                )
            stack.enter_context(mock.patch.dict(os.environ, {"STUB_ARGV": self.argv_log}))
            result = runner.run(
                "manifest.json",
                "ltp:posix-cv-smoke",
                cvtest_bin=stub,
                runs_dir=self.runs,
                keep_cluster=keep_cluster,
            )
        return result, data

    def test_deploy_failure_is_recorded_and_tears_down(self):
        (code, result, run_dir), data = self._run(
            0, up_error=lifecycle.DeployFailure("readiness", "startup_timeout", "boom")
        )
        self.assertEqual(code, 1)
        self.assertEqual(result["schema_version"], 2)
        self.assertEqual(result["status"], "deploy_failed")
        self.assertEqual(
            result["failure_attribution"],
            {"phase": "readiness", "reason": "startup_timeout", "message": "boom"},
        )
        self.assertEqual(result["suites"], [])
        self.assertNotIn("build", result)
        self.assertTrue(os.path.exists(os.path.join(run_dir, "run.json")))
        self.assertIn("logs/deploy.log", result["artifacts"])
        self.assertIn(os.path.join("logs", "services", "master.out"), result["artifacts"])
        self.assertTrue(os.path.isfile(os.path.join(run_dir, "logs", "deploy.log")))
        self.assertEqual(runner.exit_code(result), 1)
        source_log = os.path.join(data["dirs"]["logs"], "master.out")
        self.assertEqual(os.path.getsize(source_log), 0)
        with open(
            os.path.join(run_dir, "logs", "services", "master.out"), "r", encoding="utf-8"
        ) as handle:
            self.assertEqual(handle.read(), "service log\n")

    def test_aborted_suite_maps_to_exit_2_and_passes_mount(self):
        (code, result, _), data = self._run(2)
        self.assertEqual(code, 2)
        self.assertEqual(result["status"], "aborted")
        self.assertEqual(result["failure_attribution"]["reason"], "suite_aborted")
        with open(self.argv_log, "r", encoding="utf-8") as handle:
            invocations = handle.read().splitlines()
        suite_lines = [line for line in invocations if line.startswith("invocation:run ")]
        self.assertEqual(len(suite_lines), 1)
        self.assertIn("--suite ltp:posix-cv-smoke", suite_lines[0])
        self.assertIn("--mount %s" % data["instance"]["mount_path"], suite_lines[0])

    def test_failed_suite_maps_to_exit_1(self):
        (code, result, _), _ = self._run(1)
        self.assertEqual(code, 1)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["failure_attribution"]["reason"], "suite_failed")

    def test_keep_cluster_skips_teardown(self):
        (code, result, _), data = self._run(
            0, down_error=AssertionError("teardown must not run"), keep_cluster=True
        )
        self.assertEqual(code, 0)
        self.assertEqual(result["status"], "passed")
        self.assertNotIn("teardown", [entry["name"] for entry in result["deploy"]])
        source_log = os.path.join(data["dirs"]["logs"], "master.out")
        self.assertGreater(os.path.getsize(source_log), 0)

    def test_incomplete_teardown_keeps_service_logs(self):
        cleanup = dict(self._cleanup(), processes_left=1)
        (code, result, _), data = self._run(0, cleanup=cleanup)
        self.assertEqual(code, 1)
        self.assertEqual(result["failure_attribution"]["reason"], "cleanup_incomplete")
        source_log = os.path.join(data["dirs"]["logs"], "master.out")
        self.assertGreater(os.path.getsize(source_log), 0)


if __name__ == "__main__":
    unittest.main()
