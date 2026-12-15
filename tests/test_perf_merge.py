import importlib.util
import json
import os
import shutil
import tempfile
import unittest

try:
    import jsonschema
except ImportError:  # pragma: no cover - CI installs it
    jsonschema = None

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SPEC = importlib.util.spec_from_file_location(
    "perf_merge", os.path.join(ROOT, "lanes", "perf_merge.py")
)
perf_merge = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(perf_merge)


def fragment(status="passed", metadata=None, fio=None, **extra):
    performance = {
        "status": status,
        "gate_mode": extra.pop("gate_mode", "report_only"),
        "context": {"threads": 16, "small_file_count": 200000,
                    "mount": "fuse", "fs_type": "curvine"},
        "metadata": metadata if metadata is not None else [
            {"item": "Create", "value": 10.5, "value_unit": "ops/s",
             "avg_cost_ms": 1.2, "p99_ms": 5.0, "samples": 10, "errors": 0},
        ],
        "fio": fio if fio is not None else [
            {"item": "Seq write 64KB", "speed_gib_s": 1.5, "iops": 2000.0,
             "avg_cost_ms": 0.4, "samples": 8, "errors": 0},
        ],
    }
    performance.update(extra)
    return {"profile": "perf-benchmark", "performance": performance}


class MergeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.run_dir = os.path.join(self.tmp, "run")
        self.perf_dir = os.path.join(self.run_dir, "perf")
        os.makedirs(self.perf_dir)
        self.run_json = os.path.join(self.run_dir, "run.json")
        self.profile_json = os.path.join(self.perf_dir, "profile.json")
        self._write(self.run_json, {
            "status": "passed",
            "counts": {"total": 3, "passed": 3, "failed": 0, "skipped": 0},
            "artifacts": ["logs/build.log"],
            "failure_groups": [{"id": "g-keep"}],
        })

    def _write(self, path, payload):
        with open(path, "w", encoding="utf-8") as handle:
            if isinstance(payload, str):
                handle.write(payload)
            else:
                json.dump(payload, handle)

    def _run(self):
        with open(self.run_json, "r", encoding="utf-8") as handle:
            return json.load(handle)

    def test_copies_measurements_and_evidence(self):
        self._write(self.profile_json, fragment())
        for name in ("perf-metadata.json", "perf-fio.json", "perf-metadata.log"):
            self._write(os.path.join(self.perf_dir, name), "{}")

        block = perf_merge.merge(self.profile_json, self.run_json, self.perf_dir)

        self.assertEqual(block["status"], "passed")
        self.assertEqual(block["gate_mode"], "report_only")
        self.assertEqual(block["metadata"][0]["item"], "Create")
        self.assertEqual(block["fio"][0]["item"], "Seq write 64KB")
        self.assertEqual(block["context"]["threads"], 16)
        self.assertEqual(block["evidence"], {
            "metadata_json": "perf/perf-metadata.json",
            "fio_json": "perf/perf-fio.json",
        })
        run = self._run()
        self.assertEqual(run["performance"], block)
        self.assertEqual(run["status"], "passed")
        self.assertEqual(run["failure_groups"], [{"id": "g-keep"}])
        for relative in ("perf/profile.json", "perf/perf-metadata.json",
                         "perf/perf-fio.json", "perf/perf-metadata.log"):
            self.assertIn(relative, run["artifacts"])
        self.assertIn("logs/build.log", run["artifacts"])

    def test_never_blocks_the_lane(self):
        self._write(self.profile_json, fragment(status="failed", gate_mode="blocking"))
        block = perf_merge.merge(self.profile_json, self.run_json, self.perf_dir)
        self.assertEqual(block["status"], "failed")
        self.assertEqual(block["gate_mode"], "report_only")
        self.assertEqual(self._run()["status"], "passed")

    def test_the_aborted_seed_becomes_the_job_verdict(self):
        # A container killed before the merge leaves the aborted seed; reaching
        # the merge proves the job deployed and measured.
        self._write(self.run_json, {
            "status": "aborted",
            "failure_attribution": {
                "phase": "suite", "reason": "suite_aborted", "message": "aborted"},
            "artifacts": [],
        })
        self._write(self.profile_json, fragment(status="failed"))
        perf_merge.merge(self.profile_json, self.run_json, self.perf_dir)
        run = self._run()
        self.assertEqual(run["status"], "passed")
        self.assertIsNone(run["failure_attribution"])

    def test_a_recorded_failure_status_is_not_overwritten(self):
        self._write(self.run_json, {
            "status": "deploy_failed",
            "failure_attribution": {"phase": "deploy",
                                    "reason": "process_start_failed",
                                    "message": "no master"},
            "artifacts": [],
        })
        self._write(self.profile_json, fragment())
        perf_merge.merge(self.profile_json, self.run_json, self.perf_dir)
        self.assertEqual(self._run()["status"], "deploy_failed")

    def test_invalid_rows_are_dropped(self):
        self._write(self.profile_json, fragment(metadata=[
            {"item": "lowercase", "value": 1},
            {"item": "Stat", "value": "fast", "samples": -1,
             "unknown": "ignored"},
        ], fio=[]))
        block = perf_merge.merge(self.profile_json, self.run_json, self.perf_dir)
        self.assertEqual(len(block["metadata"]), 1)
        self.assertEqual(block["metadata"][0], {
            "item": "Stat", "value": None, "samples": None,
        })
        self.assertEqual(block["fio"], [])

    def test_missing_performance_block_leaves_the_run_alone(self):
        self._write(self.profile_json, {"profile": "perf-benchmark"})
        before = self._run()
        with self.assertRaises(ValueError):
            perf_merge.merge(self.profile_json, self.run_json, self.perf_dir)
        self.assertEqual(self._run(), before)

    def test_perf_directory_must_live_inside_the_run(self):
        outside = os.path.join(self.tmp, "perf")
        os.makedirs(outside)
        profile = os.path.join(outside, "profile.json")
        self._write(profile, fragment())
        with self.assertRaises(ValueError):
            perf_merge.merge(profile, self.run_json, outside)
        self.assertNotIn("performance", self._run())

    def test_cli_reports_a_missing_fragment(self):
        rc = perf_merge.main([
            "--profile-json", self.profile_json,
            "--run-json", self.run_json,
            "--perf-dir", self.perf_dir,
        ])
        self.assertEqual(rc, 1)
        self.assertNotIn("performance", self._run())

    def test_cli_writes_the_block(self):
        self._write(self.profile_json, fragment())
        rc = perf_merge.main([
            "--profile-json", self.profile_json,
            "--run-json", self.run_json,
            "--perf-dir", self.perf_dir,
        ])
        self.assertEqual(rc, 0)
        self.assertEqual(self._run()["performance"]["status"], "passed")

    @unittest.skipUnless(jsonschema, "jsonschema is not installed")
    def test_merged_run_matches_the_schema(self):
        with open(os.path.join(ROOT, "schemas", "run.schema.json"),
                  encoding="utf-8") as handle:
            schema = json.load(handle)
        run_json = os.path.join(self.run_dir, "run.json")
        shutil.copy(os.path.join(ROOT, "tests", "fixtures",
                                 "run-v3-known-failures.json"), run_json)
        self._write(self.profile_json, fragment())
        perf_merge.merge(self.profile_json, run_json, self.perf_dir)
        with open(run_json, "r", encoding="utf-8") as handle:
            jsonschema.validate(json.load(handle), schema)


if __name__ == "__main__":
    unittest.main()
