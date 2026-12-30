import unittest
from pathlib import Path

from lanes import nightly_plan
from orchestrator import modules as registry_mod

ROOT = Path(__file__).resolve().parent.parent
COMMIT = "b" * 40
IMAGE = "curvine/curvine-tests@sha256:" + "c" * 64

BASE = {
    "COMMIT": COMMIT,
    "IMAGE": IMAGE,
    "SUITES": "",
    "RUN_NEXTEST": "1",
    "RUN_PERF": "1",
    "RUN_CURVINE_CI": "1",
    "RUN_CSI": "1",
    "CONCURRENCY": "2",
}


def build(**overrides):
    env = dict(BASE)
    env.update(overrides)
    return nightly_plan.build(env, registry_mod.load_registry(ROOT))


def job_ids(data):
    return [job["id"] for job in data["jobs"]]


class DefaultTest(unittest.TestCase):
    def test_default_scope_matches_legacy_suites(self):
        data = build()
        ids = job_ids(data)
        self.assertIn("build", ids)
        self.assertIn("nextest", ids)
        self.assertIn("perf", ids)
        self.assertIn("curvine-ci", ids)
        self.assertIn("csi", ids)
        for suite in nightly_plan.DEFAULT_SUITES:
            self.assertIn(suite, ids)
        self.assertEqual(len(ids), len(nightly_plan.DEFAULT_SUITES) + 5)
        self.assertEqual(data["revision"], {"commit": COMMIT,
                                            "repo": "CurvineIO/curvine"})
        self.assertEqual(data["image"], IMAGE)
        self.assertEqual(data["concurrency"], 2)

    def test_build_depends_on_nothing_and_jobs_depend_on_build(self):
        data = build()
        for job in data["jobs"]:
            if job["id"] == "build":
                self.assertEqual(job["depends_on"], [])
            elif job["id"] == "csi":
                self.assertEqual(job["depends_on"], [])
            else:
                self.assertEqual(job["depends_on"], ["build"])

    def test_csi_runs_by_default_when_the_env_var_is_absent(self):
        env = dict(BASE)
        env.pop("RUN_CSI")
        data = nightly_plan.build(env, registry_mod.load_registry(ROOT))
        self.assertIn("csi", job_ids(data))


class ToggleTest(unittest.TestCase):
    def test_toggles_remove_modules(self):
        data = build(RUN_NEXTEST="0", RUN_PERF="false", RUN_CURVINE_CI="0",
                     RUN_CSI="0")
        ids = job_ids(data)
        self.assertNotIn("nextest", ids)
        self.assertNotIn("perf", ids)
        self.assertNotIn("curvine-ci", ids)
        self.assertNotIn("csi", ids)
        self.assertEqual(len(ids), len(nightly_plan.DEFAULT_SUITES) + 1)

    def test_suite_override_defines_modules(self):
        data = build(SUITES="xfstests:generic,ltp:fs_perms_simple",
                     RUN_NEXTEST="0", RUN_PERF="0", RUN_CURVINE_CI="0",
                     RUN_CSI="0")
        self.assertEqual(job_ids(data), [
            "build", "ltp:fs_perms_simple", "xfstests:generic"])
        self.assertEqual(data["modules"], ["ltp", "xfstests"])


class InputTest(unittest.TestCase):
    def test_commit_and_image_are_required(self):
        with self.assertRaises(nightly_plan.PlanError):
            build(COMMIT="")
        with self.assertRaises(nightly_plan.PlanError):
            build(IMAGE="")

    def test_tag_image_is_rejected(self):
        with self.assertRaises(nightly_plan.PlanError):
            build(IMAGE="curvine/curvine-tests:latest")

    def test_bad_commit_is_rejected(self):
        with self.assertRaises(nightly_plan.PlanError):
            build(COMMIT="deadbeef")

    def test_bad_concurrency_is_rejected(self):
        with self.assertRaises(nightly_plan.PlanError):
            build(CONCURRENCY="two")

    def test_empty_suite_list_is_rejected(self):
        with self.assertRaises(nightly_plan.PlanError):
            build(SUITES=" , ")

    def test_unknown_suite_is_rejected(self):
        with self.assertRaises(nightly_plan.PlanError):
            build(SUITES="ltp:does-not-exist")


if __name__ == "__main__":
    unittest.main()
