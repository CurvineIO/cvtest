"""Phase 2 M1 executor: build cache, artifact reuse and wave execution.

Every test drives a FakeBackend, so no docker daemon (or root/FUSE) is needed.
The fake writes the same run.json the container would and records the order and
overlap of the specs it was handed.
"""

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from orchestrator import artifact, executor, modules, plan, scheduler, split  # noqa: E402
from orchestrator.backends import docker  # noqa: E402
from orchestrator.backends.base import JobResult, JobSpec  # noqa: E402

COMMIT = "b" * 40
IMAGE = "sha256:" + "c" * 64
VERSION = "test-abcdef1"
TARGETS = ["core", "fuse"]
REGISTRY = modules.load_registry(ROOT)


def make_plan(suites, concurrency=2):
    return plan.build_plan(REGISTRY, ["ltp"], suites, COMMIT,
                           image=IMAGE, concurrency=concurrency)


def mount_host(spec, target):
    for source, dest, _readonly in spec.mounts:
        if dest == target:
            return Path(source)
    raise AssertionError("no mount for %s in %r" % (target, spec.mounts))


def write_run_json(spec, status, **fields):
    run_dir = mount_host(spec, "/runs") / spec.env["RUN_ID"]
    run_dir.mkdir(parents=True, exist_ok=True)
    payload = {"status": status, "tool": "ltp",
               "suite": spec.env.get("SUITE", "")}
    payload.update(fields)
    (run_dir / "run.json").write_text(json.dumps(payload), encoding="utf-8")


class FakeBackend:
    """In-process backend that records specs and fakes container side effects."""

    def __init__(self, hooks=None, delay=0.0):
        self.hooks = hooks or {}
        self.delay = delay
        self.started = []
        self.specs = []
        self.max_running = 0
        self._running = 0
        self._lock = threading.Lock()

    def run(self, spec, log_path=None):
        key = spec.env.get("SUITE") or spec.env.get("RUN_ID") or "build"
        with self._lock:
            self._running += 1
            self.max_running = max(self.max_running, self._running)
            self.started.append(key)
            self.specs.append(spec)
        try:
            if self.delay:
                time.sleep(self.delay)
            hook = self.hooks.get(key)
            if hook is not None:
                return hook(spec)
            if key != "build":
                write_run_json(spec, "passed")
            return JobResult(exit=0)
        finally:
            with self._lock:
                self._running -= 1


class FakeSplit:
    def __init__(self):
        self.config = split.SplitConfig(
            server_host="192.0.2.10", client_host="127.0.0.1",
            local_hosts=("127.0.0.1",))
        self.events = []
        self._lock = threading.Lock()
        self._next_base = 23000

    def allocate_ports(self):
        with self._lock:
            base = self._next_base
            self._next_base += 10
        ports = {"master_rpc": base, "worker_rpc": base + 4, "web": base + 2}
        self.events.append(("alloc", base))
        return ports, base

    def release_ports(self, base):
        self.events.append(("release", base))

    def server_up(self, name, job_dir, image, limits, manifest, topology,
                  timeout=600):
        self.events.append(("up", name))
        return object()

    def start_control(self, handle, port, token_path, timeout=120):
        self.events.append(("control", port, os.path.basename(token_path)))

    def server_down(self, handle, topology):
        self.events.append("down")


class ExecutorTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "runs"
        self.repo = Path(self._tmp.name) / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "-C", str(self.repo), "init", "-q"], check=True)
        subprocess.run(
            ["git", "-C", str(self.repo), "-c", "user.email=t@example.com",
             "-c", "user.name=t", "commit", "--allow-empty", "-qm", "seed"],
            check=True)
        self._env = mock.patch.dict(os.environ, {
            "CVTEST_SPLIT_SERVER_HOST": "127.0.0.1",
            "CVTEST_SPLIT_CLIENT_HOST": "127.0.0.1",
        }, clear=False)
        self._env.start()
        self.addCleanup(self._env.stop)

    def run_plan(self, plan_doc, backend, fake_split=None):
        runner = executor.Executor(
            plan_doc, self.root, backend, self.repo, ROOT, VERSION,
            lanes=ROOT / "lanes", log=lambda _message: None)
        runner.split = fake_split or FakeSplit()
        return runner.run()

    def seed_cache(self, marker="cache-marker", targets=None):
        targets = targets or TARGETS
        key = artifact.cache_key(COMMIT, IMAGE, targets)
        cache = artifact.cache_path(self.root, key)
        seed = Path(self._tmp.name) / "seed"
        (seed / "conf").mkdir(parents=True)
        (seed / "build-version").write_text(
            "version=%s\npackage_version=%s\ncommit=%s\n"
            % (VERSION, VERSION, COMMIT[:7]), encoding="utf-8")
        (seed / "marker.txt").write_text(marker, encoding="utf-8")
        (seed / "conf" / "curvine-cluster.toml").write_text("seed", encoding="utf-8")
        artifact.publish(seed, cache)
        artifact.write_meta(cache, {
            "schema_version": 1, "commit": COMMIT, "image": IMAGE,
            "targets": targets, "dirty": False})
        return cache

    def test_a_cache_hit_skips_the_build_container(self):
        self.seed_cache()
        backend = FakeBackend()
        lane = self.run_plan(make_plan(["ltp:fs_perms_simple"]), backend)
        self.assertEqual(backend.started, ["ltp:fs_perms_simple"])
        build = lane["jobs"][0]
        self.assertEqual(build, {"name": "build", "status": "completed", "cached": True})
        self.assertEqual(lane["status"], "completed")

    def test_plan_resources_reach_every_container(self):
        self.seed_cache()
        doc = plan.build_plan(
            REGISTRY, ["ltp"], ["ltp:fs_perms_simple"], COMMIT,
            image=IMAGE, resources={"memory": "8g", "cpus": "1.5"})
        backend = FakeBackend()
        self.run_plan(doc, backend)
        self.assertEqual([(spec.memory, spec.cpus) for spec in backend.specs],
                         [("8g", "1.5")])

    def test_a_plan_without_resources_leaves_the_runtime_defaults(self):
        self.seed_cache()
        backend = FakeBackend()
        self.run_plan(make_plan(["ltp:fs_perms_simple"]), backend)
        self.assertEqual([(spec.memory, spec.cpus) for spec in backend.specs],
                         [(None, None)])

    def test_cargo_and_rustup_caches_are_shared_volumes(self):
        self.seed_cache()
        backend = FakeBackend()
        self.run_plan(make_plan(["ltp:fs_perms_simple"]), backend)
        mounts = [(source, target) for source, target, _ in backend.specs[0].mounts]
        self.assertIn((executor.CARGO_CACHE_VOLUME, "/root/.cargo/registry"), mounts)
        self.assertIn((executor.RUSTUP_CACHE_VOLUME, "/root/.rustup"), mounts)

    def test_a_cache_with_unusable_provenance_is_rebuilt(self):
        cache = self.seed_cache()
        (Path(cache) / "dist" / "build-version").write_text(
            "commit=unknown\npackage_version=0.6.1-alpha\n", encoding="utf-8")

        def build_hook(spec):
            # The build runs as root on a user-owned checkout; without this
            # git refuses the tree and build-version records commit=unknown.
            self.assertIn("safe.directory", spec.command[-1])
            dist = mount_host(spec, "/workspace") / "build" / "dist"
            dist.mkdir(parents=True)
            (dist / "build-version").write_text(
                "commit=%s\npackage_version=%s\n" % (COMMIT[:7], VERSION),
                encoding="utf-8")
            return JobResult(exit=0)

        backend = FakeBackend({"build": build_hook})
        lane_doc = self.run_plan(make_plan(["ltp:fs_perms_simple"]), backend)
        self.assertEqual(backend.started[0], "build")
        self.assertEqual(lane_doc["status"], "completed")
        fields = dict(
            line.split("=", 1) for line in
            (Path(cache) / "dist" / "build-version").read_text(
                encoding="utf-8").splitlines() if "=" in line)
        self.assertEqual(fields["commit"], COMMIT[:7])

    def test_a_cache_miss_builds_once_and_publishes(self):
        def build_hook(spec):
            dist = mount_host(spec, "/workspace") / "build" / "dist"
            (dist / "lib").mkdir(parents=True)
            (dist / "build-version").write_text(
                "version=%s\npackage_version=%s\ncommit=%s\n"
                % (VERSION, VERSION, COMMIT[:7]), encoding="utf-8")
            (dist / "lib" / "curvine-server").write_text("server", encoding="utf-8")
            return JobResult(exit=0)

        backend = FakeBackend({"build": build_hook})
        lane = self.run_plan(make_plan(["ltp:fs_perms_simple"]), backend)
        self.assertEqual(backend.started[0], "build")
        cache = artifact.cache_path(
            self.root, artifact.cache_key(COMMIT, IMAGE, TARGETS))
        self.assertTrue(artifact.is_hit(cache))
        meta = json.loads((Path(cache) / "build.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["commit"], COMMIT)
        self.assertEqual(meta["image"], IMAGE)
        self.assertEqual(meta["targets"], TARGETS)
        self.assertFalse(meta["dirty"])
        self.assertTrue((Path(cache) / "dist" / "lib" / "curvine-server").is_file())
        self.assertEqual(lane["status"], "completed")
        self.assertFalse(lane["jobs"][0]["cached"])

        suite_spec = [spec for spec in backend.specs
                      if spec.env.get("SUITE") == "ltp:fs_perms_simple"][0]
        self.assertEqual(suite_spec.env["SKIP_BUILD"], "1")
        self.assertTrue(suite_spec.privileged)
        self.assertTrue(suite_spec.fuse)

    def test_each_job_gets_an_isolated_writable_dist(self):
        self.seed_cache()
        seen = {}

        def make_hook():
            def hook(spec):
                dist = mount_host(spec, "/workspace/build/dist")
                suite = spec.env["SUITE"]
                seen[suite] = {
                    "dist": dist,
                    "marker": (dist / "marker.txt").read_text(encoding="utf-8"),
                }
                (dist / "conf" / "curvine-cluster.toml").write_text(
                    "suite=" + suite, encoding="utf-8")
                (dist / ("written-by-" + suite.replace(":", "-") + ".txt")).write_text(
                    suite, encoding="utf-8")
                write_run_json(spec, "passed")
                return JobResult(exit=0)
            return hook

        suites = ["ltp:fs_perms_simple", "ltp:fsx"]
        backend = FakeBackend({name: make_hook() for name in suites})
        self.run_plan(make_plan(suites), backend)

        first, second = (seen[name] for name in suites)
        self.assertNotEqual(first["dist"], second["dist"])
        self.assertEqual(first["marker"], "cache-marker")
        self.assertEqual(second["marker"], "cache-marker")
        # A write from one job never shows up in the other's copy or the cache.
        self.assertFalse((second["dist"] / "written-by-ltp-fs_perms_simple.txt").exists())
        self.assertFalse((first["dist"] / "written-by-ltp-fsx.txt").exists())
        self.assertEqual(
            (first["dist"] / "conf" / "curvine-cluster.toml").read_text(encoding="utf-8"),
            "suite=ltp:fs_perms_simple")
        self.assertEqual(
            (second["dist"] / "conf" / "curvine-cluster.toml").read_text(encoding="utf-8"),
            "suite=ltp:fsx")
        cache = artifact.cache_path(
            self.root, artifact.cache_key(COMMIT, IMAGE, TARGETS))
        self.assertEqual(
            (Path(cache) / "dist" / "conf" / "curvine-cluster.toml").read_text(
                encoding="utf-8"),
            "seed")

    def test_waves_run_in_parallel_up_to_the_cap(self):
        self.seed_cache()
        suites = ["ltp:posix-cv-smoke", "ltp:fs_perms_simple", "ltp:fsx", "ltp:fs_bind"]
        backend = FakeBackend(delay=0.1)
        plan_doc = make_plan(suites, concurrency=2)
        lane = self.run_plan(plan_doc, backend)

        self.assertEqual(scheduler.waves(plan_doc), [
            ["build"], ["ltp:posix-cv-smoke", "ltp:fs_perms_simple"],
            ["ltp:fsx", "ltp:fs_bind"]])
        self.assertNotIn("build", backend.started)
        self.assertLessEqual(backend.max_running, 2)
        self.assertGreaterEqual(backend.max_running, 2)
        self.assertEqual(set(backend.started[0:2]), set(suites[:2]))
        self.assertEqual(set(backend.started[2:4]), set(suites[2:]))
        self.assertEqual(lane["status"], "completed")

    def test_one_failed_job_does_not_stop_the_others(self):
        self.seed_cache()
        suites = ["ltp:fs_perms_simple", "ltp:fsx"]
        backend = FakeBackend({
            "ltp:fs_perms_simple": lambda spec: JobResult(exit=1),
            "ltp:fsx": None,
        })
        lane = self.run_plan(make_plan(suites), backend)
        self.assertEqual(set(backend.started), set(suites))
        self.assertEqual(lane["status"], "failed")
        jobs = {job["name"]: job for job in lane["jobs"]}
        self.assertEqual(jobs["ltp:fs_perms_simple"]["status"], "failed")
        self.assertIn("without run.json", jobs["ltp:fs_perms_simple"]["reason"])
        self.assertEqual(jobs["ltp:fsx"]["status"], "completed")
        self.assertTrue((self.root / "lane.json").is_file())

    def test_a_failed_build_blocks_the_suite_jobs(self):
        backend = FakeBackend({"build": lambda spec: JobResult(exit=1)})
        lane = self.run_plan(make_plan(["ltp:fs_perms_simple"]), backend)
        self.assertEqual(backend.started, ["build"])
        self.assertEqual(lane["status"], "failed")
        jobs = {job["name"]: job for job in lane["jobs"]}
        self.assertEqual(jobs["build"]["status"], "failed")
        self.assertIn("no cached build artifact", jobs["ltp:fs_perms_simple"]["reason"])

    def test_a_build_that_dirts_the_checkout_is_not_published(self):
        def git(*args):
            subprocess.run(["git", "-C", str(self.repo)] + list(args),
                           check=True, capture_output=True)

        git("init", "-q")
        (self.repo / "tracked.txt").write_text("clean\n", encoding="utf-8")
        git("add", "tracked.txt")
        git("-c", "user.email=t@example.com", "-c", "user.name=t",
            "commit", "-qm", "seed")

        def build_hook(spec):
            dist = mount_host(spec, "/workspace") / "build" / "dist"
            dist.mkdir(parents=True)
            (dist / "build-version").write_text(
                "commit=%s\n" % COMMIT[:7], encoding="utf-8")
            (self.repo / "tracked.txt").write_text("dirty\n", encoding="utf-8")
            return JobResult(exit=0)

        backend = FakeBackend({"build": build_hook})
        lane_doc = self.run_plan(make_plan(["ltp:fs_perms_simple"]), backend)
        self.assertEqual(lane_doc["status"], "failed")
        jobs = {job["name"]: job for job in lane_doc["jobs"]}
        self.assertIn("modified tracked files", jobs["build"]["reason"])
        cache = artifact.cache_path(
            self.root, artifact.cache_key(COMMIT, IMAGE, TARGETS))
        self.assertFalse(artifact.is_hit(cache))

    def test_perf_deploys_its_own_cluster_from_the_shared_artifact(self):
        # perf cannot reuse the phase 1 RUN_PERF branch: it would rebuild the
        # tree. The module owns a container that deploys the cached artifact.
        self.seed_cache()
        plan_doc = plan.build_plan(
            REGISTRY, ["perf"], [], COMMIT, image=IMAGE, concurrency=2)
        backend = FakeBackend()
        lane_doc = self.run_plan(plan_doc, backend)

        self.assertEqual(backend.started, ["perf"])
        spec = backend.specs[0]
        self.assertEqual(spec.command, ["bash", "/lane/perf_container.sh"])
        self.assertTrue(spec.privileged)
        self.assertTrue(spec.fuse)
        self.assertEqual(spec.env["RUN_ID"], "perf")
        self.assertEqual(spec.env["PERF_TIMEOUT"], "8700")
        self.assertTrue(mount_host(spec, "/workspace/build/dist").is_dir())
        jobs = {job["name"]: job for job in lane_doc["jobs"]}
        self.assertEqual(jobs["perf"]["status"], "completed")

    def test_a_perf_deploy_failure_is_not_green(self):
        self.seed_cache()

        def failed_deploy(spec):
            write_run_json(spec, "deploy_failed")
            return JobResult(exit=1)

        plan_doc = plan.build_plan(
            REGISTRY, ["perf"], [], COMMIT, image=IMAGE, concurrency=2)
        lane_doc = self.run_plan(plan_doc, FakeBackend({"perf": failed_deploy}))
        jobs = {job["name"]: job for job in lane_doc["jobs"]}
        self.assertEqual(jobs["perf"]["status"], "deploy_failed")
        self.assertEqual(lane_doc["status"], "failed")

    def test_nextest_runs_in_its_own_container_without_a_cluster(self):
        # nextest compiles from the checkout; deploying a cluster would waste
        # the budget and couple it to the FUSE path it does not need.
        self.seed_cache(targets=["core"])
        plan_doc = plan.build_plan(
            REGISTRY, ["nextest"], [], COMMIT, image=IMAGE, concurrency=2)
        backend = FakeBackend()
        lane_doc = self.run_plan(plan_doc, backend)

        self.assertEqual(backend.started, ["nextest"])
        spec = backend.specs[0]
        self.assertEqual(spec.command, ["bash", "/lane/nextest_container.sh"])
        self.assertFalse(spec.privileged)
        self.assertFalse(spec.fuse)
        self.assertEqual(spec.env["RUN_ID"], "nextest")
        self.assertEqual(spec.env["NEXTEST_PROFILE"], "ci-no-ufs")
        self.assertEqual(spec.env["NEXTEST_FEATURES"],
                         "curvine-server/fault-injection")
        self.assertEqual(spec.env["NEXTEST_RETRIES"], "0")
        self.assertEqual(spec.env["KNOWN_FAILURES"],
                         "/cvtest/config/known-failures.txt")
        self.assertEqual(spec.env["NEXTEST_SKIPS"],
                         "/cvtest/config/nextest-skips.txt")
        jobs = {job["name"]: job for job in lane_doc["jobs"]}
        self.assertEqual(jobs["nextest"]["status"], "completed")

    def test_plan_params_reach_the_container_environment(self):
        # A plan can pin a different nextest profile without touching the
        # executor, which is what moving params into the plan contract buys.
        self.seed_cache(targets=["core"])
        plan_doc = plan.build_plan(
            REGISTRY, ["nextest"], [], COMMIT, image=IMAGE, concurrency=2)
        plan_doc["jobs"][1]["params"] = {
            "profile": "ci-custom", "features": "curvine-server/etcd",
            "retries": "1"}
        backend = FakeBackend()
        self.run_plan(plan_doc, backend)
        spec = backend.specs[0]
        self.assertEqual(spec.env["NEXTEST_PROFILE"], "ci-custom")
        self.assertEqual(spec.env["NEXTEST_FEATURES"], "curvine-server/etcd")
        self.assertEqual(spec.env["NEXTEST_RETRIES"], "1")

    def test_perf_scenario_params_reach_the_container_environment(self):
        self.seed_cache()
        plan_doc = plan.build_plan(
            REGISTRY, ["perf"], [], COMMIT, image=IMAGE, concurrency=2)
        plan_doc["jobs"][1]["params"] = {
            "small_file_count": "5000", "threads": "4", "fio_threads": "16",
            "fio_file_size": "128M", "fio_timeout": "600"}
        backend = FakeBackend()
        self.run_plan(plan_doc, backend)
        spec = backend.specs[0]
        self.assertEqual(spec.env["PERF_SMALL_FILE_COUNT"], "5000")
        self.assertEqual(spec.env["PERF_THREADS"], "4")
        self.assertEqual(spec.env["PERF_FIO_THREADS"], "16")
        self.assertEqual(spec.env["PERF_FIO_FILE_SIZE"], "128M")
        self.assertEqual(spec.env["PERF_FIO_TIMEOUT"], "600")

    def test_curvine_ci_runs_the_gates_in_its_own_container(self):
        # fmt/clippy gate the checkout; they need neither a cluster nor the
        # build artifact, so the job runs non-privileged without FUSE.
        self.seed_cache(targets=["core"])
        plan_doc = plan.build_plan(
            REGISTRY, ["curvine-ci"], [], COMMIT, image=IMAGE, concurrency=2)
        backend = FakeBackend()
        lane_doc = self.run_plan(plan_doc, backend)

        self.assertEqual(backend.started, ["curvine-ci"])
        spec = backend.specs[0]
        self.assertEqual(spec.command, ["bash", "/lane/curvine_ci_container.sh"])
        self.assertFalse(spec.privileged)
        self.assertFalse(spec.fuse)
        self.assertEqual(spec.env["RUN_ID"], "curvine-ci")
        self.assertEqual(spec.env["CI_GATE_TIMEOUT"], "3300")
        self.assertEqual(spec.env["CI_JOBS"], "4")
        jobs = {job["name"]: job for job in lane_doc["jobs"]}
        self.assertEqual(jobs["curvine-ci"]["status"], "completed")

    def test_csi_runs_go_gates_without_a_build_artifact(self):
        plan_doc = plan.build_plan(
            REGISTRY, ["csi"], [], COMMIT, image=IMAGE, concurrency=2)
        self.assertEqual([job["id"] for job in plan_doc["jobs"]], ["csi"])
        backend = FakeBackend()
        runner = executor.Executor(
            plan_doc, self.root, backend, self.repo, ROOT, VERSION,
            lanes=ROOT / "lanes", log=lambda _message: None)
        runner.split = FakeSplit()
        lane_doc = runner.run()

        self.assertIsNone(runner.cache_dir)
        self.assertFalse(runner.cache_hit)
        self.assertEqual(backend.started, ["csi"])
        spec = backend.specs[0]
        self.assertEqual(spec.command, ["bash", "/lane/csi_container.sh"])
        self.assertFalse(spec.privileged)
        self.assertFalse(spec.fuse)
        self.assertEqual(spec.env["RUN_ID"], "csi")
        self.assertEqual(spec.env["CSI_RACE"], "0")
        self.assertEqual(spec.env["CSI_GATE_TIMEOUT"], "480")
        mounts = [(source, target) for source, target, _ in spec.mounts]
        self.assertIn((executor.GO_MOD_CACHE_VOLUME, "/go/pkg/mod"), mounts)
        self.assertIn((executor.GO_BUILD_CACHE_VOLUME,
                       "/root/.cache/go-build"), mounts)
        jobs = {job["name"]: job for job in lane_doc["jobs"]}
        self.assertEqual(jobs["csi"]["status"], "completed")

    def test_csi_race_param_reaches_the_container_environment(self):
        plan_doc = plan.build_plan(
            REGISTRY, ["csi"], [], COMMIT, image=IMAGE, concurrency=2)
        plan_doc["jobs"][0]["params"] = {"race": "1"}
        backend = FakeBackend()
        self.run_plan(plan_doc, backend)
        self.assertEqual(backend.specs[0].env["CSI_RACE"], "1")

    def test_xfstests_jobs_route_through_the_suite_container(self):
        # M2: the xfstests runner lives behind `cvtest run`, so the executor
        # hands its suite id to the same container entry point as LTP.
        self.seed_cache()
        plan_doc = plan.build_plan(
            REGISTRY, ["xfstests"], ["xfstests:generic"],
            COMMIT, image=IMAGE, concurrency=2)
        backend = FakeBackend()
        lane_doc = self.run_plan(plan_doc, backend)

        self.assertEqual(backend.started, ["xfstests:generic"])
        spec = backend.specs[0]
        self.assertEqual(spec.env["SUITE"], "xfstests:generic")
        self.assertTrue(spec.fuse)
        jobs = {job["name"]: job for job in lane_doc["jobs"]}
        self.assertEqual(jobs["xfstests:generic"]["status"], "completed")

    def test_fuse_reload_routes_through_the_suite_container(self):
        self.seed_cache()
        plan_doc = plan.build_plan(
            REGISTRY, ["fuse"], ["fuse:reload"],
            COMMIT, image=IMAGE, concurrency=2)
        backend = FakeBackend()
        lane_doc = self.run_plan(plan_doc, backend)

        self.assertEqual(backend.started, ["fuse:reload"])
        spec = backend.specs[0]
        self.assertEqual(spec.env["SUITE"], "fuse:reload")
        self.assertTrue(spec.privileged)
        self.assertTrue(spec.fuse)
        jobs = {job["name"]: job for job in lane_doc["jobs"]}
        self.assertEqual(jobs["fuse:reload"]["status"], "completed")

    def test_targeted_case_env_is_forwarded_to_deploy_containers(self):
        self.seed_cache()
        with mock.patch.dict(os.environ, {
            "CVTEST_XFSTESTS_CONFIG": "/runs/work/xfstests-cases.txt",
            "CVTEST_LTP_CASES": "fs_bind01_sh,fs_bind02_sh",
        }, clear=False):
            backend = FakeBackend()
            self.run_plan(make_plan(["ltp:fs_perms_simple"]), backend)
            ltp_spec = backend.specs[0]
            self.assertEqual(ltp_spec.env["CVTEST_LTP_CASES"],
                             "fs_bind01_sh,fs_bind02_sh")
            self.assertNotIn("XFSTESTS_CONFIG", ltp_spec.env)
            self.assertNotIn("CVTEST_XFSTESTS_CONFIG", ltp_spec.env)

            backend = FakeBackend()
            plan_doc = plan.build_plan(
                REGISTRY, ["xfstests"], ["xfstests:generic"],
                COMMIT, image=IMAGE, concurrency=2)
            self.run_plan(plan_doc, backend)
            xfs_spec = backend.specs[0]
            self.assertEqual(xfs_spec.env["XFSTESTS_CONFIG"],
                             "/runs/work/xfstests-cases.txt")
            self.assertNotIn("CVTEST_XFSTESTS_CONFIG", xfs_spec.env)
            self.assertNotIn("CVTEST_LTP_CASES", xfs_spec.env)

    def test_stale_evidence_is_not_reused_for_a_new_run(self):
        self.seed_cache()
        stale = (self.root / "jobs" / "ltp-fs_perms_simple"
                 / "ltp-fs_perms_simple")
        stale.mkdir(parents=True)
        (stale / "run.json").write_text(
            json.dumps({"status": "passed"}), encoding="utf-8")

        # The container crashes without writing evidence; the old run.json
        # must not be mistaken for this run's result.
        backend = FakeBackend({
            "ltp:fs_perms_simple": lambda spec: JobResult(exit=1)})
        lane_doc = self.run_plan(make_plan(["ltp:fs_perms_simple"]), backend)
        self.assertEqual(lane_doc["status"], "failed")
        jobs = {job["name"]: job for job in lane_doc["jobs"]}
        self.assertEqual(jobs["ltp:fs_perms_simple"]["status"], "failed")
        self.assertFalse((stale / "run.json").exists())

    def test_job_paths_are_safe_docker_mount_sources(self):
        # docker -v splits on ':', so an s3-style job id must not leak into a
        # host path; a real run died with "invalid mode" when it did.
        self.seed_cache()
        backend = FakeBackend()
        lane_doc = self.run_plan(make_plan(["ltp:fs_perms_simple"]), backend)
        suite_spec = [spec for spec in backend.specs
                      if spec.env.get("SUITE") == "ltp:fs_perms_simple"][0]
        for source, _target, _readonly in suite_spec.mounts:
            self.assertNotIn(":", str(source))
        self.assertEqual(lane_doc["status"], "completed")

    def test_lane_json_aggregates_run_json_statuses(self):
        self.seed_cache()
        suites = ["ltp:fs_perms_simple", "ltp:fsx"]
        backend = FakeBackend({
            "ltp:fs_perms_simple": lambda spec: (
                write_run_json(spec, "passed", passed_count=5),
                JobResult(exit=0))[1],
            "ltp:fsx": lambda spec: (
                write_run_json(spec, "known_failures"), JobResult(exit=0))[1],
        })
        lane = self.run_plan(make_plan(suites), backend)
        self.assertEqual(lane["status"], "known_failures")
        self.assertEqual([job["name"] for job in lane["jobs"]],
                         ["build"] + suites)
        by_name = {job["name"]: job for job in lane["jobs"]}
        self.assertEqual(by_name["ltp:fs_perms_simple"]["status"], "completed")
        self.assertEqual(by_name["ltp:fs_perms_simple"]["passed_count"], 5)
        self.assertEqual(by_name["ltp:fsx"]["status"], "known_failures")
        written = json.loads((self.root / "lane.json").read_text(encoding="utf-8"))
        self.assertEqual(written["status"], "known_failures")
        self.assertEqual(len(written["jobs"]), 3)
        self.assertEqual(executor.exit_code(lane), 0)
        self.assertEqual(executor.exit_code({"status": "failed"}), 1)
        self.assertEqual(executor.exit_code({"status": "completed"}), 0)


class CacheKeyTest(unittest.TestCase):
    def test_the_key_is_stable_and_ignores_target_order(self):
        first = artifact.cache_key(COMMIT, IMAGE, ["fuse", "core"])
        second = artifact.cache_key(COMMIT, IMAGE, ["core", "fuse"])
        self.assertEqual(first, second)
        self.assertEqual(first, artifact.cache_key(COMMIT, IMAGE, TARGETS))

    def test_the_key_changes_with_any_input(self):
        base = artifact.cache_key(COMMIT, IMAGE, TARGETS)
        self.assertNotEqual(base, artifact.cache_key("d" * 40, IMAGE, TARGETS))
        self.assertNotEqual(base, artifact.cache_key(COMMIT, IMAGE + "x", TARGETS))
        self.assertNotEqual(base, artifact.cache_key(COMMIT, IMAGE, ["core"]))

    def test_the_cache_layout_is_content_addressed(self):
        key = artifact.cache_key(COMMIT, IMAGE, TARGETS)
        self.assertEqual(artifact.cache_path("runs", key),
                         os.path.join("runs", "build-cache", key))


class DockerArgvTest(unittest.TestCase):
    def spec(self, **overrides):
        values = dict(
            image=IMAGE,
            command=["bash", "/lane/main_lane_container.sh"],
            mounts=[("/host/repo", "/workspace", False),
                    ("/host/cvtest", "/cvtest", True)],
            env={"SUITE": "ltp:fsx", "SKIP_BUILD": "1"},
            privileged=True,
            fuse=True,
            timeout=600,
            name="cvtest-abcd-ltp-fsx",
        )
        values.update(overrides)
        return JobSpec(**values)

    def test_argv_mirrors_the_phase_one_container_flags(self):
        argv = docker.argv(self.spec())
        self.assertEqual(argv[:5], ["timeout", "--signal=TERM", "--kill-after=30s",
                                    "600", "docker"])
        self.assertEqual(argv[argv.index("--name") + 1], "cvtest-abcd-ltp-fsx")
        self.assertIn("--privileged", argv)
        self.assertEqual(argv[argv.index("--device") + 1], "/dev/fuse")
        sysctls = [argv[index + 1] for index, item in enumerate(argv)
                   if item == "--sysctl"]
        self.assertEqual(sysctls, [
            "net.ipv6.conf.all.disable_ipv6=1",
            "net.ipv6.conf.default.disable_ipv6=1",
            "net.ipv6.conf.lo.disable_ipv6=1",
            "net.ipv4.ip_local_port_range=10000 65535",
            "net.ipv4.tcp_tw_reuse=1"])
        mounts = [argv[index + 1] for index, item in enumerate(argv) if item == "-v"]
        self.assertEqual(mounts, ["/host/repo:/workspace", "/host/cvtest:/cvtest:ro"])
        envs = [argv[index + 1] for index, item in enumerate(argv) if item == "-e"]
        self.assertEqual(envs, ["SKIP_BUILD=1", "SUITE=ltp:fsx"])
        workdir = argv.index("-w")
        self.assertEqual(argv[workdir + 1], "/workspace")
        self.assertEqual(argv[workdir + 2], IMAGE)
        self.assertEqual(argv[workdir + 3:], ["bash", "/lane/main_lane_container.sh"])

    def test_optional_flags_are_only_added_when_asked(self):
        argv = docker.argv(self.spec(privileged=False, fuse=False, timeout=None))
        self.assertNotIn("--privileged", argv)
        self.assertNotIn("--device", argv)
        self.assertNotIn("--memory", argv)
        self.assertNotIn("--cpus", argv)
        self.assertNotEqual(argv[0], "timeout")
        self.assertEqual(argv[0], "docker")

    def test_resource_limits_become_docker_flags(self):
        argv = docker.argv(self.spec(memory="8g", cpus="1.5"))
        self.assertEqual(argv[argv.index("--memory") + 1], "8g")
        self.assertEqual(argv[argv.index("--cpus") + 1], "1.5")

    def test_client_port_sysctls_are_only_added_for_fuse_containers(self):
        argv = docker.argv(self.spec(fuse=False))
        sysctls = [argv[index + 1] for index, item in enumerate(argv)
                   if item == "--sysctl"]
        self.assertEqual(sysctls, [
            "net.ipv6.conf.all.disable_ipv6=1",
            "net.ipv6.conf.default.disable_ipv6=1",
            "net.ipv6.conf.lo.disable_ipv6=1"])


class CliTest(unittest.TestCase):
    def run_cli(self, *args, env=None):
        return subprocess.run(
            [sys.executable, str(ROOT / "cvtest")] + list(args),
            cwd=str(ROOT), capture_output=True, text=True, env=env)

    def test_dry_run_accepts_a_runs_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            plan_path = os.path.join(tmp, "plan.json")
            Path(plan_path).write_text(
                plan.dumps(make_plan(["ltp:fs_perms_simple"])), encoding="utf-8")
            proc = self.run_cli("lane", "run", "--plan", plan_path,
                                "--runs", os.path.join(tmp, "runs"), "--dry-run")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("wave 1: build", proc.stdout)
        self.assertIn("wave 2: ltp:fs_perms_simple", proc.stdout)

    def test_a_real_run_needs_a_repo_checkout(self):
        env = dict(os.environ)
        env.pop("REPO_DIR", None)
        with tempfile.TemporaryDirectory() as tmp:
            plan_path = os.path.join(tmp, "plan.json")
            Path(plan_path).write_text(
                plan.dumps(make_plan(["ltp:fs_perms_simple"])), encoding="utf-8")
            proc = self.run_cli("lane", "run", "--plan", plan_path,
                                "--runs", os.path.join(tmp, "runs"), env=env)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("REPO_DIR", proc.stderr)


if __name__ == "__main__":
    unittest.main()
