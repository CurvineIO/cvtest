import json
import os
import re
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from cvdeploy import lifecycle, runner  # noqa: E402

TOPOLOGY = {
    "role": "client",
    "master_host": "192.0.2.10",
    "worker_host": "192.0.2.10",
    "client_host": "192.0.2.11",
}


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
                            "success_rate": 150.0})
        _, rate = runner._suite_stats(path)
        self.assertEqual(rate, 1.0)

    def test_percentage_rate_is_normalized(self):
        path = self._write({"counts": {"total": 162, "passed": 104,
                                       "failed": 8, "skipped": 50},
                            "success_rate": 64.2})
        counts, rate = runner._suite_stats(path)
        self.assertEqual(counts["passed"], 104)
        self.assertAlmostEqual(rate, 0.642)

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
                "image_kind": "digest",
                "toolchain": "rustc test",
                "package_version": "main-dec55ca3",
            },
        )

    def test_local_image_id_is_marked_local(self):
        data = {
            "artifact": {"version": "main-dec55ca3"},
            "build": {
                "commit": "dec55ca3" + "0" * 32,
                "image": "sha256:" + "c" * 64,
                "toolchain": "rustc test",
                "dirty": False,
            },
        }
        self.assertEqual(runner._build_provenance(data)["image_kind"], "local")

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

    def test_known_failures_are_green(self):
        self.assertEqual(runner.exit_code(self._result("known_failures")), 0)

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

    def test_writes_schema_v3_build_failed_evidence(self):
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
        self.assertEqual(result["schema_version"], 3)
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
        self.assertEqual(result["build"]["image_kind"], "digest")
        self.assertIn(os.path.join("logs", "build.log"), result["artifacts"])
        self.assertIn("build-version", result["artifacts"])
        on_disk = os.path.join(run_dir, "run.json")
        self.assertTrue(os.path.isfile(on_disk))
        with open(on_disk, "r", encoding="utf-8") as handle:
            self.assertEqual(json.load(handle)["status"], "build_failed")
        self.assertTrue(os.path.isfile(os.path.join(run_dir, "logs", "build.log")))
        self.assertTrue(os.path.isfile(os.path.join(run_dir, "build-version")))

    def test_local_image_id_is_marked_local(self):
        data = json.load(open(self.manifest_path, encoding="utf-8"))
        data["build"]["image"] = "sha256:" + "c" * 64
        with open(self.manifest_path, "w", encoding="utf-8") as handle:
            json.dump(data, handle)
        _code, result, _run_dir = runner.record_build_failure(
            self.manifest_path, self.run_dir
        )
        self.assertEqual(result["build"]["image_kind"], "local")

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

    def _stub(self, code, result=None):
        path = os.path.join(self.tmp, "stub-cvtest")
        script = (
            "#!/bin/sh\n"
            'printf "invocation:%%s\\n" "$*" >> "$STUB_ARGV"\n'
            "json=\nprev=\n"
            'for arg in "$@"; do [ "$prev" = "--json" ] && json=$arg; prev=$arg; done\n'
            'if [ -n "$json" ] && [ -n "${STUB_RESULT:-}" ]; then cp "$STUB_RESULT" "$json"; fi\n'
            "exit %d\n" % code
        )
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(script)
        os.chmod(path, 0o755)
        return path

    def _run(self, code, up_error=None, down_error=None, keep_cluster=False, cleanup=None,
             run_id=None, suite_deadline=0, result=None):
        data = self._manifest()
        ports = {
            "master_rpc": 18995,
            "journal_rpc": 18996,
            "worker_rpc": 18997,
            "master_web": 19001,
            "worker_web": 19002,
        }
        stub = self._stub(code, result)
        service_logs = data["dirs"]["logs"]
        os.makedirs(service_logs, exist_ok=True)
        with open(os.path.join(service_logs, "master.out"), "w", encoding="utf-8") as handle:
            handle.write("service log\n")
        from contextlib import ExitStack

        env = {"STUB_ARGV": self.argv_log}
        if result is not None:
            result_path = os.path.join(self.tmp, "stub-result.json")
            with open(result_path, "w", encoding="utf-8") as handle:
                json.dump(result, handle)
            env["STUB_RESULT"] = result_path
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
            stack.enter_context(mock.patch.dict(os.environ, env))
            result = runner.run(
                "manifest.json",
                "ltp:posix-cv-smoke",
                cvtest_bin=stub,
                runs_dir=self.runs,
                keep_cluster=keep_cluster,
                run_id=run_id,
                suite_deadline=suite_deadline,
                topology=TOPOLOGY,
            )
        return result, data

    def test_deploy_failure_is_recorded_and_tears_down(self):
        (code, result, run_dir), data = self._run(
            0, up_error=lifecycle.DeployFailure("readiness", "startup_timeout", "boom")
        )
        self.assertEqual(code, 1)
        self.assertEqual(result["schema_version"], 3)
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

    def _ltp_payload(self, tags):
        log = os.path.join(self.tmp, "runltp.log")
        with open(log, "w", encoding="utf-8") as handle:
            handle.write("startup='now'\n")
            for tag in tags:
                handle.write("tag=%s stat=1 core=no\n" % tag)
        return {"tool": "ltp", "suite": "ltp:posix-cv-smoke", "return_code": 1,
                "log_file": log, "passed_count": 0, "failed_count": len(tags),
                "skipped_count": 0, "total_count": len(tags), "success_rate": 0.0,
                "test_cases": [{"name": tag, "status": "FAILED"} for tag in tags]}

    def _baseline(self, tags):
        root = os.path.join(self.tmp, "cvtest-root")
        known = os.path.join(root, "suites", "ltp", "known-failures")
        os.makedirs(known, exist_ok=True)
        os.makedirs(os.path.join(root, "suites", "ltp", "exclusions"),
                    exist_ok=True)
        with open(os.path.join(known, "posix-cv-smoke.txt"), "w",
                  encoding="utf-8") as handle:
            handle.write("# accepted\n" + "\n".join(tags) + "\n")
        return mock.patch.object(runner, "CVTEST_ROOT", root)

    def test_known_only_ltp_failures_are_green(self):
        payload = self._ltp_payload(["chmod01", "open01"])
        with self._baseline(["chmod01", "open01"]):
            (code, result, run_dir), _ = self._run(1, result=payload)
        self.assertEqual(code, 0)
        self.assertEqual(result["status"], "known_failures")
        self.assertIsNone(result["failure_attribution"])
        suite = result["suites"][0]
        self.assertEqual(suite["status"], "passed")
        self.assertEqual(suite["classification"],
                         {"known": 2, "new": 0, "stale": 0})
        self.assertEqual(suite["counts"]["failed"], 2)
        self.assertEqual(suite["counts"]["real_failed"], 0)
        self.assertEqual(result["failure_groups"][0]["class"],
                         "pre_existing_failure")
        sibling = os.path.join(run_dir, "suites", "ltp_posix-cv-smoke",
                               "known_failures.json")
        self.assertTrue(os.path.isfile(sibling))
        with open(sibling, "r", encoding="utf-8") as handle:
            written = json.load(handle)
        self.assertEqual(written["known_cases"], ["chmod01", "open01"])
        self.assertEqual(written["new_cases"], [])
        self.assertIn("suites/ltp_posix-cv-smoke/known_failures.json",
                      result["artifacts"])

    def test_new_ltp_failure_keeps_the_lane_red(self):
        payload = self._ltp_payload(["chmod01", "open01"])
        with self._baseline(["chmod01"]):
            (code, result, _), _ = self._run(1, result=payload)
        self.assertEqual(code, 1)
        self.assertEqual(result["status"], "failed")
        suite = result["suites"][0]
        self.assertEqual(suite["status"], "failed")
        self.assertEqual(suite["classification"],
                         {"known": 1, "new": 1, "stale": 0})
        self.assertEqual(suite["counts"]["real_failed"], 1)
        self.assertEqual(result["failure_groups"][0]["class"], "unknown_failure")

    def test_timed_out_suite_is_not_downgraded_by_the_baseline(self):
        payload = self._ltp_payload(["chmod01"])
        payload["timed_out"] = True
        with self._baseline(["chmod01"]):
            (code, result, _), _ = self._run(1, result=payload)
        self.assertEqual(code, 1)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["failure_attribution"]["reason"], "suite_failed")

    def _suite_invocation(self):
        with open(self.argv_log, "r", encoding="utf-8") as handle:
            lines = [line for line in handle.read().splitlines()
                     if line.startswith("invocation:run ")]
        self.assertEqual(len(lines), 1)
        return lines[0]

    def test_suite_deadline_is_forwarded_as_timeout(self):
        deadline = int(time.time()) + 600
        self._run(1, suite_deadline=deadline)
        match = re.search(r"--timeout (\d+)", self._suite_invocation())
        self.assertIsNotNone(match)
        self.assertGreaterEqual(int(match.group(1)), 590)
        self.assertLessEqual(int(match.group(1)), 600)

    def test_expired_deadline_still_attempts_one_minute(self):
        self._run(1, suite_deadline=int(time.time()) - 5000)
        self.assertIn("--timeout 60", self._suite_invocation())

    def test_no_deadline_forwards_no_timeout(self):
        self._run(1)
        self.assertNotIn("--timeout", self._suite_invocation())

    def test_timed_out_suite_is_attributed_as_a_timeout(self):
        payload = {"tool": "ltp", "suite": "ltp:posix-cv-smoke", "status": "timed_out",
                   "timed_out": True, "return_code": 124, "passed_count": 3,
                   "failed_count": 1, "skipped_count": 0, "total_count": 4,
                   "success_rate": 75.0, "test_cases": []}
        (code, result, _), _ = self._run(
            1, suite_deadline=int(time.time()) + 300, result=payload
        )
        self.assertEqual(code, 1)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["failure_attribution"]["phase"], "suite")
        self.assertEqual(result["failure_attribution"]["reason"], "suite_failed")
        self.assertRegex(result["failure_attribution"]["message"], r"timed out after \d+s")
        self.assertEqual(result["suites"][0]["counts"]["total"], 4)

    def test_host_run_id_names_the_run_directory(self):
        (code, result, run_dir), _ = self._run(0, run_id="20261207_000000-p1-main")
        self.assertEqual(code, 0)
        self.assertEqual(result["run_id"], "20261207_000000-p1-main")
        self.assertEqual(run_dir, os.path.join(self.runs, "20261207_000000-p1-main"))
        self.assertTrue(os.path.isfile(os.path.join(run_dir, "run.json")))

    def test_invalid_run_id_is_rejected(self):
        with self.assertRaises(ValueError):
            self._run(0, run_id="../escape")

    def test_keep_cluster_skips_teardown(self):
        (code, result, _), data = self._run(
            0, down_error=AssertionError("teardown must not run"), keep_cluster=True
        )
        self.assertEqual(code, 0)
        self.assertEqual(result["status"], "passed")
        self.assertNotIn("teardown", [entry["name"] for entry in result["deploy"]])
        source_log = os.path.join(data["dirs"]["logs"], "master.out")
        self.assertGreater(os.path.getsize(source_log), 0)

    def test_missing_or_all_role_topology_is_rejected(self):
        for topology in (None, {}, dict(TOPOLOGY, role="all"),
                         {"role": "server", "master_host": "10.0.0.1",
                          "worker_host": "10.0.0.2", "client_host": "10.0.0.3"}):
            with self.assertRaises(ValueError):
                runner.run("manifest.json", "ltp:posix-cv-smoke",
                           cvtest_bin=self._stub(0), runs_dir=self.runs,
                           topology=topology)

    def test_incomplete_teardown_keeps_service_logs(self):
        cleanup = dict(self._cleanup(), processes_left=1)
        (code, result, _), data = self._run(0, cleanup=cleanup)
        self.assertEqual(code, 1)
        self.assertEqual(result["failure_attribution"]["reason"], "cleanup_incomplete")
        source_log = os.path.join(data["dirs"]["logs"], "master.out")
        self.assertGreater(os.path.getsize(source_log), 0)


class LtpEvidenceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def tearDown(self):
        for name in os.listdir(self.tmp):
            os.unlink(os.path.join(self.tmp, name))
        os.rmdir(self.tmp)

    def _result(self, log_text, cases):
        log_path = os.path.join(self.tmp, "runltp.log")
        with open(log_path, "w", encoding="utf-8") as handle:
            handle.write(log_text)
        json_path = os.path.join(self.tmp, "result.json")
        with open(json_path, "w", encoding="utf-8") as handle:
            json.dump({"return_code": 1, "log_file": log_path,
                       "test_cases": cases}, handle)
        return json_path

    def test_exclusions_and_report_consistency(self):
        cases = [{"name": "gf01", "status": "FAILED"},
                 {"name": "chmod01", "status": "FAILED"}]
        path = self._result(
            "startup='now'\ntag=gf01 stat=1 core=no\ntag=chmod01 stat=1 core=no\n", cases
        )
        counts, failed_cases, contexts = runner._ltp_evidence(
            path, "ltp:posix-cv-smoke", 2)
        self.assertEqual(counts["real_failed"], 1)
        self.assertEqual(counts["report_errors"], 0)
        self.assertEqual(counts["source_failed"], 2)
        self.assertEqual([case["case"] for case in failed_cases], ["chmod01", "gf01"])
        self.assertEqual(failed_cases[0]["group"], "g-ltp-posix-cv-smoke")
        # Without an output block the detail is the stat summary, which still
        # sanitizes into a line ("gf01 1 no"); the candidates mirror exactly
        # what key_error would have published.
        self.assertEqual(sorted(contexts), ["chmod01", "gf01"])
        self.assertEqual(contexts["gf01"]["context"], ["gf01 1 no"])

    def test_log_and_result_disagreement_counts(self):
        cases = [{"name": "gf01", "status": "FAILED"},
                 {"name": "chmod01", "status": "FAILED"}]
        path = self._result(
            "startup='now'\ntag=gf01 stat=1 core=no\ntag=chmod01 stat=0 core=no\n", cases
        )
        counts, _, _ = runner._ltp_evidence(path, "ltp:posix-cv-smoke", 2)
        self.assertEqual(counts["report_errors"], 1)
        self.assertEqual(counts["source_failed"], 1)

    def test_xfstests_failed_cases_come_from_result_json(self):
        path = os.path.join(self.tmp, "result.json")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump({
                "test_cases": [
                    {"name": "generic/001", "status": "PASSED"},
                    {"name": "generic/035", "status": "FAILED"},
                    {"name": "generic/089", "status": "FAILED"},
                    {"name": "generic/795", "status": "FAILED"},
                    {"name": "/abs/name", "status": "FAILED"},
                ],
                "known_failures": {
                    "known_cases": ["generic/035"], "new_cases": [],
                    "stale_entries": ["generic/363"],
                },
            }, handle)
        with open(os.path.join(self.tmp, "run.log"), "w", encoding="utf-8") as handle:
            handle.write(
                "generic/035        - output mismatch (see /runs/x/035.out.bad)\n"
                "    --- /opt/xfstests/tests/generic/035.out\t2026-12-11 14:37:38\n"
                "    +++ /runs/x/035.out.bad\t2026-12-13 19:30:35\n"
                "    @@ -1,3 +1,4 @@\n"
                "     QA output created by 035\n"
                "    +nlink is 1, should be 0\n"
                "generic/089        - output mismatch (see /runs/x/089.out.bad)\n"
                "    --- /opt/xfstests/tests/generic/089.out\n"
                "    +++ /runs/x/089.out.bad\n"
                "    -completed 50 iterations\n"
                "    +can't lock lock file t_mtab~: No such file or directory\n"
                "generic/795        - output mismatch (see /runs/x/795.out.bad)\n"
                "    --- /opt/xfstests/tests/generic/795.out\n"
                "    +++ /runs/x/795.out.bad\n"
                "    +SCRATCH_MNT/orig1 SCRATCH_MNT/fsv1 differ: char 5177345, line 20560\n"
                "generic/097         0s\n"
            )
        failed_cases, classification, source_failed, contexts = (
            runner._xfstests_evidence(path, "xfstests:generic"))
        self.assertEqual([case["case"] for case in failed_cases],
                         ["generic/035", "generic/089", "generic/795"])
        self.assertEqual(failed_cases[0]["group"], "g-xfstests-generic")
        self.assertEqual(failed_cases[0]["error"], "nlink is 1, should be 0")
        # The added line wins over the removed golden line.
        self.assertEqual(
            failed_cases[1]["error"],
            "can t lock lock file t_mtab : No such file or directory")
        # The diff line is only hex-shaped offsets, so the sanitizer drops it
        # and the record keeps the safe generic signature.
        self.assertEqual(failed_cases[2]["error"], "output mismatch")
        self.assertEqual(classification, {"known": 1, "new": 0, "stale": 1})
        # The log's distinct mismatch blocks are the log-side count the report
        # reconciles against result.json (which also lists /abs/name).
        self.assertEqual(source_failed, 3)
        # Candidates keep the lines that lost the first-pick rule, and the
        # added line leads the list. A block whose only line is unpublishable
        # (hex-shaped offsets) contributes no candidates at all.
        self.assertEqual(sorted(contexts), ["generic/035", "generic/089"])
        self.assertEqual(contexts["generic/035"]["context"][0],
                         "nlink is 1, should be 0")
        self.assertIn("completed 50 iterations",
                      contexts["generic/089"]["context"])

    def test_xfstests_without_a_log_has_no_source_count(self):
        suite_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, suite_dir, True)
        path = os.path.join(suite_dir, "result.json")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump({"test_cases": [{"name": "generic/001", "status": "FAILED"}]},
                      handle)
        failed_cases, classification, source_failed, contexts = (
            runner._xfstests_evidence(path, "xfstests:generic"))
        self.assertEqual([case["case"] for case in failed_cases], ["generic/001"])
        self.assertIsNone(classification)
        self.assertIsNone(source_failed)
        self.assertEqual(contexts, {})

    def test_error_candidates_are_written_beside_the_suite(self):
        rel = runner._write_error_context(
            self.tmp, os.path.join("suites", "ltp_x"), "ltp:x",
            {"chmod01": {"error": "TFAIL chmod failed",
                         "context": ["TFAIL chmod failed", "left 1 right 2"]}})
        self.assertEqual(rel, os.path.join("suites", "ltp_x", "error_candidates.json"))
        with open(os.path.join(self.tmp, "error_candidates.json"), encoding="utf-8") as fh:
            data = json.load(fh)
        self.assertEqual(data["suite"], "ltp:x")
        self.assertEqual(data["cases"]["chmod01"]["context"][1], "left 1 right 2")

    def test_no_candidates_means_no_file(self):
        self.assertIsNone(runner._write_error_context(
            self.tmp, "suites/ltp_x", "ltp:x", {}))

    def test_attribution_groups_every_case(self):
        suites = [{
            "suite": "ltp:posix-cv-smoke",
            "failed_cases": [{"case": "gf20", "group": "g-ltp-posix-cv-smoke"}],
        }]
        groups, risks = runner._attribution(suites)
        self.assertEqual(groups[0]["id"], "g-ltp-posix-cv-smoke")
        self.assertEqual(groups[0]["cases"], ["gf20"])
        self.assertEqual(groups[0]["class"], "unknown_failure")
        self.assertLessEqual(len(risks[0]), 160)


class LtpBaselineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.root = os.path.join(self.tmp, "cvtest")
        self.known = os.path.join(self.root, "suites", "ltp", "known-failures")
        os.makedirs(self.known)
        os.makedirs(os.path.join(self.root, "suites", "ltp", "exclusions"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_missing_baseline_is_none(self):
        path, tags = runner.ltp_known_failures("ltp:syscalls-jfs", root=self.root)
        self.assertIsNone(path)
        self.assertEqual(tags, set())

    def test_reads_tags_and_comments(self):
        with open(os.path.join(self.known, "syscalls-jfs.txt"), "w",
                  encoding="utf-8") as handle:
            handle.write("# environment gap\nfanotify01   # comment\nopen01\n")
        path, tags = runner.ltp_known_failures("ltp:syscalls-jfs", root=self.root)
        self.assertTrue(path.endswith("syscalls-jfs.txt"))
        self.assertEqual(tags, {"fanotify01", "open01"})

    def test_classify_known_new_stale_and_real_failed(self):
        cases = [{"case": "open01"}, {"case": "mmap01"}, {"case": "gf01"}]
        verdict = runner._ltp_classify(cases, {"gf01"}, 3,
                                       {"open01", "stale01"})
        self.assertEqual(verdict["failed"], 3)
        self.assertEqual(verdict["known"], 1)
        self.assertEqual(verdict["new"], 1)
        self.assertEqual(verdict["stale"], 1)
        self.assertEqual(verdict["real_failed"], 1)
        self.assertEqual(verdict["known_cases"], ["open01"])
        self.assertEqual(verdict["new_cases"], ["mmap01"])
        self.assertEqual(verdict["stale_entries"], ["stale01"])

    def test_attribution_marks_accepted_failures_pre_existing(self):
        suites = [{
            "suite": "ltp:syscalls-jfs",
            "failed_cases": [{"case": "open01", "group": "g-ltp-syscalls-jfs"}],
            "classification": {"known": 1, "new": 0, "stale": 0},
        }]
        groups, risks = runner._attribution(suites)
        self.assertEqual(groups[0]["class"], "pre_existing_failure")
        self.assertEqual(groups[0]["confidence"], "high")
        self.assertIn("baseline", risks[0])


if __name__ == "__main__":
    unittest.main()
