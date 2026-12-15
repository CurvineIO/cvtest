import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest

try:
    import jsonschema
except ImportError:  # pragma: no cover - optional dependency
    jsonschema = None

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
COMMIT = "a" * 40
IMAGE = "sha256:" + "b" * 64


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


seed = load("run_json_seed", os.path.join(ROOT, "lanes", "run_json_seed.py"))


class RunJsonSeedTest(unittest.TestCase):
    def test_seeded_run_json_matches_the_schema(self):
        run = seed.build("nextest", COMMIT, IMAGE, "1.2.3",
                         started="2026-12-09T00:00:00Z")
        with open(os.path.join(ROOT, "schemas", "run.schema.json"),
                  encoding="utf-8") as handle:
            schema = json.load(handle)
        if jsonschema:
            jsonschema.validate(run, schema)
        self.assertEqual(run["status"], "passed")
        self.assertEqual(run["deploy"], [])
        self.assertEqual(run["suites"], [])
        self.assertEqual(run["build"]["commit"], COMMIT)
        self.assertEqual(run["build"]["toolchain"], "prebuilt")

    def test_a_failure_status_carries_attribution(self):
        run = seed.build("perf", COMMIT, IMAGE, "1.2.3",
                         status="deploy_failed", message="cluster did not start")
        self.assertEqual(run["failure_attribution"]["phase"], "deploy")
        self.assertEqual(run["failure_attribution"]["message"],
                         "cluster did not start")
        with open(os.path.join(ROOT, "schemas", "run.schema.json"),
                  encoding="utf-8") as handle:
            schema = json.load(handle)
        if jsonschema:
            jsonschema.validate(run, schema)

    def test_cli_writes_the_seeded_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "run.json")
            env = dict(os.environ, RUN_ID="nextest", EXPECTED_COMMIT=COMMIT,
                       EXPECTED_VERSION="1.2.3", IMAGE=IMAGE)
            proc = subprocess.run(
                [sys.executable, os.path.join(ROOT, "lanes", "run_json_seed.py"),
                 "--out", out], env=env, capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            with open(out, encoding="utf-8") as handle:
                payload = json.load(handle)
            self.assertEqual(payload["run_id"], "nextest")
            self.assertEqual(payload["build"]["image_kind"], "local")

    def test_missing_identity_is_a_usage_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {key: value for key, value in os.environ.items()
                   if key not in ("RUN_ID", "EXPECTED_COMMIT", "EXPECTED_VERSION")}
            proc = subprocess.run(
                [sys.executable, os.path.join(ROOT, "lanes", "run_json_seed.py"),
                 "--out", os.path.join(tmp, "run.json")],
                env=env, capture_output=True, text=True)
            self.assertEqual(proc.returncode, 2)
            self.assertIn("RUN_ID", proc.stderr)

    def test_container_script_reuses_the_shared_evidence_path(self):
        path = os.path.join(ROOT, "lanes", "nextest_container.sh")
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
        self.assertTrue(os.access(path, os.X_OK))
        # CVTEST_DIR defaults to the /cvtest mount and only moves for tests.
        self.assertIn('cvtest="${CVTEST_DIR:-/cvtest}"', text)
        self.assertIn('"$cvtest/lanes/run_json_seed.py"', text)
        self.assertIn('"$cvtest/lanes/nextest_merge.py"', text)
        self.assertIn('"$cvtest/tools/known_failures.py"', text)
        # The finished_at touch-up imports cvdeploy from the mounted checkout.
        self.assertIn("sys.path.insert(0, sys.argv[2])", text)


if __name__ == "__main__":
    unittest.main()
