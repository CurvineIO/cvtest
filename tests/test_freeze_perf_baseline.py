import importlib.util
import os
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location(
    "freeze_perf_baseline", os.path.join(ROOT, "lanes", "profiles", "freeze_perf_baseline.py")
)
freeze = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(freeze)

CONTEXT = {"threads": 16, "small_file_count": 200000, "mount": "fuse", "fs_type": "curvine"}


def night(value, p99=10.0, status="passed", gate="report_only", context=None):
    return {
        "profile": "perf-benchmark",
        "performance": {
            "status": status,
            "gate_mode": gate,
            "context": dict(CONTEXT if context is None else context),
            "metadata": [{"item": "Create file", "value": value, "value_unit": "ops/s",
                          "p99_ms": p99}],
            "fio": [{"item": "Sequential write 64KB", "speed_gib_s": value / 1000.0,
                     "iops": 100.0, "p99_ms": p99}],
        },
    }


class FreezeTest(unittest.TestCase):
    def test_medians_and_metadata(self):
        baseline = freeze.freeze([night(100 + index) for index in range(5)])
        self.assertEqual(baseline["schema_version"], 2)
        self.assertEqual(baseline["environment"], "container-gha")
        self.assertEqual(baseline["metadata"][0]["value"], 102.0)
        self.assertEqual(baseline["metadata"][0]["value_unit"], "ops/s")
        self.assertEqual(baseline["fio"][0]["p99_ms"], 10.0)
        self.assertEqual(baseline["context"]["threads"], 16)

    def test_fewer_than_five_nights_is_rejected(self):
        with self.assertRaises(ValueError):
            freeze.freeze([night(100 + index) for index in range(4)])

    def test_failed_nights_do_not_count(self):
        nights = [night(100 + index) for index in range(4)] + [night(1, status="failed")]
        with self.assertRaises(ValueError):
            freeze.freeze(nights)

    def test_context_mismatch_is_rejected(self):
        nights = [night(100 + index) for index in range(5)]
        nights[-1] = night(1, context=dict(CONTEXT, threads=32))
        with self.assertRaises(ValueError):
            freeze.freeze(nights)

    def test_blocking_gate_is_rejected(self):
        nights = [night(100 + index) for index in range(4)] + [night(1, gate="blocking")]
        with self.assertRaises(ValueError):
            freeze.freeze(nights)


if __name__ == "__main__":
    unittest.main()
