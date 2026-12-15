import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path

import jsonschema

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location(
    "perf_runner", os.path.join(ROOT, "lanes", "profiles", "perf_runner.py")
)
perf = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(perf)


def performance_schema():
    with open(os.path.join(ROOT, "schemas", "run.schema.json"), encoding="utf-8") as handle:
        schema = json.load(handle)
    block = dict(schema["properties"]["performance"])
    block["$defs"] = schema["$defs"]
    return block


class RowShapeTest(unittest.TestCase):
    def test_metadata_rows_carry_measured_values_only(self):
        rows = perf._metadata_rows({"results": [{
            "item": "Create file",
            "value": 9706.21,
            "cost": 4.12,
            "latency_p50_ms": 8.19,
            "latency_p95_ms": 8.19,
            "latency_p99_ms": 8.19,
            "latency_max_ms": 26.10,
            "latency_samples": 200000,
            "errors": 0,
        }]})
        self.assertEqual(set(rows[0]), {
            "item", "value", "value_unit", "avg_cost_ms", "p50_ms", "p95_ms",
            "p99_ms", "max_ms", "samples", "errors",
        })
        self.assertEqual(rows[0]["value_unit"], "ops/s")
        self.assertNotIn("status", rows[0])
        self.assertNotIn("baseline", rows[0])

    def test_missing_measurements_stay_null(self):
        rows = perf._metadata_rows({"results": [{"item": "Stat file"}]})
        self.assertIsNone(rows[0]["value"])
        self.assertIsNone(rows[0]["value_unit"])
        self.assertIsNone(rows[0]["samples"])

    def test_unexpected_items_are_skipped(self):
        rows = perf._metadata_rows({"results": [{"item": "weird item", "value": 1}]})
        self.assertEqual(rows, [])

    def test_fio_item_matches_baseline_literal(self):
        rows = perf._fio_rows({"tests": [{
            "item": "Sequential write", "block_size": 65536,
            "speed_gib_s": 1.71, "p99_ms": 11.21,
        }]})
        self.assertEqual(rows[0]["item"], "Sequential write 64KB")
        self.assertEqual(rows[0]["speed_gib_s"], 1.71)

    def test_benchmark_json_survives_surrounding_log_lines(self):
        text = (
            "14:38:01 WARN cluster_connector.rs:594 node localhost:8995 "
            "is unavailable\n"
            '{\n  "results": [{"item": "Create file", "value": 2538.5}]\n}\n'
            "Removing benchmark directory: /curvine-fuse/fio-bench\n"
            "Temp path: /curvine-fuse/fio-bench (removed)\n"
        )
        payload = perf._json_payload(text)
        self.assertEqual(payload["results"][0]["value"], 2538.5)
        self.assertIsNone(perf._json_payload("no payload here"))


class MetadataCommandTest(unittest.TestCase):
    def test_metadata_uses_the_direct_client_baseline(self):
        cmd = perf._metadata_command(
            "/test/curvine-cli", "/conf/curvine-cluster.toml", 5000, 40)
        self.assertEqual(cmd[:3], [
            "/test/curvine-cli", "--conf", "/conf/curvine-cluster.toml"])
        self.assertEqual(cmd[cmd.index("--workload") + 1], "metadata")
        self.assertEqual(cmd[cmd.index("--small-file-count") + 1], "5000")
        self.assertEqual(cmd[cmd.index("--threads") + 1], "40")
        self.assertIn("--json", cmd)
        self.assertNotIn("--path", cmd)
        self.assertFalse(any("file://" in part for part in cmd))


class FioCommandTest(unittest.TestCase):
    def test_default_command_keeps_fio_bench_sizing(self):
        cmd = perf._fio_command("/test/fio-bench.py", "/curvine-fuse", 16)
        self.assertNotIn("--file-size", cmd)
        self.assertNotIn("--timeout", cmd)
        self.assertEqual(cmd[cmd.index("--threads") + 1], "16")

    def test_calibration_flags_are_forwarded(self):
        cmd = perf._fio_command("/test/fio-bench.py", "/curvine-fuse", 16,
                                file_size="256M", timeout=600)
        self.assertEqual(cmd[cmd.index("--file-size") + 1], "256M")
        self.assertEqual(cmd[cmd.index("--timeout") + 1], "600")

    def test_zero_timeout_disables_the_per_item_cap(self):
        cmd = perf._fio_command("/test/fio-bench.py", "/curvine-fuse", 16,
                                timeout=0)
        self.assertEqual(cmd[cmd.index("--timeout") + 1], "0")

    def test_fio_threads_decouple_from_metadata_threads(self):
        # The historical caliber is 40 metadata threads with 16 FIO jobs;
        # reusing the metadata thread count would change the FIO table.
        cmd = perf._fio_command("/test/fio-bench.py", "/curvine-fuse", 40,
                                fio_threads=16)
        self.assertEqual(cmd[cmd.index("--threads") + 1], "16")


