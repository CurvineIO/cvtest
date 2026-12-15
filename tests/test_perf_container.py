import os
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "lanes", "perf_container.sh")


class PerfContainerTest(unittest.TestCase):
    def setUp(self):
        with open(SCRIPT, encoding="utf-8") as handle:
            self.text = handle.read()

    def test_the_script_is_executable(self):
        self.assertTrue(os.access(SCRIPT, os.X_OK))

    def test_it_requires_the_lane_identity_and_image(self):
        for name in ("RUNS_DIR", "RUN_ID", "EXPECTED_COMMIT",
                     "EXPECTED_VERSION", "IMAGE"):
            self.assertIn('"${%s:?}"' % name, self.text)

    def test_it_does_not_rebuild_the_shared_artifact(self):
        self.assertNotIn("build_core_fuse", self.text)
        self.assertNotIn("profiles/perf.sh", self.text)
        self.assertNotIn("make build", self.text)

    def test_it_deploys_from_a_manifest_and_measures(self):
        self.assertIn("/cvtest/lanes/run_json_seed.py", self.text)
        self.assertIn("/cvtest/lanes/profile_manifest.py", self.text)
        self.assertIn("cvdeploy up", self.text)
        self.assertIn("cvdeploy down", self.text)
        self.assertIn("/cvtest/lanes/profiles/perf_runner.py", self.text)
        self.assertIn("/cvtest/lanes/perf_merge.py", self.text)
        self.assertIn("/curvine-fuse", self.text)
        self.assertIn("PERF_TIMEOUT", self.text)

    def test_metadata_gets_the_patched_cluster_config(self):
        self.assertIn(
            "--conf /workspace/build/dist/conf/curvine-cluster.toml", self.text)
        self.assertNotIn("file://", self.text)

    def test_a_deploy_failure_is_recorded_before_exiting(self):
        self.assertIn("--status deploy_failed", self.text)
        self.assertIn("--status failed", self.text)

    def test_a_rerun_starts_from_an_empty_run_directory(self):
        # Root-owned files from a previous run survive the executor's cleanup,
        # so the container must clear its own run directory first.
        self.assertIn('rm -rf "$run_dir"', self.text)

    def test_a_killed_container_does_not_look_green(self):
        # The initial seed must be aborted; perf_merge writes the verdict once
        # the measurement is in, so a kill mid-measurement stays red.
        self.assertIn("--status aborted", self.text)

    def test_an_empty_fragment_is_not_a_measurement(self):
        self.assertIn("perf runner produced no measurements", self.text)


if __name__ == "__main__":
    unittest.main()
