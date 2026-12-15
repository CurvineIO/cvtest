"""The container performance baseline and its provenance.

The baseline is graded against every container-lane perf row, so the file must
stay environment-scoped, cover every table item, and carry the values taken
from the reference performance document.
"""

import importlib.util
import json
import os
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BASELINE = os.path.join(ROOT, "config", "container-perf-baseline.json")
FULL_CHAIN_BASELINE = os.path.join(ROOT, "config", "full-chain-perf-baseline.json")

SPEC = importlib.util.spec_from_file_location(
    "render_public_report", os.path.join(ROOT, "tools", "render_public_report.py")
)
rpr = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(rpr)

METADATA_ITEMS = ["Create file", "Stat file", "Open file", "Rename file", "Delete file"]
FIO_ITEMS = [
    "%s %s %s" % (order, operation, size)
    for size in ("64KB", "256KB", "1MB")
    for order, operation in (("Sequential", "write"), ("Sequential", "read"),
                             ("Random", "write"), ("Random", "read"))
]
METADATA_VALUES = {
    "Create file": (21668.74, 4.09),
    "Stat file": (63487.48, 2.05),
    "Open file": (63113.2, 2.05),
    "Rename file": (30314.48, 4.09),
    "Delete file": (31231.33, 4.09),
}
FIO_VALUES = {
    "Sequential write 64KB": (1.71, 10.94),
    "Sequential read 64KB": (2.28, 12.78),
    "Random write 64KB": (1.77, 10.29),
    "Random read 64KB": (1.12, 19.53),
    "Sequential write 256KB": (2.73, 36.44),
    "Sequential read 256KB": (3.11, 26.08),
    "Random write 256KB": (2.51, 30.28),
    "Random read 256KB": (2.37, 34.34),
    "Sequential write 1MB": (3.45, 191.89),
    "Sequential read 1MB": (2.72, 108.53),
    "Random write 1MB": (3.09, 229.64),
    "Random read 1MB": (2.15, 135.27),
}


def load(path=BASELINE):
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


class ContainerBaselineTest(unittest.TestCase):
    def test_the_renderer_defaults_to_the_container_baseline(self):
        self.assertEqual(rpr.BASELINE_PATH, BASELINE)
        self.assertEqual(rpr.load_baseline().get("environment"), "cloud-container")

    def test_the_baseline_is_taken_from_the_reference_document(self):
        data = load()
        self.assertEqual(data["schema_version"], 2)
        self.assertEqual(data["gate_mode"], "report_only")
        self.assertRegex(data["collected_at"], r"^\d{4}-\d{2}-\d{2}$")
        self.assertIn("Curvine reference performance baseline", data["source"])
        self.assertNotIn("runs", data)
        for table in ("metadata", "fio"):
            for row in data[table]:
                self.assertNotIn("observed", row, row["item"])

    def test_reference_environment_and_workload_are_recorded(self):
        data = load()
        env = data["reference_environment"]
        self.assertEqual(env["cluster"], "test")
        self.assertEqual(env["node_pool"], "curvine-test")
        self.assertEqual(env["instance_type"], "ecs.i5.4xlarge")
        self.assertEqual(env["cpus"], 16)
        workload = data["workload"]
        self.assertEqual(
            workload["metadata_command"],
            "bin/cv bench --workload metadata -p 40 --small-file-count 5000")
        self.assertEqual(workload["metadata_file_count"], 200000)
        self.assertEqual(workload["fio_concurrency"], 16)
        self.assertEqual(workload["fio_block_sizes"], ["64KB", "256KB", "1MB"])

    def test_metadata_values_match_the_reference_document(self):
        data = load()
        for row in data["metadata"]:
            self.assertEqual((row["value"], row["p99_ms"]),
                             METADATA_VALUES[row["item"]], row["item"])
            self.assertEqual(row["value_unit"], "ops/s")

    def test_fio_values_match_the_reference_document(self):
        data = load()
        for row in data["fio"]:
            self.assertEqual((row["speed_gib_s"], row["p99_ms"]),
                             FIO_VALUES[row["item"]], row["item"])

    def test_both_configs_keep_the_same_items_and_values(self):
        container = load()
        full = load(FULL_CHAIN_BASELINE)
        self.assertIn("Curvine reference performance baseline", full["source"])
        for table, value_key in (("metadata", "value"), ("fio", "speed_gib_s")):
            self.assertEqual(
                [(row["item"], row[value_key], row["p99_ms"]) for row in container[table]],
                [(row["item"], row[value_key], row["p99_ms"]) for row in full[table]])

    def test_both_tables_keep_the_canonical_items(self):
        data = load()
        self.assertEqual([row["item"] for row in data["metadata"]], METADATA_ITEMS)
        self.assertEqual([row["item"] for row in data["fio"]], FIO_ITEMS)

    def test_baselined_rows_get_a_verdict(self):
        data = load()
        for table, key in (("metadata", "value"), ("fio", "speed_gib_s")):
            for row in data[table]:
                base = {"value": row[key], "p99_ms": row["p99_ms"]} \
                    if table == "metadata" else \
                    {"speed_gib_s": row[key], "p99_ms": row["p99_ms"]}
                self.assertEqual(rpr._perf_status(row[key], row["p99_ms"], base),
                                 "pass", row["item"])


if __name__ == "__main__":
    unittest.main()
