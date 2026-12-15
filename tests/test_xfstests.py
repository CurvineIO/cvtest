import contextlib
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from orchestrator import modules, plan

ROOT = Path(__file__).resolve().parent.parent
COMMIT = "a" * 40


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


xfstests = load("xfstests_runner", ROOT / "modules" / "xfstests" / "runner.py")

SAMPLE_LOG = """\
FSTYP         -- fuse
PLATFORM      -- Linux/x86_64 builder 6.8.0-149-generic
MKFS_OPTIONS  --
MOUNT_OPTIONS -- -oallow_other,default_permissions

generic/001 1s ... 0s
generic/002 0s ... 0s
generic/003	[failed, exit status 1]
generic/004	[not run]
	generic/004 -- /opt/xfstests/src/open_by_handle not built
generic/005 0s ... 0s

Ran: generic/001 generic/002 generic/003 generic/005
Not run: generic/004
Failures: generic/003
Failed 1 of 5 tests
"""


class ContractTest(unittest.TestCase):
    def test_module_loads_from_its_directory(self):
        data = modules.load_module(ROOT / "modules" / "xfstests" / "module.json")
        self.assertEqual(data["module"], "xfstests")
        self.assertEqual(data["kind"], "suite")
        self.assertTrue(data["deploy"])
        self.assertEqual(data["build"], ["core", "fuse"])
        self.assertEqual(data["suites"], ["xfstests:generic"])
        self.assertGreater(data["budget"], 0)
        self.assertEqual(data["suite_budgets"]["xfstests:generic"], 5400)
        self.assertEqual(data["max_parallel"], 1)

    def test_cvtest_plan_builds_a_valid_xfstests_plan(self):
        proc = subprocess.run(
            [sys.executable, str(ROOT / "cvtest"), "plan",
             "--module", "xfstests", "--commit", COMMIT],
            cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(plan.validate(data, modules.load_registry(ROOT)), [])
        self.assertEqual([job["id"] for job in data["jobs"]],
                         ["build", "xfstests:generic"])
        self.assertEqual(data["jobs"][0]["targets"], ["core", "fuse"])
        suite = data["jobs"][1]
        self.assertEqual(suite["module"], "xfstests")
        self.assertTrue(suite["deploy"])
        self.assertEqual(suite["depends_on"], ["build"])


class CurationTest(unittest.TestCase):
    def test_the_frozen_list_parses_and_is_sorted(self):
        tests = xfstests.load_curation()
        self.assertGreater(len(tests), 100)
        self.assertEqual(tests, sorted(set(tests), key=xfstests._sort_key))
        for test in tests:
            self.assertRegex(test, r"^generic/\d{3}$")
        self.assertIn("generic/001", tests)

    def test_reflink_and_loop_heavy_cases_are_not_curated(self):
        tests = set(xfstests.load_curation())
        # generic/003 is atime, generic/004 uses flink, generic/430 is
        # copy_file_range: all outside the FUSE surface of the first increment.
        for dropped in ("generic/003", "generic/004", "generic/430"):
            self.assertNotIn(dropped, tests)

    def test_rules_file_covers_every_kind(self):
        rules = xfstests.load_rules()
        self.assertIn("clone", rules["group"])
        self.assertIn("quota", rules["group"])
        self.assertIn("_require_loop", rules["require"])
        self.assertIn("_require_freeze", rules["require"])
        self.assertIn("bmap", rules["command"])
        self.assertIn("chattr", rules["command"])

    def test_a_bad_curation_line_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "curation.txt"
            path.write_text("# ok\ngeneric/001\nnot-a-test\n", encoding="utf-8")
            with self.assertRaises(xfstests.CurationError):
                xfstests.load_curation(path)

    def test_a_bad_rule_line_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "rules.txt"
            path.write_text("group clone\nnonsense\n", encoding="utf-8")
            with self.assertRaises(xfstests.CurationError):
                xfstests.load_rules(path)


class FilterTest(unittest.TestCase):
    """--filter applies fuse-exclude.txt to an xfstests tests/generic tree."""

    def build_tree(self, tmp):
        root = Path(tmp)
        generic = root / "tests" / "generic"
        generic.mkdir(parents=True)
        (generic / "001").write_text(
            "#!/bin/bash\n_begin_fstest auto quick\n", encoding="utf-8")
        (generic / "002").write_text(
            "#!/bin/bash\n_begin_fstest auto quick clone\n", encoding="utf-8")
        (generic / "003").write_text(
            "#!/bin/bash\n_begin_fstest auto quick\n_require_loop\n",
            encoding="utf-8")
        (generic / "004").write_text(
            "#!/bin/bash\n_begin_fstest auto quick\n"
            '_require_xfs_io_command "bmap"\n', encoding="utf-8")
        (generic / "005").write_text(
            "#!/bin/bash\n_begin_fstest auto quick\n", encoding="utf-8")
        (generic / "006").write_text(
            "#!/bin/bash\n# helper without _begin_fstest\n", encoding="utf-8")
        (generic / "001.out").write_text("output\n", encoding="utf-8")
        return root

    def test_group_require_command_and_explicit_rules_apply(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self.build_tree(tmp)
            rules = xfstests.load_rules()
            rules["test"].add("generic/005")
            self.assertEqual(xfstests.select_generic_tests(root, rules),
                             ["generic/001"])

    def test_filter_keeps_tests_when_no_rule_matches(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self.build_tree(tmp)
            rules = {kind: set() for kind in xfstests.RULE_KINDS}
            self.assertEqual(xfstests.select_generic_tests(root, rules),
                             ["generic/001", "generic/002", "generic/003",
                              "generic/004", "generic/005"])


class ParserTest(unittest.TestCase):
    def test_summary_maps_pass_fail_and_skip(self):
        cases = xfstests.parse_check_log(SAMPLE_LOG, return_code=1)
        self.assertEqual(cases, {
            "generic/001": "PASSED",
            "generic/002": "PASSED",
            "generic/003": "FAILED",
            "generic/004": "SKIPPED",
            "generic/005": "PASSED",
        })

    def test_summary_overrides_a_stale_per_test_line(self):
        text = ("generic/001 0s ... 0s\n"
                "Ran: generic/001\n"
                "Failures: generic/001\n"
                "Failed 1 of 1 tests\n")
        self.assertEqual(xfstests.parse_check_log(text, 1),
                         {"generic/001": "FAILED"})

    def test_per_test_lines_are_the_fallback_without_a_summary(self):
        text = ("generic/001 0s ... 0s\n"
                "generic/002\t[failed, exit status 1]\n"
                "generic/003\t[not run]\n"
                "\tgeneric/003 -- xfs_io utility required, skipped this test\n")
        self.assertEqual(xfstests.parse_check_log(text, 1), {
            "generic/001": "PASSED",
            "generic/002": "FAILED",
            "generic/003": "SKIPPED",
        })

    def test_missing_binary_not_run_is_a_skip(self):
        text = ("generic/004\t[not run]\n"
                "\tgeneric/004 -- /opt/xfstests/src/open_by_handle not built\n"
                "Ran: generic/004\n"
                "Not run: generic/004\n")
        self.assertEqual(xfstests.parse_check_log(text, 0),
                         {"generic/004": "SKIPPED"})

    def test_output_mismatch_without_a_summary_is_a_failure(self):
        # An interrupted run may never print `Failures:`; the per-test line is
        # then the only evidence and must not read as a pass.
        text = ("generic/001         3s\n"
                "generic/002        - output mismatch (see /tmp/002.out.bad)\n"
                "    --- tests/generic/002.out\n"
                "    +++ /tmp/002.out.bad\n")
        self.assertEqual(xfstests.parse_check_log(text, 1), {
            "generic/001": "PASSED",
            "generic/002": "FAILED",
        })

    def test_an_interrupted_test_line_is_not_a_pass(self):
        # ./check prints the running test without its timing when killed; the
        # runner's summary can still land on that same line.
        text = ("generic/001         5s\n"
                "generic/002        [cvtest] xfstests:generic: 1 passed, "
                "0 failed, 0 skipped (rc=124)\n")
        self.assertEqual(xfstests.parse_check_log(text, 124), {
            "generic/001": "PASSED",
            "generic/002": "FAILED",
        })
        self.assertEqual(xfstests.parse_check_log("generic/003\n", 124),
                         {"generic/003": "FAILED"})

    def test_expunged_lines_are_not_cases(self):
        text = "generic/009\t[expunged]\nPassed all 0 tests\n"
        self.assertEqual(xfstests.parse_check_log(text, 0), {})

    def test_empty_log_falls_back_to_the_exit_code(self):
        self.assertEqual(xfstests.parse_check_log("", 0), {})
        self.assertEqual(xfstests.parse_check_log("", 1),
                         {"xfstests/run": "FAILED"})

    def test_names_sort_numerically(self):
        text = "Ran: generic/100 generic/002 generic/030\nPassed all 3 tests\n"
        self.assertEqual(list(xfstests.parse_check_log(text, 0)),
                         ["generic/002", "generic/030", "generic/100"])


class PayloadTest(unittest.TestCase):
    def payload(self, text, return_code=0, **kwargs):
        cases = xfstests.parse_check_log(text, return_code)
        return xfstests.build_payload("xfstests:generic", cases, return_code,
                                      "run.log", 1234, **kwargs)

    def test_payload_matches_the_cvtest_ltp_shape(self):
        payload = self.payload(SAMPLE_LOG, 1)
        self.assertEqual(payload["tool"], "xfstests")
        self.assertEqual(payload["suite"], "xfstests:generic")
        self.assertEqual(payload["status"], "completed_with_failures")
        self.assertEqual(payload["counts"], {
            "total": 5, "passed": 3, "failed": 1, "skipped": 1})
        self.assertEqual(payload["passed_count"], 3)
        self.assertEqual(payload["failed_count"], 1)
        self.assertEqual(payload["skipped_count"], 1)
        self.assertEqual(payload["total_count"], 5)
        self.assertEqual(payload["success_rate"], 60.0)
        self.assertEqual(payload["test_cases"][2],
                         {"name": "generic/003", "status": "FAILED"})
        self.assertEqual(payload["test_cases"][3],
                         {"name": "generic/004", "status": "SKIPPED"})

    def test_skip_only_run_is_completed_not_failed(self):
        text = "Ran: generic/004\nNot run: generic/004\n"
        payload = self.payload(text, 1)
        self.assertEqual(payload["status"], "completed")
        self.assertEqual(payload["counts"]["skipped"], 1)

    def test_timeout_status_is_kept(self):
        payload = self.payload(SAMPLE_LOG, 124, timed_out=True)
        self.assertEqual(payload["status"], "timed_out")
        self.assertTrue(payload["timed_out"])

    def test_an_error_payload_reports_zero_counts(self):
        payload = xfstests.build_payload(
            "xfstests:generic", {}, 127, "run.log", error="check missing")
        self.assertEqual(payload["status"], "error")
        self.assertEqual(payload["error"], "check missing")
        self.assertEqual(payload["counts"], {
            "total": 0, "passed": 0, "failed": 0, "skipped": 0})
        self.assertEqual(payload["test_cases"], [])


class RunnerPreconditionTest(unittest.TestCase):
    def run_main(self, argv):
        return xfstests.main(argv)

    def test_missing_check_is_a_clear_failure_not_a_crash(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "result.json"
            code = self.run_main([
                "--xfstests", tmp, "--mount", tmp, "--json", str(out)])
            self.assertEqual(code, 2)
            payload = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(payload["status"], "error")
            self.assertEqual(payload["return_code"], 127)
            self.assertIn("install-xfstests.sh", payload["error"])

    def test_missing_curation_is_a_clear_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            check = Path(tmp) / "check"
            check.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            check.chmod(0o755)
            out = Path(tmp) / "result.json"
            code = self.run_main([
                "--xfstests", tmp, "--mount", tmp, "--json", str(out),
                "--config", str(Path(tmp) / "nope.txt")])
            self.assertEqual(code, 2)
            payload = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(payload["status"], "error")
            self.assertIn("cannot read curation", payload["error"])

    def test_a_mount_that_is_not_a_directory_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            check = Path(tmp) / "check"
            check.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            check.chmod(0o755)
            out = Path(tmp) / "result.json"
            code = self.run_main([
                "--xfstests", tmp, "--mount", str(Path(tmp) / "missing"),
                "--json", str(out)])
            self.assertEqual(code, 2)
            payload = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(payload["status"], "error")
            self.assertIn("not a directory", payload["error"])


class KnownFailuresTest(unittest.TestCase):
    def test_the_frozen_baseline_parses(self):
        known = xfstests.load_known_failures()
        self.assertIn("generic/035", known)
        self.assertNotIn("generic/062", known)

    def test_a_missing_baseline_means_no_known_failures(self):
        self.assertEqual(
            xfstests.load_known_failures("/nonexistent/known-failures.txt"),
            set())

    def test_a_bad_baseline_line_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "known-failures.txt"
            path.write_text("# comment\n\ntests/generic/035\n", encoding="utf-8")
            with self.assertRaises(xfstests.CurationError):
                xfstests.load_known_failures(path)

    def test_classify_splits_known_new_and_stale(self):
        payload = xfstests.build_payload(
            "xfstests:generic",
            {"generic/001": "PASSED", "generic/035": "FAILED",
             "generic/062": "FAILED"},
            1)
        result = xfstests.classify_failures(payload, {"generic/035", "generic/900"})
        self.assertEqual(result["known_cases"], ["generic/035"])
        self.assertEqual(result["new_cases"], ["generic/062"])
        self.assertEqual(result["stale_entries"], ["generic/900"])

    def test_only_new_failures_turn_the_suite_red(self):
        known_only = xfstests.build_payload(
            "xfstests:generic", {"generic/035": "FAILED"}, 1)
        known_only["known_failures"] = xfstests.classify_failures(
            known_only, {"generic/035"})
        self.assertEqual(xfstests.suite_exit_code(known_only), 0)

        with_new = xfstests.build_payload(
            "xfstests:generic", {"generic/035": "FAILED", "generic/062": "FAILED"}, 1)
        with_new["known_failures"] = xfstests.classify_failures(
            with_new, {"generic/035"})
        self.assertEqual(xfstests.suite_exit_code(with_new), 1)

        timed_out = xfstests.build_payload("xfstests:generic", {}, 1,
                                           timed_out=True)
        self.assertEqual(xfstests.suite_exit_code(timed_out), 1)

    def run_fake(self, tmp, baseline_text):
        root = Path(tmp)
        check = root / "check"
        check.write_text(
            "#!/bin/sh\n"
            "echo 'generic/003 0s ... 0s'\n"
            "echo 'Ran: generic/003'\n"
            "echo 'Failures: generic/003'\n"
            "echo 'Failed 1 of 1 tests'\n",
            encoding="utf-8")
        check.chmod(0o755)
        (root / "tests" / "generic").mkdir(parents=True)
        (root / "tests" / "generic" / "003").write_text("", encoding="utf-8")
        curation = root / "curation.txt"
        curation.write_text("generic/003\n", encoding="utf-8")
        baseline = root / "known-failures.txt"
        baseline.write_text(baseline_text, encoding="utf-8")
        out = root / "result.json"
        code = xfstests.main([
            "--xfstests", str(root), "--mount", str(root),
            "--config", str(curation), "--known-failures", str(baseline),
            "--json", str(out)])
        return code, json.loads(out.read_text(encoding="utf-8"))

    def test_run_with_a_listed_failure_exits_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, payload = self.run_fake(tmp, "generic/003\n")
        self.assertEqual(code, 0)
        self.assertEqual(payload["status"], "completed_with_failures")
        self.assertEqual(payload["known_failures"]["known_cases"], ["generic/003"])
        self.assertEqual(payload["known_failures"]["new_cases"], [])

    def test_run_with_an_unlisted_failure_exits_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, payload = self.run_fake(tmp, "# empty baseline\n")
        self.assertEqual(code, 1)
        self.assertEqual(payload["known_failures"]["new_cases"], ["generic/003"])


class CheckLogTest(unittest.TestCase):
    def test_the_wrapper_preamble_survives_a_shared_log(self):
        # cvdeploy opens run.log for the suite's stdout and passes the same
        # path as --log; truncating it there loses the check output.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            check = root / "check"
            check.write_text(
                "#!/bin/sh\n"
                "echo 'generic/001 1s ... 0s'\n"
                "echo 'Ran: generic/001'\n"
                "echo 'Passed all 1 tests'\n",
                encoding="utf-8")
            check.chmod(0o755)
            log = root / "run.log"
            log.write_text("[cvtest] preamble\n", encoding="utf-8")
            with open(log, "a", encoding="utf-8") as out:
                with contextlib.redirect_stdout(out):
                    code, timed_out = xfstests.run_check(
                        root, ["generic/001"], dict(os.environ), log)
            text = log.read_text(encoding="utf-8")
            self.assertEqual((code, timed_out), (0, False))
            self.assertIn("[cvtest] preamble", text)
            self.assertIn("generic/001 1s ... 0s", text)
            self.assertEqual(text.count("generic/001 1s ... 0s"), 1)


class ConfigTest(unittest.TestCase):
    def test_local_config_describes_a_fuse_mount(self):
        text = "\n".join(xfstests.write_local_config(
            "/mnt/curvine", "/tmp/xfstests-scratch", ".curvine", "-oallow_other"))
        self.assertIn("export TEST_DEV=non1", text)
        self.assertIn("export SCRATCH_DEV=non2", text)
        self.assertIn("export TEST_DIR=/mnt/curvine", text)
        self.assertIn("export FSTYP=fuse", text)
        self.assertIn("export FUSE_SUBTYP=.curvine", text)
        self.assertIn("export FUSE_MOUNT_OPTIONS=-oallow_other", text)
        self.assertIn("export TEST_FS_MOUNT_OPTS=-oallow_other", text)


class MountLayoutTest(unittest.TestCase):
    def test_defaults_are_disjoint_dirs_under_the_one_mount(self):
        test_dir, scratch = xfstests.mount_layout("/mnt/curvine-main")
        self.assertEqual(test_dir, Path("/mnt/curvine-main/xfstests/test"))
        self.assertEqual(scratch, Path("/mnt/curvine-main/xfstests/scratch"))
        self.assertNotEqual(test_dir, scratch)

    def test_an_explicit_scratch_is_kept(self):
        test_dir, scratch = xfstests.mount_layout(
            "/mnt/curvine-main", "/data/scratch")
        self.assertEqual(test_dir, Path("/mnt/curvine-main/xfstests/test"))
        self.assertEqual(scratch, Path("/data/scratch"))


class InstallWiringTest(unittest.TestCase):
    """The overlay image must ship the fuse patch: without the apply step the
    suite silently aborts at init, so the wiring itself is under test."""

    def setUp(self):
        self.tools = ROOT / "tools" / "xfstests"

    def test_installer_applies_the_fuse_patch_before_building(self):
        script = (self.tools / "install-xfstests.sh").read_text(encoding="utf-8")
        apply_at = script.index('git -C "$work/src" apply "$patch_file"')
        self.assertLess(apply_at, script.index("make -j"))
        self.assertIn("xfstests-fuse.patch", script)

    def test_image_copies_the_patch_next_to_the_installer(self):
        dockerfile = (self.tools / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("COPY tools/xfstests/xfstests-fuse.patch /tmp/xfstests-fuse.patch",
                      dockerfile)

    def test_patch_rewrites_common_rc(self):
        patch = (self.tools / "xfstests-fuse.patch").read_text(encoding="utf-8")
        self.assertIn("--- a/common/rc", patch)
        self.assertIn("+++ b/common/rc", patch)
        self.assertIn('findmnt -rncv -M "$mnt"', patch)


if __name__ == "__main__":
    unittest.main()