class DistBinaryTest(unittest.TestCase):
    """build.sh copies binaries into dist/lib; dist/bin only holds scripts."""

    def test_binary_under_lib_is_found(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "build" / "dist" / "lib").mkdir(parents=True)
            (repo / "build" / "dist" / "lib" / "curvine-cli").write_text("")
            self.assertEqual(perf._dist_binary(repo, "curvine-cli"),
                             repo / "build" / "dist" / "lib" / "curvine-cli")

    def test_binary_under_bin_still_works(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "build" / "dist" / "bin").mkdir(parents=True)
            (repo / "build" / "dist" / "bin" / "curvine-cli").write_text("")
            self.assertEqual(perf._dist_binary(repo, "curvine-cli"),
                             repo / "build" / "dist" / "bin" / "curvine-cli")


class FragmentSchemaTest(unittest.TestCase):
    def test_performance_block_validates(self):
        metadata = perf._metadata_rows({"results": [{
            "item": "Create file", "value": 9706.21, "cost": 4.12,
            "latency_p99_ms": 8.19, "latency_samples": 200000, "errors": 0,
        }]})
        fio = perf._fio_rows({"tests": [{
            "item": "Sequential write", "block_size": 65536,
            "speed_gib_s": 1.71, "iops": 28093.88, "samples": 262144, "errors": 0,
        }]})
        block = {
            "status": perf._overall(metadata, fio, True),
            "gate_mode": "report_only",
            "context": {"threads": 40, "small_file_count": 5000,
                        "duration_seconds": 1234,
                        "mount": "client_fuse", "fs_type": "curvine"},
            "metadata": metadata,
            "fio": fio,
            "evidence": {"metadata_json": "perf-metadata.json",
                         "fio_json": "perf-fio.json"},
        }
        jsonschema.validate(block, performance_schema())
        self.assertEqual(block["status"], "passed")

    def test_incomplete_run_is_failed(self):
        self.assertEqual(perf._overall([], [], False), "failed")
        self.assertEqual(perf._overall([], [], True), "failed")


class BaselineAlignmentTest(unittest.TestCase):
    def setUp(self):
        with open(os.path.join(ROOT, "config", "container-perf-baseline.json"),
                  encoding="utf-8") as handle:
            self.baseline = json.load(handle)

    def test_metadata_items_match_baseline_one_to_one(self):
        baseline_items = [row["item"] for row in self.baseline["metadata"]]
        self.assertEqual(len(baseline_items), 5)
        for item in baseline_items:
            self.assertRegex(item, perf.ITEM_RE)
        payload = {"results": [
            {"item": item, "value": 1.0} for item in baseline_items
        ]}
        emitted = [row["item"] for row in perf._metadata_rows(payload)]
        self.assertEqual(emitted, baseline_items)
        self.assertEqual(len(set(emitted)), len(emitted))

    def test_fio_items_match_baseline_one_to_one(self):
        baseline_items = [row["item"] for row in self.baseline["fio"]]
        sizes = (65536, 262144, 1048576)
        names = ("Sequential write", "Sequential read",
                 "Random write", "Random read")
        expected = ["%s %s" % (name, perf._block_label(size))
                    for size in sizes for name in names]
        self.assertEqual(baseline_items, expected)
        raw = {"tests": [
            {"item": name, "block_size": size, "speed_gib_s": 1.0}
            for size in sizes for name in names
        ]}
        emitted = [row["item"] for row in perf._fio_rows(raw)]
        self.assertEqual(emitted, baseline_items)
        self.assertEqual(len(set(emitted)), len(emitted))


if __name__ == "__main__":
    unittest.main()
