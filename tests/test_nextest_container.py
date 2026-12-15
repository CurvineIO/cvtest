"""nextest container script: retry flag forwarding and input validation.

The script normally runs inside the tests image, so this drives it against a
fake cargo and a temp workspace; only the retry argument assembly is under
test, not the nextest run itself.
"""

import os
import subprocess
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "lanes", "nextest_container.sh")

CARGO_STUB = """\
#!/usr/bin/env bash
set -euo pipefail
printf '%s\\n' "$@" > "$CARGO_ARGS_FILE"
profile=ci-no-ufs
while [[ $# -gt 0 ]]; do
  if [[ "$1" == "--profile" ]]; then
    profile="$2"
  fi
  shift
done
mkdir -p "$WORKSPACE_DIR/target/nextest/$profile"
cat > "$WORKSPACE_DIR/target/nextest/$profile/junit.xml" <<'XML'
<?xml version="1.0" encoding="UTF-8"?>
<testsuites>
  <testsuite name="suite" tests="1" failures="0">
    <testcase name="ok" classname="pkg::ok"/>
  </testsuite>
</testsuites>
XML
"""

CONVERT_STUB = """\
import json
import os
import sys

suite_dir = sys.argv[1]
with open(os.path.join(suite_dir, "test_summary.json"), "w",
          encoding="utf-8") as handle:
    json.dump({
        "total_tests": 1,
        "passed_tests": 1,
        "failed_tests": 0,
        "skipped_tests": 0,
        "success_rate": 1.0,
        "test_cases": [],
    }, handle)
"""


class NextestContainerRetriesTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(subprocess.run, ["rm", "-rf", self.root])
        self.home = os.path.join(self.root, "home")
        self.workspace = os.path.join(self.root, "workspace")
        self.bin = os.path.join(self.root, "bin")
        for path in (self.home, self.bin,
                     os.path.join(self.workspace, "curvine-tests", "regression")):
            os.makedirs(path)
        self.write_executable(os.path.join(self.bin, "cargo"), CARGO_STUB)
        self.write_executable(
            os.path.join(self.workspace, "curvine-tests", "regression",
                         "nextest_junit_to_summary.py"),
            "#!/usr/bin/env python3\n" + CONVERT_STUB,
            python=True)
        self.baseline = os.path.join(self.root, "known-failures.txt")
        with open(self.baseline, "w", encoding="utf-8") as handle:
            handle.write("# empty baseline\n")
        self.runs = os.path.join(self.root, "runs")
        os.makedirs(self.runs)
        self.cargo_args = os.path.join(self.root, "cargo-args.txt")

    def write_executable(self, path, body, python=False):
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(body)
        os.chmod(path, 0o755)

    def run_script(self, retries=None, skips=None):
        env = {
            "HOME": self.home,
            "PATH": self.bin + os.pathsep + os.environ["PATH"],
            "WORKSPACE_DIR": self.workspace,
            "CVTEST_DIR": ROOT,
            "RUNS_DIR": self.runs,
            "RUN_ID": "nextest",
            "EXPECTED_COMMIT": "a" * 40,
            "EXPECTED_VERSION": "test-abcdef1",
            "NEXTEST_CONFIG": os.path.join(self.root, "nextest.toml"),
            "NEXTEST_PROFILE": "ci-no-ufs",
            "NEXTEST_FEATURES": "curvine-server/fault-injection",
            "KNOWN_FAILURES": self.baseline,
            "CARGO_ARGS_FILE": self.cargo_args,
        }
        if retries is not None:
            env["NEXTEST_RETRIES"] = retries
        if skips is not None:
            path = os.path.join(self.root, "nextest-skips.txt")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(skips)
            env["NEXTEST_SKIPS"] = path
        return subprocess.run(["bash", SCRIPT], env=env,
                              capture_output=True, text=True)

    def recorded_args(self):
        with open(self.cargo_args, "r", encoding="utf-8") as handle:
            return handle.read().splitlines()

    def test_retries_are_absent_by_default(self):
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("--retries", self.recorded_args())

    def test_retries_are_forwarded_to_nextest(self):
        result = self.run_script(retries="2")
        self.assertEqual(result.returncode, 0, result.stderr)
        args = self.recorded_args()
        self.assertIn("--retries", args)
        self.assertEqual(args[args.index("--retries") + 1], "2")

    def test_zero_retries_keeps_the_flag_out(self):
        result = self.run_script(retries="0")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("--retries", self.recorded_args())

    def test_a_non_numeric_retry_count_is_rejected(self):
        result = self.run_script(retries="soon")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("NEXTEST_RETRIES", result.stderr)
        self.assertFalse(os.path.exists(self.cargo_args))

    def test_stale_cases_are_skipped_by_name(self):
        result = self.run_script(skips=(
            "# stale test-side cases\n"
            "\n"
            "curvine-server::journal_test::test_x\n"
            "  curvine-proto::proto_pipeline_test::test_y  \n"))
        self.assertEqual(result.returncode, 0, result.stderr)
        args = self.recorded_args()
        self.assertEqual(args.count("-E"), 1)
        self.assertNotIn("--skip", args)
        expression = args[args.index("-E") + 1]
        self.assertEqual(expression,
                         "not ((binary_id(=curvine-server::journal_test) & "
                         "test(=test_x)) | (binary_id(=curvine-proto::"
                         "proto_pipeline_test) & test(=test_y)))")

    def test_no_skip_list_keeps_the_filter_out(self):
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("-E", self.recorded_args())

    def test_the_suite_verdict_still_comes_from_the_merged_run(self):
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        run_json = os.path.join(self.runs, "nextest", "run.json")
        with open(run_json, "r", encoding="utf-8") as handle:
            self.assertIn('"status": "passed"', handle.read())


if __name__ == "__main__":
    unittest.main()
