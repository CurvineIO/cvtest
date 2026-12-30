import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
COMMIT = "a" * 40
IMAGE = "sha256:" + "b" * 64
VERSION = "test-abcdef1"

GO_STUB = """#!/usr/bin/env python3
import json
import os
import sys

PKG = "github.com/curvineio/curvine-csi/pkg/csi"
args = sys.argv[1:]
if os.environ.get("STUB_GO_LOG"):
    with open(os.environ["STUB_GO_LOG"], "a", encoding="utf-8") as handle:
        handle.write(" ".join(args) + "\\n")

def emit(*events):
    for event in events:
        print(json.dumps(event))

if args and args[0] == "vet":
    if os.environ.get("STUB_VET_OUTPUT"):
        sys.stdout.write(os.environ["STUB_VET_OUTPUT"])
    sys.exit(int(os.environ.get("STUB_VET_EXIT", "0")))

if args and args[0] == "test":
    mode = os.environ.get(
        "STUB_RACE_MODE" if "-race" in args else "STUB_TEST_MODE", "pass")
    if mode == "compile":
        emit(
            {"Action": "build-output", "Package": PKG,
             "Output": "pkg/csi/mount.go:10:2: undefined: foo\\n"},
            {"Action": "build-fail", "Package": PKG},
        )
        sys.exit(1)
    if mode == "fail":
        emit(
            {"Action": "run", "Package": PKG, "Test": "TestCSI"},
            {"Action": "output", "Package": PKG, "Test": "TestCSI",
             "Output": "    csi_test.go:12: expected ok, got boom\\n"},
            {"Action": "fail", "Package": PKG, "Test": "TestCSI"},
            {"Action": "fail", "Package": PKG},
        )
        sys.exit(1)
    emit(
        {"Action": "run", "Package": PKG, "Test": "TestCSI"},
        {"Action": "run", "Package": PKG, "Test": "TestCSI/sub"},
        {"Action": "pass", "Package": PKG, "Test": "TestCSI/sub"},
        {"Action": "pass", "Package": PKG, "Test": "TestCSI"},
        {"Action": "pass", "Package": PKG},
    )
    sys.exit(0)

sys.stderr.write("unexpected go args: %r\\n" % (args,))
sys.exit(2)
"""

GOFMT_STUB = """#!/usr/bin/env bash
printf '%s' "${STUB_GOFMT_OUTPUT:-}"
exit "${STUB_GOFMT_EXIT:-0}"
"""


def write_executable(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)


class CsiContainerTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.workspace = self.tmp / "workspace"
        (self.workspace / "curvine-csi").mkdir(parents=True)
        self.runs = self.tmp / "runs"
        self.runs.mkdir()
        self.stubs = self.tmp / "bin"
        write_executable(self.stubs / "go", GO_STUB)
        write_executable(self.stubs / "gofmt", GOFMT_STUB)
        self.go_log = self.tmp / "go.log"

    def run_container(self, **overrides):
        env = dict(os.environ)
        env.pop("HOST_UID", None)
        env.pop("HOST_GID", None)
        env.update({
            "PATH": str(self.stubs) + os.pathsep + env.get("PATH", ""),
            "WORKSPACE_DIR": str(self.workspace),
            "CVTEST_DIR": str(ROOT),
            "RUNS_DIR": str(self.runs),
            "RUN_ID": "csi",
            "EXPECTED_COMMIT": COMMIT,
            "EXPECTED_VERSION": VERSION,
            "IMAGE": IMAGE,
            "CSI_GATE_TIMEOUT": "30",
            "STUB_GO_LOG": str(self.go_log),
        })
        for key in ("CSI_RACE", "CSI_GOPROXY", "CSI_GOTOOLCHAIN",
                    "STUB_GOFMT_OUTPUT", "STUB_GOFMT_EXIT", "STUB_TEST_MODE",
                    "STUB_RACE_MODE", "STUB_VET_OUTPUT", "STUB_VET_EXIT"):
            env.pop(key, None)
        env.update(overrides)
        proc = subprocess.run(
            ["bash", str(ROOT / "lanes" / "csi_container.sh")],
            cwd=str(self.tmp), env=env, capture_output=True, text=True)
        return proc

    def read_run(self):
        path = self.runs / "csi" / "run.json"
        self.assertTrue(path.is_file(), "run.json was not written")
        return json.loads(path.read_text(encoding="utf-8"))

    def go_calls(self):
        if not self.go_log.exists():
            return []
        return self.go_log.read_text(encoding="utf-8").splitlines()

    def test_a_passing_run_writes_gate_evidence_and_finishes(self):
        proc = self.run_container()
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        run = self.read_run()
        self.assertEqual(run["status"], "passed")
        self.assertIsNone(run["failure_attribution"])
        self.assertEqual([entry["suite"] for entry in run["suites"]],
                         ["csi:fmt", "csi:vet", "csi:unit"])
        unit = run["suites"][2]
        self.assertEqual(unit["counts"],
                         {"total": 1, "passed": 1, "failed": 0, "skipped": 0})
        calls = self.go_calls()
        self.assertIn("vet ./...", calls)
        self.assertIn("test ./pkg/csi/... -count=1 -json", calls)
        self.assertFalse(any("-race" in call for call in calls))
        result = json.loads((self.runs / "csi" / "suites" / "csi_gates" /
                             "result.json").read_text(encoding="utf-8"))
        self.assertEqual(result["status"], "passed")
        self.assertEqual([gate["name"] for gate in result["gates"]],
                         ["fmt", "vet", "unit"])
        self.assertIn("suites/csi_gates/result.json", run["artifacts"])
        self.assertIn("suites/csi_gates/fmt.log", run["artifacts"])

    def test_a_failing_test_is_red_with_case_evidence(self):
        proc = self.run_container(STUB_TEST_MODE="fail")
        self.assertEqual(proc.returncode, 1)
        run = self.read_run()
        self.assertEqual(run["status"], "failed")
        self.assertEqual(run["failure_attribution"]["phase"], "tests")
        self.assertEqual(run["failure_attribution"]["reason"], "test_failures")
        unit = run["suites"][2]
        self.assertEqual(unit["status"], "failed")
        self.assertEqual(unit["failed_cases"][0]["case"], "TestCSI")
        self.assertIn("csi_test.go:12", unit["failed_cases"][0]["error"])

    def test_a_compile_failure_is_a_harness_failure(self):
        proc = self.run_container(STUB_TEST_MODE="compile")
        self.assertEqual(proc.returncode, 1)
        run = self.read_run()
        self.assertEqual(run["status"], "failed")
        self.assertEqual(run["failure_attribution"]["reason"],
                         "test_harness_failed")
        unit = run["suites"][2]
        self.assertEqual(unit["failed_cases"][0]["case"], "unit")
        self.assertIn("pkg/csi/mount.go:10:2",
                      unit["failed_cases"][0]["error"])

    def test_a_fmt_diff_fails_the_fmt_gate_only(self):
        proc = self.run_container(STUB_GOFMT_OUTPUT="pkg/csi/mount.go\n")
        self.assertEqual(proc.returncode, 1)
        run = self.read_run()
        self.assertEqual(run["status"], "failed")
        fmt = run["suites"][0]
        self.assertEqual(fmt["suite"], "csi:fmt")
        self.assertEqual(fmt["failed_cases"][0]["case"], "fmt")
        self.assertIn("pkg/csi/mount.go", fmt["failed_cases"][0]["error"])
        self.assertEqual([entry["status"] for entry in run["suites"][1:]],
                         ["passed", "passed"])
        # The other gates still ran after fmt failed.
        self.assertIn("test ./pkg/csi/... -count=1 -json", self.go_calls())

    def test_a_vet_error_fails_only_the_vet_gate(self):
        proc = self.run_container(
            STUB_VET_OUTPUT="pkg/csi/mount.go:3:2: vet found an issue\n",
            STUB_VET_EXIT="1")
        self.assertEqual(proc.returncode, 1)
        run = self.read_run()
        vet = run["suites"][1]
        self.assertEqual(vet["suite"], "csi:vet")
        self.assertEqual(vet["status"], "failed")
        self.assertIn("pkg/csi/mount.go:3:2", vet["failed_cases"][0]["error"])
        self.assertEqual(run["suites"][0]["status"], "passed")
        self.assertEqual(run["suites"][2]["status"], "passed")

    def test_race_enables_the_extra_gate(self):
        proc = self.run_container(CSI_RACE="1")
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        run = self.read_run()
        self.assertEqual([entry["suite"] for entry in run["suites"]],
                         ["csi:fmt", "csi:vet", "csi:unit", "csi:race"])
        calls = self.go_calls()
        self.assertTrue(any(call.startswith("test -race ") for call in calls),
                        calls)

    def test_a_race_failure_fails_the_run(self):
        proc = self.run_container(CSI_RACE="1", STUB_RACE_MODE="fail")
        self.assertEqual(proc.returncode, 1)
        run = self.read_run()
        self.assertEqual(run["failure_attribution"]["message"],
                         "csi: race failed")
        race = run["suites"][3]
        self.assertEqual(race["suite"], "csi:race")
        self.assertEqual(race["failed_cases"][0]["case"], "TestCSI")

    def test_an_invalid_race_value_is_rejected(self):
        proc = self.run_container(CSI_RACE="maybe")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("CSI_RACE", proc.stderr)


if __name__ == "__main__":
    unittest.main()
