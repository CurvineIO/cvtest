import contextlib
import hashlib
import importlib.util
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from cvdeploy import config_patch, lifecycle, manifest as manifest_mod  # noqa: E402
from lanes import nightly_plan  # noqa: E402
from orchestrator import artifact, executor, modules as registry_mod, plan, scheduler, split  # noqa: E402
from orchestrator.backends.base import JobResult  # noqa: E402


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


agg = load("chaos_agg", ROOT / "tools" / "aggregate_runs.py")
rpr = load("chaos_rpr", ROOT / "tools" / "render_public_report.py")
merge_mod = load("chaos_merge", ROOT / "lanes" / "chaos_merge.py")

COMMIT = "b" * 40
IMAGE = "curvine/curvine-tests@sha256:" + "c" * 64
TOKEN = "S" * 64
CONF_FIXTURE = ROOT / "tests" / "fixtures" / "curvine-cluster.toml"
REGISTRY = registry_mod.load_registry(ROOT)
SCENARIO_NAMES = [
    "master-rpc-error",
    "master-rpc-delay",
    "master-journal-crash",
    "master-journal-after-flush-crash",
    "master-kill-restart",
    "master-pause-resume",
    "worker-kill-restart",
    "worker-fill-cleanup",
    "fuse-kill-restart",
]


def json_write(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def base_manifest(work, fault=None):
    work = str(work)
    data = {
        "schema_version": 1,
        "instance": {
            "id": "p1-chaos",
            "work_dir": work,
            "mount_path": os.path.join(work, "mnt"),
            "worker_count": 1,
            "reset_policy": "clean",
        },
        "artifact": {
            "source": "release_url",
            "version": "0.6.1-alpha",
            "url": "https://example.invalid/curvine.tar.gz",
            "sha256": "a" * 64,
            "arch": "x86_64",
        },
        "ports": {"master_rpc": 18995, "worker_rpc": 18997, "web": 19001},
        "dirs": {
            "meta": os.path.join(work, "meta"),
            "journal": os.path.join(work, "journal"),
            "worker_data": [os.path.join(work, "data")],
            "logs": os.path.join(work, "logs"),
        },
        "fuse": {"enabled": True, "mount_options": []},
        "timeouts": {"startup": 180, "readiness": 120, "teardown": 60},
    }
    if fault is not None:
        data["fault_injection"] = fault
    return data


def fault_manifest(work, **overrides):
    fault = {
        "enabled": True,
        "auth_token_env": "CURVINE_FAULT_TOKEN",
        "token_file": "/runs/work/chaos-token",
        "control_port": 19010,
    }
    fault.update(overrides)
    return base_manifest(work, fault=fault)


def fragment(**overrides):
    data = {
        "schema_version": 1,
        "id": "master-rpc-error",
        "job_id": "chaos:master-rpc-error",
        "title": "Master synchronous RPC error",
        "category": "metadata",
        "fault_class": "code_failpoint",
        "status": "passed",
        "reason": None,
        "seed": 20261221,
        "started_at": "2026-12-21T01:00:00Z",
        "finished_at": "2026-12-21T01:00:10Z",
        "duration_ms": 10000,
        "checks": [
            {"name": "fault_hit", "ok": True, "phase": "evidence"},
            {"name": "rule_removed", "ok": True, "phase": "recover"},
        ],
        "cleanup": {"ok": True, "failures": [], "steps": []},
        "evidence": {"rule": {"evaluations": 1, "matches": 1, "executions": 1}},
        "environment": {"interference_count": 0},
        "interference": [],
        "timeline": [],
    }
    data.update(overrides)
    return data


def write_chaos_tree(run_dir, include_files=True, include_symlink=False):
    run_dir = Path(run_dir)
    chaos = run_dir / "chaos"
    chaos.mkdir(parents=True, exist_ok=True)
    if include_files:
        for name in merge_mod.CHAOS_FILES:
            (chaos / name).write_text("{}\n" if name.endswith(".json") else "log\n",
                                      encoding="utf-8")
        (chaos / "chaos-token").write_text("secret\n", encoding="utf-8")
    if include_symlink:
        os.symlink("/etc/hostname", chaos / "scenario.json")
    return chaos


class ModuleRegistryTest(unittest.TestCase):
    def test_chaos_module_is_registered_with_expected_contract(self):
        module = REGISTRY["chaos"]
        self.assertEqual(module["kind"], "chaos")
        self.assertEqual(module["runner"], "chaos")
        self.assertTrue(module["deploy"])
        self.assertEqual(module["build"], ["core", "fuse"])
        self.assertEqual(module["build_features"], ["curvine-server/fault-injection"])
        self.assertEqual(module["scenarios"], SCENARIO_NAMES)
        self.assertEqual(module["max_parallel"], 1)
        self.assertEqual(module["scenario_budgets"]["fuse-kill-restart"], 300)

    def write_module(self, data):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        directory = Path(tmp) / "modules" / "chaos"
        directory.mkdir(parents=True)
        path = directory / "module.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def test_module_validation_rejects_bad_chaos_shapes(self):
        base = json.loads((ROOT / "modules" / "chaos" / "module.json").read_text())
        cases = [
            dict(base, scenarios=[]),
            dict(base, scenarios=["Bad_Name"]),
            dict(base, scenarios=["dup", "dup"]),
            dict(base, scenario_budgets={"unknown": 10}),
            dict(base, scenario_budgets={"master-rpc-error": 0}),
            dict(base, scenario_budgets={"master-rpc-error": True}),
            dict(base, build_features=[]),
            dict(base, build_features=["x", "x"]),
            dict(base, build_features=["bad feature"]),
            dict(base, kind="bogus"),
        ]
        for data in cases:
            with self.assertRaises(registry_mod.ContractError):
                registry_mod.load_module(self.write_module(data))

    def test_scenario_selection_accepts_bare_qualified_and_dedupes(self):
        chosen = registry_mod.select_scenarios(
            REGISTRY, ["chaos"],
            ["worker-fill-cleanup", "chaos:master-rpc-error",
             "master-rpc-error", "fuse-kill-restart"])
        self.assertEqual(chosen["chaos"],
                         ["master-rpc-error", "worker-fill-cleanup", "fuse-kill-restart"])
        self.assertEqual(registry_mod.select_scenarios(REGISTRY, ["chaos"], None),
                         {"chaos": SCENARIO_NAMES})

    def test_scenario_selection_rejects_unknown_or_malformed(self):
        with self.assertRaises(registry_mod.ContractError):
            registry_mod.select_scenarios(REGISTRY, ["chaos"], ["does-not-exist"])
        for bad in ("../escape", "Bad", "", "a/b"):
            with self.assertRaises(registry_mod.ContractError):
                registry_mod.select_scenarios(REGISTRY, ["chaos"], [bad])

    def test_scenario_files_match_module_declaration(self):
        files = sorted(path.stem for path in
                       (ROOT / "modules" / "chaos" / "scenarios").glob("*.json"))
        self.assertEqual(files, sorted(SCENARIO_NAMES))
        for name in SCENARIO_NAMES:
            data = json.loads((ROOT / "modules" / "chaos" / "scenarios" /
                               (name + ".json")).read_text())
            self.assertEqual(data["id"], name)
            self.assertEqual(data["schema_version"], 1)
            self.assertTrue(data["title"])
            self.assertTrue(data["description"])
            self.assertRegex(data["category"], r"^[a-z][a-z0-9_-]*$")
            self.assertRegex(data["fault_class"], r"^[a-z][a-z0-9_-]*$")
            self.assertIn(data["fault"]["kind"], ("failpoint", "process", "fill", "fuse"))

    def test_failpoint_scenarios_use_mkdir_matcher_and_expected_actions(self):
        for name in ("master-rpc-error", "master-rpc-delay"):
            data = json.loads((ROOT / "modules" / "chaos" / "scenarios" /
                               (name + ".json")).read_text())
            self.assertEqual(data["fault"]["point"], "master.rpc.before_sync_dispatch")
            self.assertEqual(data["fault"]["matcher"], {"rpc_code": 2})
            self.assertEqual(data["fault"]["endpoint"], "master_web")
        error = json.loads((ROOT / "modules" / "chaos" / "scenarios" /
                            "master-rpc-error.json").read_text())
        self.assertEqual(error["fault"]["action"]["type"], "return_error")
        self.assertEqual(error["expect"], {"trigger": "failure", "target_state": "absent"})
        delay = json.loads((ROOT / "modules" / "chaos" / "scenarios" /
                            "master-rpc-delay.json").read_text())
        self.assertEqual(delay["fault"]["action"],
                         {"type": "delay", "duration_ms": 800})
        self.assertEqual(delay["expect"]["trigger"], "success")
        self.assertGreater(delay["expect"]["min_latency_ms"], 0)

    def test_crash_scenarios_declare_target_state_and_restart(self):
        expected = {
            "master-journal-crash": ("master.journal.before_enqueue", "absent"),
            "master-journal-after-flush-crash": ("master.journal.after_flush", "present"),
        }
        for name, (point, target_state) in expected.items():
            data = json.loads((ROOT / "modules" / "chaos" / "scenarios" /
                               (name + ".json")).read_text())
            self.assertEqual(data["fault"]["action"]["type"], "crash")
            self.assertEqual(data["fault"]["point"], point)
            self.assertEqual(data["expect"]["trigger"], "crash")
            self.assertEqual(data["expect"]["target_state"], target_state)
            self.assertEqual(data["expect"]["restart"], "master")

    def test_process_fill_and_fuse_scenarios(self):
        master_kill = json.loads((ROOT / "modules" / "chaos" / "scenarios" /
                                  "master-kill-restart.json").read_text())
        self.assertEqual(master_kill["fault"]["operation"], "kill")
        self.assertEqual(master_kill["expect"]["operation_observed"], "process_dead")
        master_pause = json.loads((ROOT / "modules" / "chaos" / "scenarios" /
                                   "master-pause-resume.json").read_text())
        self.assertEqual(master_pause["fault"]["operation"], "pause")
        self.assertEqual(master_pause["expect"]["operation_observed"], "process_stopped")
        fill = json.loads((ROOT / "modules" / "chaos" / "scenarios" /
                           "worker-fill-cleanup.json").read_text())
        self.assertEqual(fill["fault"]["target"], "worker_data")
        self.assertEqual(fill["fault"]["size_mb"], 64)
        self.assertEqual(fill["expect"]["operation_observed"], "fill_present")
        fuse = json.loads((ROOT / "modules" / "chaos" / "scenarios" /
                           "fuse-kill-restart.json").read_text())
        self.assertEqual(fuse["fault"]["component"], "fuse")
        self.assertEqual(fuse["fault"]["operation"], "kill")
        self.assertEqual(fuse["expect"]["operation_observed"], "process_dead")


class PlanAndSchedulerTest(unittest.TestCase):
    def test_chaos_plan_builds_declared_scenarios_with_features(self):
        data = plan.build_plan(REGISTRY, ["chaos"], None, COMMIT,
                               image=IMAGE, concurrency=2)
        self.assertEqual(plan.validate(data, REGISTRY), [])
        build = data["jobs"][0]
        self.assertEqual(build["targets"], ["core", "fuse"])
        self.assertEqual(build["features"], ["curvine-server/fault-injection"])
        chaos_jobs = [job for job in data["jobs"] if job["kind"] == "chaos"]
        self.assertEqual([job["id"] for job in chaos_jobs],
                         ["chaos:" + name for name in SCENARIO_NAMES])
        for job in chaos_jobs:
            self.assertEqual(job["module"], "chaos")
            self.assertEqual(job["depends_on"], ["build"])
            self.assertTrue(job["deploy"])
            self.assertEqual(job["max_parallel"], 1)
            scenario = job["id"].split(":", 1)[1]
            self.assertEqual(job["params"], {"scenario": scenario})
            self.assertEqual(job["budget"],
                             REGISTRY["chaos"]["scenario_budgets"][scenario])

    def test_plan_selects_filtered_scenarios(self):
        data = plan.build_plan(REGISTRY, ["chaos"],
                               scenarios=["chaos:master-rpc-error",
                                          "worker-fill-cleanup"],
                               commit=COMMIT, image=IMAGE)
        self.assertEqual(plan.validate(data, REGISTRY), [])
        ids = [job["id"] for job in data["jobs"] if job["kind"] == "chaos"]
        self.assertEqual(ids, ["chaos:master-rpc-error", "chaos:worker-fill-cleanup"])

    def test_plan_validation_rejects_bad_chaos_jobs(self):
        base = plan.build_plan(REGISTRY, ["chaos"], None, COMMIT,
                               image=IMAGE, concurrency=1)
        cases = []
        bad = json.loads(json.dumps(base))
        bad["jobs"][0]["features"] = ["bad feature"]
        cases.append(bad)
        bad = json.loads(json.dumps(base))
        bad["jobs"][1]["id"] = "chaos:Bad"
        cases.append(bad)
        bad = json.loads(json.dumps(base))
        bad["jobs"][1]["id"] = "chaos:undeclared"
        cases.append(bad)
        bad = json.loads(json.dumps(base))
        bad["jobs"][1]["params"]["seed"] = 1
        cases.append(bad)
        bad = json.loads(json.dumps(base))
        del bad["jobs"][1:]
        cases.append(bad)
        for data in cases:
            self.assertTrue(plan.validate(data, REGISTRY))
        bad_prefix = json.loads(json.dumps(base))
        bad_prefix["jobs"][1]["id"] = "ltp:master-rpc-error"
        self.assertTrue(plan.validate(bad_prefix, REGISTRY))

    def test_each_chaos_job_occupies_an_exclusive_wave(self):
        data = plan.build_plan(REGISTRY, ["ltp", "perf", "chaos"],
                               ["ltp:fs_perms_simple"], COMMIT,
                               image=IMAGE, concurrency=8)
        waves = scheduler.waves(data)
        self.assertEqual(waves[0], ["build"])
        flat = [job_id for wave in waves for job_id in wave]
        self.assertEqual(sorted(flat), sorted(job["id"] for job in data["jobs"]))
        for wave in waves[1:]:
            for job_id in wave:
                if job_id.startswith("chaos:") or job_id == "perf":
                    self.assertEqual(wave, [job_id])

    def test_feature_cache_key_is_sorted_and_isolated(self):
        legacy = artifact.cache_key(COMMIT, IMAGE, ["fuse", "core"])
        expected = hashlib.sha256(
            ("%s\n%s\ncore,fuse" % (COMMIT, IMAGE)).encode("utf-8")).hexdigest()
        self.assertEqual(legacy, expected)
        self.assertEqual(artifact.cache_key(COMMIT, IMAGE, ["core", "fuse"], []), legacy)
        with_features = artifact.cache_key(
            COMMIT, IMAGE, ["core", "fuse"],
            ["curvine-server/fault-injection"])
        self.assertNotEqual(with_features, legacy)
        self.assertEqual(
            artifact.cache_key(COMMIT, IMAGE, ["fuse", "core"],
                               ["curvine-server/fault-injection"]),
            with_features)
        other = artifact.cache_key(
            COMMIT, IMAGE, ["core", "fuse"],
            ["curvine-server/fault-injection", "other/feature"])
        self.assertNotEqual(other, with_features)

    def test_non_chaos_plan_keeps_legacy_build_shape(self):
        data = plan.build_plan(REGISTRY, ["ltp"], ["ltp:fs_perms_simple"],
                               COMMIT, image=IMAGE)
        self.assertNotIn("features", data["jobs"][0])
        self.assertEqual(plan.validate(data, REGISTRY), [])


class ExecutorChaosTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "runs"
        self.repo = Path(self.tmp.name) / "repo"
        self.repo.mkdir()
        env = ["git", "-C", str(self.repo), "-c", "user.email=t@example.com",
               "-c", "user.name=t"]
        subprocess.run(env[:3] + ["init", "-q"], check=True)
        subprocess.run(env + ["commit", "--allow-empty", "-qm", "seed"], check=True)
        self.commit = subprocess.run(
            ["git", "-C", str(self.repo), "rev-parse", "HEAD"],
            stdout=subprocess.PIPE, text=True, check=True).stdout.strip()
        self.version = "main-" + self.commit[:7]
        dist = self.repo / "build" / "dist"
        dist.mkdir(parents=True)
        (dist / "build-version").write_text(
            "package_version=%s\ncommit=%s\n" % (self.version, self.commit[:7]),
            encoding="utf-8")
        self.env_patch = mock.patch.dict(os.environ, {
            "CVTEST_SPLIT_SERVER_HOST": "127.0.0.1",
            "CVTEST_SPLIT_CLIENT_HOST": "127.0.0.1",
        }, clear=False)
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

    def make_plan(self, scenarios=None):
        return plan.build_plan(
            REGISTRY, ["chaos"], scenarios=scenarios or ["master-rpc-error"],
            commit=self.commit, image=IMAGE, concurrency=1)

    def populate_cache(self, plan_doc):
        build = plan_doc["jobs"][0]
        key = artifact.cache_key(self.commit, IMAGE, build["targets"],
                                 build.get("features") or [])
        cache_dir = Path(artifact.cache_path(self.root, key))
        dist = cache_dir / "dist"
        dist.mkdir(parents=True, exist_ok=True)
        (dist / "build-version").write_text(
            "package_version=%s\ncommit=%s\n" % (self.version, self.commit[:7]),
            encoding="utf-8")
        json_write(cache_dir / "build.json", {
            "schema_version": 1, "commit": self.commit, "image": IMAGE,
            "targets": build["targets"], "dirty": False,
            "features": build.get("features") or [],
        })
        return cache_dir

    def test_build_command_includes_fault_injection_feature(self):
        plan_doc = plan.build_plan(
            REGISTRY, ["chaos"], scenarios=["master-rpc-error"],
            commit=self.commit, image=IMAGE, concurrency=1)
        backend = SimpleNamespace(run=mock.Mock(side_effect=None))
        captured = []

        def run_build(spec, log_path=None):
            captured.append(spec)
            dist = self.repo / "build" / "dist"
            dist.mkdir(parents=True, exist_ok=True)
            (dist / "build-version").write_text(
                "package_version=%s\ncommit=%s\n" % (self.version, self.commit[:7]),
                encoding="utf-8")
            return JobResult(exit=0)

        backend.run = lambda spec, log_path=None: run_build(spec)
        runner = executor.Executor(
            plan_doc, self.root, backend, self.repo, ROOT, self.version,
            lanes=ROOT / "lanes", log=lambda _m: None)
        build = plan_doc["jobs"][0]
        runner.cache_dir = artifact.cache_path(
            self.root, artifact.cache_key(self.commit, IMAGE, build["targets"],
                                          build.get("features") or []))
        runner._run_build(build)
        self.assertEqual(len(captured), 1)
        command = captured[0].command[-1]
        self.assertIn("-p core", command)
        self.assertIn("-p fuse", command)
        self.assertIn("-f curvine-server/fault-injection", command)
        self.assertTrue((Path(runner.cache_dir) / "build.json").is_file())
        meta = json.loads((Path(runner.cache_dir) / "build.json").read_text())
        self.assertEqual(meta["features"], ["curvine-server/fault-injection"])

    def test_chaos_instance_id_fits_manifest_limit(self):
        self.assertEqual(executor._chaos_instance_id("chaos-master-rpc-error"),
                         "p2-chaos-chaos-master-rpc-error")
        journal = executor._chaos_instance_id("chaos-master-journal-crash")
        flush = executor._chaos_instance_id("chaos-master-journal-after-flush-crash")
        for value in (journal, flush):
            self.assertLessEqual(len(value), 32)
            self.assertRegex(value, r"^[a-z0-9-]{1,32}$")
        self.assertNotEqual(journal, flush)

    def test_chaos_split_job_wires_env_token_manifest_and_evidence(self):
        plan_doc = self.make_plan()
        self.populate_cache(plan_doc)
        events = []
        seen = {}

        class Split:
            def __init__(self):
                self.config = split.SplitConfig(
                    server_host="192.0.2.10", client_host="127.0.0.1",
                    local_hosts=("127.0.0.1",))

            def allocate_ports(self):
                events.append(("alloc", 23000))
                return {"master_rpc": 23000, "worker_rpc": 23004, "web": 23002}, 23000

            def release_ports(self, base):
                events.append(("release", base))

            def server_up(self, name, job_dir, image, limits, manifest, topology,
                          timeout=600):
                events.append(("up", name, manifest, timeout))
                return SimpleNamespace(container="server-container")

            def start_control(self, handle, port, token_path, timeout=120):
                events.append(("control", port, os.path.basename(token_path)))
                self.token_path = token_path
                self.port = port
                self.timeout = timeout

            def server_down(self, handle, topology):
                events.append(("down", handle.container))

        def hook(spec):
            job_dir = Path(dict((dest, src) for src, dest, _r in spec.mounts)["/runs"])
            token_path = job_dir / "work" / "chaos-token"
            self.assertTrue(token_path.is_file())
            self.assertEqual(stat.S_IMODE(token_path.stat().st_mode), 0o600)
            raw = token_path.read_text(encoding="utf-8")
            self.assertEqual(len(raw), 65)
            self.assertTrue(raw.endswith("\n"))
            token = raw.strip()
            self.assertRegex(token, r"^[0-9a-f]{64}$")
            self.assertNotIn(token, json.dumps(spec.env))
            self.assertNotIn(token, json.dumps(list(spec.mounts)))
            self.assertNotIn(token, " ".join(spec.command))
            manifest_path = job_dir / "work" / "chaos-manifest.json"
            manifest = json.loads(manifest_path.read_text())
            self.assertEqual(manifest["build"]["commit"], self.commit)
            self.assertFalse(manifest["build"]["dirty"])
            self.assertEqual(manifest["fault_injection"], {
                "enabled": True,
                "auth_token_env": "CURVINE_FAULT_TOKEN",
                "token_file": "/runs/work/chaos-token",
                "control_port": 23005,
            })
            self.assertTrue(manifest["fuse"]["enabled"])
            self.assertEqual(manifest["ports"],
                             {"master_rpc": 23000, "worker_rpc": 23004, "web": 23002})
            self.assertEqual(spec.env["CHAOS_SCENARIO"], "master-rpc-error")
            self.assertEqual(spec.env["CHAOS_SCENARIO_ID"], "chaos:master-rpc-error")
            self.assertEqual(spec.env["CHAOS_CONTROL_PORT"], "23005")
            self.assertEqual(spec.env["CHAOS_MASTER_WEB_PORT"], "23002")
            self.assertEqual(spec.env["CHAOS_WORKER_WEB_PORT"], "23003")
            self.assertEqual(spec.env["CHAOS_TOKEN_FILE"], "/runs/work/chaos-token")
            self.assertEqual(spec.env["CHAOS_MANIFEST"], "/runs/work/chaos-manifest.json")
            self.assertEqual(spec.env["TOPOLOGY_ROLE"], "client")
            self.assertEqual(int(spec.env["CHAOS_SCENARIO_TIMEOUT"]), 315)
            self.assertTrue(spec.privileged)
            self.assertTrue(spec.fuse)
            self.assertEqual(spec.command, ["bash", "/lane/chaos_container.sh"])
            run_dir = job_dir / spec.env["RUN_ID"]
            run_dir.mkdir(parents=True, exist_ok=True)
            json_write(run_dir / "run.json", {
                "status": "passed", "suite": "chaos:master-rpc-error"})
            server = job_dir / "roles" / "server"
            server.mkdir(parents=True, exist_ok=True)
            for name in ("deploy.log", "teardown.log", "chaos-control.log",
                         "chaos-events.jsonl"):
                (server / name).write_text("log\n", encoding="utf-8")
            seen.update(spec=spec, job_dir=job_dir, spec_token=token)
            return JobResult(exit=0)

        backend = SimpleNamespace(
            run=lambda spec, log_path=None: hook(spec))
        runner = executor.Executor(
            plan_doc, self.root, backend, self.repo, ROOT, self.version,
            lanes=ROOT / "lanes", log=lambda _m: None)
        runner.split = Split()
        lane_doc = runner.run()
        self.assertEqual(lane_doc["status"], "completed")
        self.assertEqual(lane_doc["jobs"][1]["name"], "chaos:master-rpc-error")
        self.assertEqual(lane_doc["jobs"][1]["status"], "completed")
        self.assertEqual(events[0], ("alloc", 23000))
        self.assertEqual(events[1][0], "up")
        self.assertEqual(events[1][3], 300)
        self.assertEqual(events[2], ("control", 23005, "chaos-token"))
        self.assertEqual(events[3], ("down", "server-container"))
        self.assertEqual(events[4], ("release", 23000))
        self.assertFalse((seen["job_dir"] / "work" / "chaos-token").exists())
        run_json = json.loads((seen["job_dir"] / "chaos-master-rpc-error" /
                               "run.json").read_text())
        for name in ("deploy.log", "teardown.log", "chaos-control.log",
                     "chaos-events.jsonl"):
            self.assertIn("logs/server/" + name, run_json["artifacts"])
        self.assertNotIn("chaos-token", json.dumps(run_json))

    def test_missing_start_control_cleans_token_and_server(self):
        plan_doc = self.make_plan()
        self.populate_cache(plan_doc)
        events = []

        class NoControlSplit:
            def __init__(self):
                self.config = split.SplitConfig(
                    server_host="192.0.2.10", client_host="127.0.0.1",
                    local_hosts=("127.0.0.1",))

            def allocate_ports(self):
                return {"master_rpc": 23000, "worker_rpc": 23004, "web": 23002}, 23000

            def release_ports(self, base):
                events.append(("release", base))

            def server_up(self, *args, **kwargs):
                events.append("up")
                return SimpleNamespace(container="server-container")

            def server_down(self, handle, topology):
                events.append("down")

        calls = []

        def unexpected(spec, log_path=None):
            calls.append(spec)

        backend = SimpleNamespace(run=unexpected)
        runner = executor.Executor(
            plan_doc, self.root, backend, self.repo, ROOT, self.version,
            lanes=ROOT / "lanes", log=lambda _m: None)
        runner.split = NoControlSplit()
        lane_doc = runner.run()
        self.assertEqual(lane_doc["status"], "failed")
        self.assertEqual(events, ["up", "down", ("release", 23000)])
        token = self.root / "jobs" / "chaos-master-rpc-error" / "work" / "chaos-token"
        self.assertFalse(token.exists())
        self.assertEqual(calls, [])

    def test_server_up_failure_records_deploy_failed_run_json(self):
        plan_doc = self.make_plan()
        self.populate_cache(plan_doc)
        events = []

        class FailingSplit:
            def __init__(self):
                self.config = split.SplitConfig(
                    server_host="192.0.2.10", client_host="127.0.0.1",
                    local_hosts=("127.0.0.1",))

            def allocate_ports(self):
                return {"master_rpc": 23000, "worker_rpc": 23004, "web": 23002}, 23000

            def release_ports(self, base):
                events.append(("release", base))

            def server_up(self, *args, **kwargs):
                events.append("up")
                raise split.SplitError("boom deploy")

        calls = []

        def unexpected(spec, log_path=None):
            calls.append(spec)

        backend = SimpleNamespace(run=unexpected)
        runner = executor.Executor(
            plan_doc, self.root, backend, self.repo, ROOT, self.version,
            lanes=ROOT / "lanes", log=lambda _m: None)
        runner.split = FailingSplit()
        lane_doc = runner.run()
        self.assertEqual(lane_doc["status"], "failed")
        self.assertEqual(events, ["up", ("release", 23000)])
        job_dir = self.root / "jobs" / "chaos-master-rpc-error"
        self.assertFalse((job_dir / "work" / "chaos-token").exists())
        run_json = json.loads((job_dir / "chaos-master-rpc-error" / "run.json").read_text())
        self.assertEqual(run_json["status"], "deploy_failed")
        self.assertEqual(calls, [])


class SplitControlTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.token = Path(self.tmp.name) / "token"
        self.token.write_text(TOKEN + "\n", encoding="utf-8")
        os.chmod(self.token, 0o600)
        self.backend = object.__new__(split.SplitCluster)
        self.calls = []

        class Server:
            name = "server"
            local = False

            def run(inner, argv, timeout=30, log_path=None):
                self.calls.append(list(argv))
                if "tail" in argv:
                    return 0, "helper log line"
                return 0, ""

        self.backend.server = Server()
        self.backend.config = split.SplitConfig(
            server_host="192.0.2.10", client_host="192.0.2.11")
        self.handle = SimpleNamespace(
            container="server-c", manifest="/runs/work/chaos-manifest.json",
            job_dir=self.tmp.name)

    def patched_http(self, response):
        seen = {}

        class Response:
            status = 200

            def read(inner, _size):
                return b'{"ok": true}'

        class Conn:
            def __init__(inner, host, port, timeout=2):
                seen["host"] = host
                seen["port"] = port
                seen["timeout"] = timeout

            def request(inner, method, path, headers=None):
                seen["method"] = method
                seen["path"] = path
                seen["headers"] = dict(headers or {})

            def getresponse(inner):
                seen["response"] = response
                return response

            def close(inner):
                pass

        return Conn, seen

    def test_start_control_uses_token_without_argv_leak(self):
        conn_cls, seen = self.patched_http(SimpleNamespace(
            status=200, read=lambda _n: b'{"ok": true}'))
        with mock.patch.object(split.http.client, "HTTPConnection", conn_cls):
            self.backend.start_control(self.handle, 23005, str(self.token), timeout=5)
        argv = self.calls[0]
        self.assertEqual(argv[:4], ["docker", "exec", "-d", "server-c"])
        self.assertIn("PYTHONPATH=/cvtest", argv)
        self.assertEqual(argv[argv.index("python3"):], [
            "python3", "-m", "tools.chaos.control",
            "--manifest", "/runs/work/chaos-manifest.json",
            "--port", "23005",
            "--log", "/runs/roles/server/chaos-control.log",
            "--role", "server", "--master-host", "192.0.2.10",
            "--worker-host", "192.0.2.10", "--client-host", "192.0.2.11",
        ])
        self.assertNotIn(TOKEN, " ".join(argv))
        self.assertEqual(seen["host"], "192.0.2.10")
        self.assertEqual(seen["port"], 23005)
        self.assertEqual(seen["method"], "GET")
        self.assertEqual(seen["path"], "/health")
        self.assertEqual(seen["headers"]["Authorization"], "Bearer " + TOKEN)

    def test_start_control_local_server_probes_loopback(self):
        conn_cls, seen = self.patched_http(SimpleNamespace(
            status=200, read=lambda _n: b'{"ok": true}'))
        self.backend.server.name = "server"
        self.backend.server.local = True
        with mock.patch.object(split.http.client, "HTTPConnection", conn_cls):
            self.backend.start_control(self.handle, 23005, str(self.token), timeout=5)
        self.assertEqual(seen["host"], "127.0.0.1")

    def test_start_control_rejects_bad_port_and_token(self):
        for port in (1023, 65536, True, "23005", 23005.5):
            with self.assertRaises(split.SplitError):
                self.backend.start_control(self.handle, port, str(self.token))
        symlink = Path(self.tmp.name) / "link"
        os.symlink(self.token, symlink)
        with self.assertRaises(split.SplitError) as raised:
            self.backend.start_control(self.handle, 23005, str(symlink))
        self.assertIn("regular file", str(raised.exception))
        broad = Path(self.tmp.name) / "broad"
        broad.write_text(TOKEN + "\n")
        os.chmod(broad, 0o644)
        with self.assertRaises(split.SplitError) as raised:
            self.backend.start_control(self.handle, 23005, str(broad))
        self.assertIn("permissions", str(raised.exception))
        for content, message in (("", "empty or malformed"),
                                 ("a b\n", "empty or malformed"),
                                 ("x" * 513, "empty or malformed")):
            path = Path(self.tmp.name) / "bad"
            path.write_text(content)
            os.chmod(path, 0o600)
            with self.assertRaises(split.SplitError) as raised:
                self.backend.start_control(self.handle, 23005, str(path))
            self.assertIn(message, str(raised.exception))
        with self.assertRaises(split.SplitError):
            self.backend.start_control(self.handle, 23005,
                                       str(Path(self.tmp.name) / "missing"))

    def test_start_control_launch_failure_and_health_timeout(self):
        class Server:
            name = "server"
            local = False

            def __init__(self, rc=0):
                self.rc = rc
                self.calls = []

            def run(self, argv, timeout=30, log_path=None):
                self.calls.append(argv)
                if "tail" in argv:
                    return 0, "tail line"
                return self.rc, "exec failed detail"

        server = Server(rc=3)
        self.backend.server = server
        with self.assertRaises(split.SplitError) as raised:
            self.backend.start_control(self.handle, 23005, str(self.token))
        self.assertIn("could not start", str(raised.exception))
        self.assertIn("exec failed detail", str(raised.exception))

        server = Server(rc=0)
        self.backend.server = server
        clock = {"now": 100.0}

        class Boom:
            def __init__(self, *args, **kwargs):
                pass

            def request(self, *args, **kwargs):
                raise OSError("refused")

            def close(self):
                pass

        def fake_time():
            return clock["now"]

        def fake_sleep(delay):
            clock["now"] += 10

        with mock.patch.object(split.http.client, "HTTPConnection", Boom), \
                mock.patch.object(split.time, "time", side_effect=fake_time), \
                mock.patch.object(split.time, "sleep", side_effect=fake_sleep):
            with self.assertRaises(split.SplitError) as raised:
                self.backend.start_control(self.handle, 23005, str(self.token), timeout=5)
        message = str(raised.exception)
        self.assertIn("was not ready", message)
        self.assertIn("tail line", message)
        self.assertIn("refused", message)
        self.assertNotIn(TOKEN, message)
        self.assertTrue(any("tail" in argv for argv in server.calls))
        self.assertTrue(all(TOKEN not in " ".join(argv) for argv in server.calls))


def fake_stat(mode, size=80):
    return os.stat_result((mode, 0, 0, 1, 0, 0, size, 1000, 1000, 1000))


class ManifestAndConfigTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.work = Path(self.tmp.name) / "work"

    def test_fault_manifest_validation(self):
        self.assertEqual(manifest_mod.validate(fault_manifest(self.work)), [])
        _, ports = manifest_mod.load(self._write(fault_manifest(self.work)))
        self.assertEqual(ports["journal_rpc"], 18996)
        disabled = base_manifest(self.work, {"enabled": False,
                                            "auth_token_env": "CURVINE_FAULT_TOKEN"})
        self.assertEqual(manifest_mod.validate(disabled), [])
        disabled_with_token = fault_manifest(self.work, enabled=False)
        self.assertEqual(manifest_mod.validate(disabled_with_token), [])

    def test_fault_manifest_rejects_invalid_fields(self):
        cases = [
            {"enabled": True, "auth_token_env": "CURVINE_FAULT_TOKEN"},
            {"enabled": True, "auth_token_env": "1BAD", "token_file": "/runs/work/t"},
            {"enabled": True, "auth_token_env": "CURVINE_FAULT_TOKEN",
             "token_file": "/tmp/token"},
            {"enabled": True, "auth_token_env": "CURVINE_FAULT_TOKEN",
             "token_file": "runs/token"},
            {"enabled": True, "auth_token_env": "CURVINE_FAULT_TOKEN",
             "token_file": "/runs/../token"},
            {"enabled": "yes", "auth_token_env": "CURVINE_FAULT_TOKEN"},
            {"enabled": True, "auth_token_env": "CURVINE_FAULT_TOKEN",
             "token_file": "/runs/work/token", "extra": 1},
            {"enabled": True, "auth_token_env": "CURVINE_FAULT_TOKEN",
             "token_file": "/runs/work/token", "control_port": 19001},
            {"enabled": True, "auth_token_env": "CURVINE_FAULT_TOKEN",
             "token_file": "/runs/work/token", "control_port": 80},
        ]
        for fault in cases:
            data = base_manifest(self.work)
            data["fault_injection"] = fault
            errors = manifest_mod.validate(data)
            if not errors:
                _, errors = manifest_mod.derive_ports(data)
            self.assertTrue(errors, fault)
        data = fault_manifest(self.work, control_port=19002)
        with self.assertRaises(manifest_mod.ManifestError) as raised:
            manifest_mod.load(self._write(data))
        self.assertIn("conflicts with service ports", str(raised.exception))

    def _write(self, data):
        path = Path(self.tmp.name) / "manifest.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def test_config_patch_writes_fault_section_only_when_enabled(self):
        data = fault_manifest(self.work)
        _, ports = manifest_mod.load(self._write(data))
        conf = Path(self.tmp.name) / "curvine-cluster.toml"
        shutil.copyfile(CONF_FIXTURE, conf)
        topology = split.SplitConfig(
            server_host="192.0.2.10", client_host="192.0.2.11").topology("server")
        keys = config_patch.patch(str(conf), data, ports, topology)
        self.assertIn("fault_injection.enabled", keys)
        self.assertIn("fault_injection.auth_token_env", keys)
        text = conf.read_text()
        self.assertIn("[fault_injection]\nenabled = true\n"
                      'auth_token_env = "CURVINE_FAULT_TOKEN"', text)
        try:
            import tomllib
        except ImportError:
            pass
        else:
            parsed = tomllib.loads(text)
            self.assertEqual(parsed["fault_injection"], {
                "enabled": True, "auth_token_env": "CURVINE_FAULT_TOKEN"})
        config_patch.patch(str(conf), data, ports, topology)
        self.assertEqual(conf.read_text(), text)

        plain = base_manifest(self.work)
        _, plain_ports = manifest_mod.load(self._write(plain))
        conf2 = Path(self.tmp.name) / "plain.toml"
        shutil.copyfile(CONF_FIXTURE, conf2)
        keys2 = config_patch.patch(str(conf2), plain, plain_ports, topology)
        self.assertNotIn("fault_injection.enabled", keys2)
        self.assertNotIn("[fault_injection]", conf2.read_text())

    def test_config_patch_rejects_missing_auth_token_env(self):
        data = base_manifest(self.work, {
            "enabled": True, "token_file": "/runs/work/chaos-token"})
        ports = {"master_rpc": 18995, "journal_rpc": 18996,
                 "worker_rpc": 18997, "master_web": 19001, "worker_web": 19002}
        conf = Path(self.tmp.name) / "curvine-cluster.toml"
        shutil.copyfile(CONF_FIXTURE, conf)
        topology = split.SplitConfig(
            server_host="192.0.2.10", client_host="192.0.2.11").topology("server")
        with self.assertRaises(config_patch.PatchError) as raised:
            config_patch.patch(str(conf), data, ports, topology)
        self.assertEqual(raised.exception.key, "fault_injection.auth_token_env")
        self.assertEqual(conf.read_text(), CONF_FIXTURE.read_text())

    def test_config_patch_rejects_invalid_auth_env_name(self):
        data = base_manifest(self.work, {
            "enabled": True, "auth_token_env": "bad env",
            "token_file": "/runs/work/chaos-token"})
        ports = {"master_rpc": 18995, "journal_rpc": 18996,
                 "worker_rpc": 18997, "master_web": 19001, "worker_web": 19002}
        conf = Path(self.tmp.name) / "curvine-cluster.toml"
        shutil.copyfile(CONF_FIXTURE, conf)
        topology = split.SplitConfig(
            server_host="192.0.2.10", client_host="192.0.2.11").topology("server")
        with self.assertRaises(config_patch.PatchError):
            config_patch.patch(str(conf), data, ports, topology)


class LifecycleFaultTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.state = self.root / "state"
        self.state.mkdir()
        self.env = mock.patch.dict(os.environ, {
            "CVDEPLOY_STATE_ROOT": str(self.state)}, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.manifest = fault_manifest(self.state / "inst")
        self.manifest["timeouts"] = {"startup": 10, "readiness": 10, "teardown": 5}

    def test_fault_token_validation(self):
        manifest = {"fault_injection": {
            "enabled": True, "auth_token_env": "X",
            "token_file": "/runs/work/token"}}
        with mock.patch.object(lifecycle.os, "lstat",
                               return_value=fake_stat(stat.S_IFREG | 0o600)), \
                mock.patch("builtins.open", mock.mock_open(read_data="tok\n")):
            self.assertEqual(lifecycle._fault_token(manifest), "tok")
        for info in (fake_stat(stat.S_IFLNK | 0o777),
                     fake_stat(stat.S_IFDIR | 0o700),
                     fake_stat(stat.S_IFREG | 0o640)):
            with mock.patch.object(lifecycle.os, "lstat", return_value=info), \
                    mock.patch("builtins.open", mock.mock_open(read_data="tok\n")):
                with self.assertRaises(ValueError):
                    lifecycle._fault_token(manifest)
        with mock.patch.object(lifecycle.os, "lstat",
                               side_effect=FileNotFoundError(2, "missing")):
            with self.assertRaises(ValueError):
                lifecycle._fault_token(manifest)
        for content in ("", "a b\n", "x" * 513):
            with mock.patch.object(lifecycle.os, "lstat",
                                   return_value=fake_stat(stat.S_IFREG | 0o600)), \
                    mock.patch("builtins.open", mock.mock_open(read_data=content)):
                with self.assertRaises(ValueError):
                    lifecycle._fault_token(manifest)
        disabled = {"fault_injection": {"enabled": False, "auth_token_env": "X"}}
        self.assertIsNone(lifecycle._fault_token(disabled))
        bad = {"fault_injection": {"enabled": True, "auth_token_env": "X",
                                   "token_file": "/tmp/token"}}
        with self.assertRaises(ValueError):
            lifecycle._fault_token(bad)

    def test_apply_fault_env_only_when_enabled(self):
        env = {"A": "1"}
        disabled = {"fault_injection": {"enabled": False, "auth_token_env": "X"}}
        self.assertEqual(lifecycle._apply_fault_env(disabled, env), {"A": "1"})
        with mock.patch.object(lifecycle, "_fault_token", return_value=TOKEN):
            result = lifecycle._apply_fault_env(self.manifest, env)
        self.assertEqual(result["CURVINE_FAULT_TOKEN"], TOKEN)

    def host_patches(self, free=None):
        uname = SimpleNamespace(machine="x86_64")
        release = {"ID": "ubuntu", "VERSION_ID": "22.04"}
        free = free or (lambda port: True)
        run = SimpleNamespace(stdout="glibc 2.39\n")

        stack = contextlib.ExitStack()
        stack.enter_context(mock.patch.object(lifecycle.os, "uname", return_value=uname))
        stack.enter_context(mock.patch.object(lifecycle, "_os_release", return_value=release))
        stack.enter_context(mock.patch.object(lifecycle.subprocess, "run",
                                              return_value=run))
        stack.enter_context(mock.patch.object(lifecycle, "_port_free",
                                              side_effect=lambda port, host: free(port)))
        return stack

    def test_host_checks_include_control_port_for_server(self):
        _, ports = manifest_mod.load(
            self._manifest_file(self.manifest))
        topology = split.SplitConfig(
            server_host="192.0.2.10", client_host="192.0.2.11").topology("server")
        seen = []

        def free(port):
            seen.append(port)
            return True

        with self.host_patches(free):
            ok, reason, message = lifecycle.host_checks(self.manifest, ports, topology)
        self.assertTrue(ok, message)
        self.assertEqual(seen[-1], 19010)
        with self.host_patches(lambda port: port != 19010):
            ok, reason, message = lifecycle.host_checks(self.manifest, ports, topology)
        self.assertFalse(ok)
        self.assertEqual(reason, "port_conflict")
        self.assertIn("chaos_control=19010", message)
        disabled = json.loads(json.dumps(self.manifest))
        disabled["fault_injection"]["enabled"] = False
        with self.host_patches(lambda port: port != 19010):
            ok, reason, message = lifecycle.host_checks(disabled, ports, topology)
        self.assertTrue(ok, message)

    def _manifest_file(self, data):
        path = self.root / "manifest.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def cluster(self, names=("master", "worker", "fuse"), state="ready"):
        paths = lifecycle.instance_paths(self.manifest)
        cluster = lifecycle._new_cluster(self.manifest, paths)
        cluster["state"] = state
        cluster["processes"] = [
            {"name": name, "pid": 100 + index, "pgid": 100 + index,
             "started_at": "2026-12-21T00:00:00Z"}
            for index, name in enumerate(names)]
        lifecycle._write_cluster(paths, cluster)
        return paths, cluster

    def test_restart_service_success_injects_env_and_updates_cluster(self):
        paths, cluster = self.cluster()
        cluster["restarts"] = [{"at": "old", "service": "master", "old_pid": 1,
                                "new_pid": 2, "env_keys": []}] * 105
        lifecycle._write_cluster(paths, cluster)
        started = []
        topology = split.SplitConfig(
            server_host="192.0.2.10", client_host="192.0.2.11").topology("server")
        fake_popen = SimpleNamespace(poll=lambda: None)

        def fake_start(name, argv, cwd, out_path, env):
            started.append((name, argv, cwd, out_path, env))
            return {"name": name, "pid": 900, "pgid": 900,
                    "started_at": "2026-12-21T00:00:00Z"}, fake_popen

        with mock.patch.object(lifecycle, "_stop_group", return_value=True) as stop, \
                mock.patch.object(lifecycle, "_fault_token", return_value=TOKEN), \
                mock.patch.object(lifecycle, "_start", side_effect=fake_start), \
                mock.patch.object(lifecycle, "_wait_endpoint", return_value=True), \
                mock.patch.object(lifecycle, "_alive", return_value=True):
            result = lifecycle.restart_service(
                self.manifest, lifecycle.instance_ports(self.manifest) if hasattr(
                    lifecycle, "instance_ports") else
                {"master_rpc": 18995, "journal_rpc": 18996, "worker_rpc": 18997,
                 "master_web": 19001, "worker_web": 19002},
                "master", topology=topology,
                extra_env={"CURVINE_FAULT_CRASH_POINT": "master.journal.before_enqueue"})
        stop.assert_called_once()
        self.assertEqual(result["old_pid"], 100)
        self.assertEqual(result["process"]["pid"], 900)
        self.assertEqual(len(started), 1)
        name, argv, cwd, out_path, env = started[0]
        self.assertEqual(name, "master")
        self.assertEqual(argv[0], str(paths["install"] + "/lib/curvine-server"))
        self.assertEqual(argv[1:], ["--service", "master", "--conf", paths["conf"]])
        self.assertTrue(out_path.endswith("logs/master.out"))
        self.assertEqual(env["CURVINE_FAULT_TOKEN"], TOKEN)
        self.assertEqual(env["CURVINE_FAULT_CRASH_POINT"],
                         "master.journal.before_enqueue")
        self.assertEqual(env["CURVINE_MASTER_HOSTNAME"], "192.0.2.10")
        self.assertEqual(env["CURVINE_CLIENT_HOSTNAME"], "192.0.2.11")
        saved = lifecycle.read_cluster(paths)
        names = {proc["name"]: proc for proc in saved["processes"]}
        self.assertEqual(names["master"]["pid"], 900)
        self.assertEqual(names["worker"]["pid"], 101)
        self.assertEqual(len(saved["restarts"]), 100)
        self.assertEqual(saved["restarts"][-1]["service"], "master")
        self.assertEqual(saved["restarts"][-1]["env_keys"],
                         ["CURVINE_FAULT_CRASH_POINT"])
        self.assertTrue(saved["readiness"]["process"]["ok"])

    def test_restart_uses_build_dir_artifact_paths(self):
        manifest = json.loads(json.dumps(self.manifest))
        manifest["artifact"] = {
            "source": "build_dir", "version": "main-dec55ca3",
            "path": "/workspace/build/dist", "arch": "x86_64",
        }
        paths = lifecycle.instance_paths(manifest)
        self.assertEqual(paths["install"], "/workspace/build/dist")
        self.assertEqual(paths["conf"],
                         "/workspace/build/dist/conf/curvine-cluster.toml")
        self.cluster()
        topology = split.SplitConfig(
            server_host="192.0.2.10", client_host="192.0.2.11").topology("server")
        client = split.SplitConfig(
            server_host="192.0.2.10", client_host="192.0.2.11").topology("client")
        started = []
        fake_popen = SimpleNamespace(poll=lambda: None)

        def fake_start(name, argv, cwd, out_path, env):
            started.append((name, argv, cwd, out_path, env))
            return {"name": name, "pid": 900, "pgid": 900,
                    "started_at": "2026-12-21T00:00:00Z"}, fake_popen

        with mock.patch.object(lifecycle, "_stop_group", return_value=True), \
                mock.patch.object(lifecycle, "_fault_token", return_value=TOKEN), \
                mock.patch.object(lifecycle, "_start", side_effect=fake_start), \
                mock.patch.object(lifecycle, "_wait_endpoint", return_value=True), \
                mock.patch.object(lifecycle, "_alive", return_value=True):
            lifecycle.restart_service(manifest, self.services(), "master",
                                      topology=topology)
        self.assertEqual(started[-1][1][0],
                         "/workspace/build/dist/lib/curvine-server")
        self.assertEqual(started[-1][1][1:], [
            "--service", "master", "--conf",
            "/workspace/build/dist/conf/curvine-cluster.toml"])

        with mock.patch.object(lifecycle, "_stop_group", return_value=True), \
                mock.patch.object(lifecycle, "_umount", return_value=True), \
                mock.patch.object(lifecycle, "_fault_token", return_value=TOKEN), \
                mock.patch.object(lifecycle, "_start", side_effect=fake_start), \
                mock.patch.object(lifecycle, "mount_entry",
                                  return_value={"mount_point": "m"}), \
                mock.patch.object(lifecycle, "_probe_data_path",
                                  return_value=(True, "")), \
                mock.patch.object(lifecycle, "_alive", return_value=True):
            lifecycle.restart_fuse(manifest, self.services(), topology=client)
        self.assertEqual(started[-1][1][:3], [
            "/workspace/build/dist/lib/curvine-fuse", "--conf",
            "/workspace/build/dist/conf/curvine-cluster.toml"])

    def services(self):
        return {"master_rpc": 18995, "journal_rpc": 18996, "worker_rpc": 18997,
                "master_web": 19001, "worker_web": 19002}

    def test_restart_service_rejections_and_failures(self):
        topology = split.SplitConfig(
            server_host="192.0.2.10", client_host="192.0.2.11").topology("server")
        client = split.SplitConfig(
            server_host="192.0.2.10", client_host="192.0.2.11").topology("client")
        with self.assertRaises(lifecycle.DeployFailure) as raised:
            lifecycle.restart_service(self.manifest, self.services(), "master",
                                      topology=client)
        self.assertEqual(raised.exception.reason, "config_patch_failed")
        with self.assertRaises(lifecycle.DeployFailure):
            lifecycle.restart_service(self.manifest, self.services(), "fuse",
                                      topology=topology)
        with self.assertRaises(lifecycle.DeployFailure) as raised:
            lifecycle.restart_service(self.manifest, self.services(), "master",
                                      topology=topology,
                                      extra_env={"NOT_ALLOWED": "1"})
        self.assertEqual(raised.exception.reason, "config_patch_failed")
        with mock.patch.object(lifecycle, "_lock", return_value=None):
            with self.assertRaises(lifecycle.DeployFailure) as raised:
                lifecycle.restart_service(self.manifest, self.services(), "master",
                                          topology=topology)
        self.assertEqual(raised.exception.reason, "state_conflict")
        paths = lifecycle.instance_paths(self.manifest)
        with self.assertRaises(lifecycle.DeployFailure) as raised:
            lifecycle.restart_service(self.manifest, self.services(), "master",
                                      topology=topology)
        self.assertEqual(raised.exception.reason, "state_conflict")
        self.cluster(names=("worker", "fuse"))
        with self.assertRaises(lifecycle.DeployFailure) as raised:
            lifecycle.restart_service(self.manifest, self.services(), "master",
                                      topology=topology)
        self.assertEqual(raised.exception.reason, "state_conflict")
        self.cluster()

        with mock.patch.object(lifecycle, "_stop_group", return_value=False):
            with self.assertRaises(lifecycle.DeployFailure) as raised:
                lifecycle.restart_service(self.manifest, self.services(), "master",
                                          topology=topology)
        self.assertEqual(raised.exception.reason, "stop_timeout")

        with mock.patch.object(lifecycle, "_stop_group", return_value=True), \
                mock.patch.object(lifecycle, "_fault_token",
                                  side_effect=ValueError("bad token")):
            with self.assertRaises(lifecycle.DeployFailure) as raised:
                lifecycle.restart_service(self.manifest, self.services(), "master",
                                          topology=topology)
        self.assertEqual(raised.exception.reason, "config_patch_failed")
        saved = lifecycle.read_cluster(paths)
        self.assertEqual(saved["state"], "failed")
        self.assertEqual(saved["failure"]["reason"], "config_patch_failed")

        self.cluster()
        with mock.patch.object(lifecycle, "_stop_group", return_value=True), \
                mock.patch.object(lifecycle, "_fault_token", return_value=TOKEN), \
                mock.patch.object(lifecycle, "_start", side_effect=OSError("no exec")):
            with self.assertRaises(lifecycle.DeployFailure) as raised:
                lifecycle.restart_service(self.manifest, self.services(), "master",
                                          topology=topology)
        self.assertEqual(raised.exception.reason, "process_start_failed")

        self.cluster()
        fake_popen = SimpleNamespace(poll=lambda: None)
        with mock.patch.object(lifecycle, "_stop_group", return_value=True), \
                mock.patch.object(lifecycle, "_fault_token", return_value=TOKEN), \
                mock.patch.object(lifecycle, "_start", return_value=(
                    {"name": "master", "pid": 900, "pgid": 900,
                     "started_at": "x"}, fake_popen)), \
                mock.patch.object(lifecycle, "_wait_endpoint", return_value=False):
            with self.assertRaises(lifecycle.DeployFailure) as raised:
                lifecycle.restart_service(self.manifest, self.services(), "master",
                                          topology=topology)
        self.assertEqual(raised.exception.reason, "startup_timeout")
        self.assertEqual(lifecycle.read_cluster(paths)["state"], "failed")

    def test_restart_fuse_success_and_failures(self):
        paths, cluster = self.cluster()
        client = split.SplitConfig(
            server_host="192.0.2.10", client_host="192.0.2.11").topology("client")
        server = split.SplitConfig(
            server_host="192.0.2.10", client_host="192.0.2.11").topology("server")
        with self.assertRaises(lifecycle.DeployFailure) as raised:
            lifecycle.restart_fuse(self.manifest, self.services(), topology=server)
        self.assertEqual(raised.exception.reason, "config_patch_failed")
        started = []
        fake_popen = SimpleNamespace(poll=lambda: None)

        def fake_start(name, argv, cwd, out_path, env):
            started.append((name, argv, cwd, out_path, env))
            return {"name": name, "pid": 901, "pgid": 901,
                    "started_at": "2026-12-21T00:00:00Z"}, fake_popen

        with mock.patch.object(lifecycle, "_stop_group", return_value=True) as stop, \
                mock.patch.object(lifecycle, "_umount", return_value=True) as umount, \
                mock.patch.object(lifecycle, "_fault_token", return_value=TOKEN), \
                mock.patch.object(lifecycle, "_start", side_effect=fake_start), \
                mock.patch.object(lifecycle, "mount_entry",
                                  return_value={"mount_point": "m"}), \
                mock.patch.object(lifecycle, "_probe_data_path",
                                  return_value=(True, "")), \
                mock.patch.object(lifecycle, "_alive", return_value=True):
            result = lifecycle.restart_fuse(
                self.manifest, self.services(), topology=client)
        stop.assert_called_once()
        umount.assert_called_once_with(self.manifest["instance"]["mount_path"],
                                       5, mock.ANY)
        self.assertEqual(result["old_pid"], 102)
        name, argv, cwd, out_path, env = started[0]
        self.assertEqual(name, "fuse")
        self.assertEqual(argv, [str(paths["install"] + "/lib/curvine-fuse"),
                                "--conf", paths["conf"],
                                "--mnt-path", self.manifest["instance"]["mount_path"]])
        self.assertEqual(env["CURVINE_FAULT_TOKEN"], TOKEN)
        saved = lifecycle.read_cluster(paths)
        by_name = {proc["name"]: proc for proc in saved["processes"]}
        self.assertEqual(by_name["fuse"]["pid"], 901)
        self.assertTrue(saved["readiness"]["mount"]["ok"])
        self.assertTrue(saved["readiness"]["data_path"]["ok"])

        self.cluster()
        with mock.patch.object(lifecycle, "_stop_group", return_value=True), \
                mock.patch.object(lifecycle, "_umount", return_value=False):
            with self.assertRaises(lifecycle.DeployFailure) as raised:
                lifecycle.restart_fuse(self.manifest, self.services(), topology=client)
        self.assertEqual(raised.exception.reason, "umount_failed")

        self.cluster()
        with mock.patch.object(lifecycle, "_stop_group", return_value=True), \
                mock.patch.object(lifecycle, "_umount", return_value=True), \
                mock.patch.object(lifecycle, "_fault_token", return_value=TOKEN), \
                mock.patch.object(lifecycle, "_start", return_value=(
                    {"name": "fuse", "pid": 902, "pgid": 902,
                     "started_at": "x"}, fake_popen)), \
                mock.patch.object(lifecycle, "mount_entry", return_value=None), \
                mock.patch.object(lifecycle, "_stop_group", return_value=True):
            with self.assertRaises(lifecycle.DeployFailure) as raised:
                lifecycle.restart_fuse(self.manifest, self.services(), topology=client)
        self.assertEqual(raised.exception.reason, "mount_not_ready")


class MergeAndReportTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.run_dir = Path(self.tmp.name) / "run"
        self.chaos = write_chaos_tree(self.run_dir)
        json_write(self.run_dir / "run.json", {
            "schema_version": 3, "status": "passed",
            "failure_attribution": None, "artifacts": ["existing.log"]})

    def merge(self, data, **kwargs):
        fragment_path = kwargs.get("fragment_path", self.chaos / "scenario.json")
        if fragment_path == self.chaos / "scenario.json":
            json_write(fragment_path, data)
        return merge_mod.merge(str(fragment_path), str(self.run_dir / "run.json"),
                               str(kwargs.get("chaos_dir", self.chaos)))

    def run_doc(self):
        return json.loads((self.run_dir / "run.json").read_text())

    def test_passed_merge_builds_bounded_block_and_artifacts(self):
        block = self.merge(fragment())
        self.assertEqual(block, {
            "gate_mode": "report_only",
            "scenario": "master-rpc-error",
            "title": "Master synchronous RPC error",
            "category": "metadata",
            "fault_class": "code_failpoint",
            "status": "passed",
            "seed": 20261221,
            "duration_ms": 10000,
            "checks": {"total": 2, "failed": 0, "failed_names": []},
            "fault_hit": True,
            "fault_hit_evidence": ["rule_executions=1"],
            "cleanup_ok": True,
            "interference": [],
        })
        run = self.run_doc()
        self.assertEqual(run["status"], "passed")
        self.assertIsNone(run["failure_attribution"])
        self.assertEqual(run["chaos"], block)
        self.assertEqual(run["artifacts"][0], "existing.log")
        for name in merge_mod.CHAOS_FILES:
            self.assertIn("chaos/" + name, run["artifacts"])
        self.assertNotIn("chaos/chaos-token", run["artifacts"])

    def test_failed_scenario_is_report_only_but_harness_failures_fail_lane(self):
        failed = fragment(status="failed", reason="oracle_safety_violation",
                          checks=[{"name": "baseline_intact", "ok": False},
                                  {"name": "fault_hit", "ok": True}])
        block = self.merge(failed)
        self.assertEqual(block["status"], "failed")
        self.assertEqual(block["reason"], "oracle_safety_violation")
        self.assertEqual(block["checks"]["failed_names"], ["baseline_intact"])
        self.assertEqual(self.run_doc()["status"], "passed")

        for status, reason, expected_reason in (
                ("invalid", "harness_error", "harness_error"),
                ("blocked", "environment_unsupported", "environment_unsupported"),
                ("aborted", "harness_error", "scenario_aborted"),
                ("aborted", "scenario_aborted", "scenario_aborted")):
            json_write(self.run_dir / "run.json", {
                "schema_version": 3, "status": "passed",
                "failure_attribution": None, "artifacts": []})
            self.merge(fragment(status=status, reason=reason))
            run = self.run_doc()
            self.assertEqual(run["status"], "failed")
            attribution = run["failure_attribution"]
            self.assertEqual(attribution["phase"], "suite")
            self.assertEqual(attribution["reason"], expected_reason)
            self.assertIn("master-rpc-error", attribution["message"])

    def test_existing_failed_run_attribution_is_preserved(self):
        original = {"phase": "build", "reason": "build_failed", "message": "no"}
        json_write(self.run_dir / "run.json", {
            "schema_version": 3, "status": "failed",
            "failure_attribution": original, "artifacts": []})
        self.merge(fragment(status="blocked", reason="environment_unsupported"))
        run = self.run_doc()
        self.assertEqual(run["status"], "failed")
        self.assertEqual(run["failure_attribution"], original)

    def test_fragment_contract_rejections(self):
        bad_cases = [
            fragment(id="Bad"),
            fragment(id="x"),
            fragment(status="weird"),
            fragment(status="failed", reason=None),
            fragment(status="passed", reason="fault_not_reached"),
            fragment(status="failed", reason="suite_failed"),
            fragment(checks={}),
        ]
        for data in bad_cases:
            before = (self.run_dir / "run.json").read_text()
            with self.assertRaises(ValueError):
                self.merge(data)
            self.assertEqual((self.run_dir / "run.json").read_text(), before)
        bad = self.chaos / "bad.json"
        bad.write_text(json.dumps(["not", "object"]))
        with self.assertRaises(ValueError):
            self.merge(None, fragment_path=bad)

    def test_path_and_file_safety(self):
        outside = Path(self.tmp.name) / "outside"
        outside.mkdir()
        with self.assertRaises(ValueError):
            self.merge(fragment(), chaos_dir=outside)
        other = outside / "other.json"
        json_write(other, fragment())
        with self.assertRaises(ValueError):
            merge_mod.merge(str(other), str(self.run_dir / "run.json"),
                            str(self.run_dir / "chaos"))
        link = self.chaos / "scenario.json"
        os.unlink(link)
        os.symlink(other, link)
        with self.assertRaises(ValueError) as raised:
            merge_mod.merge(str(link), str(self.run_dir / "run.json"), str(self.chaos))
        self.assertIn("regular file", str(raised.exception))
        missing = self.chaos / "missing.json"
        with self.assertRaises(ValueError):
            merge_mod.merge(str(missing), str(self.run_dir / "run.json"), str(self.chaos))
        os.unlink(link)
        link.write_text("{not json")
        with self.assertRaises(ValueError):
            self.merge(None)
        json_write(self.run_dir / "run.json", ["not", "object"])
        with self.assertRaises(ValueError):
            self.merge(fragment())

    def test_symlink_artifacts_are_not_included(self):
        os.unlink(self.chaos / "scenario.json")
        os.symlink("/etc/hostname", self.chaos / "scenario.json")
        json_write(self.chaos / "fragment.json", fragment())
        block = merge_mod.merge(str(self.chaos / "fragment.json"),
                                str(self.run_dir / "run.json"), str(self.chaos))
        self.assertEqual(block["scenario"], "master-rpc-error")
        self.assertNotIn("chaos/scenario.json", self.run_doc()["artifacts"])
        self.assertIn("chaos/environment.json", self.run_doc()["artifacts"])

    def test_checks_evidence_interference_and_sanitization(self):
        checks = [{"name": "check_%02d" % i, "ok": False} for i in range(60)]
        checks += [{"name": "Bad Name", "ok": False}, {"name": "check_00", "ok": False},
                   {"name": "fault_hit", "ok": True}]
        interference = [
            {"kind": "server_load_high", "severity": "warning"}
            for _ in range(12)
        ] + [{"kind": "Bad Kind", "severity": "bogus"},
             {"kind": "server_load_high", "severity": "bogus"},
             "not-an-object"]
        data = fragment(
            title="  master\tcrash\n" + "x" * 120,
            category="Not Valid",
            fault_class="code_failpoint",
            status="failed",
            reason="fault_not_reached",
            checks=checks,
            cleanup={"ok": False},
            evidence={
                "rule": {"executions": True},
                "crash": {"marker_matched": True},
                "operation_observed": "process_dead",
                "fill": {"present": True},
            },
            interference=interference)
        block = self.merge(data)
        self.assertEqual(block["checks"]["total"], len(checks))
        self.assertEqual(block["checks"]["failed"], 62)
        self.assertEqual(len(block["checks"]["failed_names"]), 40)
        self.assertEqual(block["checks"]["failed_names"][0], "check_00")
        self.assertNotIn("Bad Name", block["checks"]["failed_names"])
        self.assertEqual(len(block["interference"]), 10)
        self.assertTrue(all(item["kind"] == "server_load_high"
                            for item in block["interference"]))
        self.assertEqual(block["fault_hit_evidence"], [
            "crash_marker", "operation_observed=process_dead", "fill_present"])
        self.assertTrue(block["fault_hit"])
        self.assertFalse(block["cleanup_ok"])
        self.assertNotIn("title", block)
        self.assertNotIn("category", block)
        self.assertEqual(block["fault_class"], "code_failpoint")

        block = self.merge(fragment(
            evidence={"rule": {"executions": 0},
                      "operation_observed": "timeout",
                      "fill": {"present": False}}))
        self.assertFalse(block["fault_hit"])
        self.assertEqual(block["fault_hit_evidence"], [])
        block = self.merge(fragment(evidence={
            "operation_observed": "unknown", "crash": {"marker_matched": False}}))
        self.assertEqual(block["fault_hit_evidence"], [])
        block = self.merge(fragment(checks=[], cleanup={"ok": "yes"}))
        self.assertFalse(block["cleanup_ok"])
        self.assertEqual(block["checks"],
                         {"total": 0, "failed": 0, "failed_names": []})

    def test_missing_artifacts_are_omitted(self):
        for name in ("deploy.log", "chaos.log"):
            os.unlink(self.chaos / name)
        self.merge(fragment())
        artifacts = self.run_doc()["artifacts"]
        self.assertNotIn("chaos/deploy.log", artifacts)
        self.assertNotIn("chaos/chaos.log", artifacts)
        self.assertIn("chaos/scenario.json", artifacts)

    def test_merged_block_validates_against_run_schema(self):
        import jsonschema
        schema = json.loads((ROOT / "schemas" / "run.schema.json").read_text())
        chaos_schema = schema["properties"]["chaos"]
        validator = jsonschema.Draft202012Validator(chaos_schema)
        block = self.merge(fragment(status="failed", reason="fault_not_reached"))
        validator.validate(block)
        self.assertNotIn("suite_failed", chaos_schema["properties"]["reason"]["enum"])
        self.assertEqual(len(chaos_schema["properties"]["reason"]["enum"]), 9)
        with self.assertRaises(jsonschema.ValidationError):
            validator.validate(dict(block, reason="suite_failed"))
        with self.assertRaises(jsonschema.ValidationError):
            validator.validate(dict(block, extra=1))
        with self.assertRaises(jsonschema.ValidationError):
            validator.validate(dict(block, scenario="Bad"))
        with self.assertRaises(jsonschema.ValidationError):
            validator.validate(dict(block, interference=[{"kind": "x", "severity": "warning"}] * 11))

    def test_cli_merge_success_and_error(self):
        json_write(self.chaos / "scenario.json", fragment())
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = merge_mod.main(["--fragment", str(self.chaos / "scenario.json"),
                                 "--run-json", str(self.run_dir / "run.json"),
                                 "--chaos-dir", str(self.chaos)])
        self.assertEqual(rc, 0)
        self.assertIn("scenario=master-rpc-error status=passed fault_hit=True",
                      out.getvalue())
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = merge_mod.main(["--fragment", str(self.chaos / "missing.json"),
                                 "--run-json", str(self.run_dir / "run.json"),
                                 "--chaos-dir", str(self.chaos)])
        self.assertEqual(rc, 1)
        self.assertIn("chaos merge:", err.getvalue())

    def test_aggregate_profile_name_and_chaos_collection(self):
        run = json.loads((self.run_dir / "run.json").read_text())
        chaos_run = dict(run, suites=[], chaos={"scenario": "master-rpc-error"})
        self.assertEqual(agg.profile_name(chaos_run, "/runs/x"),
                         "chaos:master-rpc-error")
        plain = {"suites": [{"tool": "ltp", "suite": "ltp:fsx"}], "chaos": {}}
        self.assertEqual(agg.profile_name(plain, "/runs/x"), "ltp:fsx")
        bad = {"chaos": {"scenario": "Bad"}, "suites": []}
        self.assertEqual(agg.profile_name(bad, "/runs/20261221_abc"), "20261221_abc")
        a = dict(chaos_run, started_at="2026-12-21T01:00:00Z",
                 finished_at="2026-12-21T01:01:00Z")
        b = dict(chaos_run, started_at="2026-12-21T02:00:00Z",
                 finished_at="2026-12-21T02:01:00Z",
                 chaos={"scenario": "master-rpc-delay"})
        merged = agg.merge([("/runs/a", a), ("/runs/b", b)])
        self.assertEqual([block["scenario"] for block in merged["chaos"]],
                         ["master-rpc-error", "master-rpc-delay"])
        no_chaos = agg.merge([("/runs/a", {"status": "passed", "suites": [],
                                           "deploy": []})])
        self.assertNotIn("chaos", no_chaos)

    def report_run(self, blocks=None):
        run = {
            "schema_version": 2,
            "started_at": "2026-12-21T01:00:00Z",
            "finished_at": "2026-12-21T01:05:00Z",
            "status": "passed",
            "host": {"os": "Rocky Linux 9.3", "kernel": "6.8.0", "arch": "x86_64",
                     "user": "root", "cvtest_version": "unknown",
                     "hostname": "secret-host-123"},
            "deploy": [{"name": "preflight", "status": "passed", "duration_ms": 2}],
            "suites": [{
                "tool": "ltp", "suite": "ltp:posix-cv-smoke", "status": "passed",
                "json_path": "suites/ltp/result.json", "counts": {
                    "total": 1, "passed": 1, "failed": 0, "skipped": 0},
                "duration_ms": 1000,
            }],
            "failure_attribution": None,
            "cleanup": {"processes_left": 0, "mounts_left": 0,
                        "state_removed": False, "verified_at": "x"},
            "artifacts": [],
        }
        if blocks is not None:
            run["chaos"] = blocks
        return run

    def test_public_report_renders_report_only_chaos_section(self):
        block = self.merge(fragment(status="failed", reason="oracle_safety_violation",
                                    checks=[{"name": "baseline_intact", "ok": False},
                                            {"name": "fault_hit", "ok": True}],
                                    interference=[{"kind": "server_clock_skew",
                                                   "severity": "warning"}]))
        run = self.report_run(block)
        json_write(self.run_dir / "suites" / "ltp" / "result.json", {})
        rpr_dir = Path(self.tmp.name) / "report_run"
        (rpr_dir / "suites" / "ltp").mkdir(parents=True)
        json_write(rpr_dir / "suites" / "ltp" / "result.json", {
            "tool": "ltp", "suite": "posix-cv-smoke", "status": "completed",
            "return_code": 0, "passed_count": 1, "failed_count": 0,
            "total_count": 1, "test_cases": []})
        text, meta = rpr.render(run, str(rpr_dir))
        self.assertEqual([], rpr.validate_document(text, meta["date"]))
        self.assertIn("### Chaos", text)
        self.assertIn("report only, non-blocking", text)
        self.assertIn("| master-rpc-error | code_failpoint | FAIL |", text)
        self.assertIn("oracle_safety_violation", text)
        self.assertIn("failed checks baseline_intact", text)
        self.assertIn("| 1 | 10.0s |", text)
        self.assertIn("| Chaos | Report only; scenario verdicts never block a release | "
                      "1 scenarios; 0 passed, 1 failed | PASS |", text)
        # The run itself stays GO despite the failed chaos scenario.
        self.assertEqual("GO", meta["verdict"])
        self.assertNotIn("secret-host-123", text)
        self.assertNotIn("S" * 64, text)

        for needle in ("BadScenario", "TOPSECRET", "bad/reason"):
            bad = dict(block, scenario=needle, reason=needle,
                       fault_class=needle, failed_name=needle,
                       fault_hit_evidence=["secret=abcdef"])
            bad["checks"] = {"total": 1, "failed": 1,
                             "failed_names": [needle, "Bad Name"]}
            bad["interference"] = [{"kind": needle, "severity": "critical"}]
            text, meta = rpr.render(self.report_run([bad]), str(rpr_dir))
            # Invalid slugs are dropped rather than echoed into the public report.
            self.assertNotIn(needle, text)
            self.assertEqual([], rpr.validate_document(text, meta["date"]))

    def test_public_report_go_for_chaos_only_aggregate(self):
        block = self.merge(fragment())
        run = self.report_run([block])
        run["suites"] = []
        run["deploy"] = []
        profiles = [{
            "name": "chaos:master-rpc-error", "preflight": "NOT_RECORDED",
            "result": "PASS", "duration_ms": 1000, "class": "passed",
            "cleanup": "PASSED"}]
        rpr_dir = Path(self.tmp.name) / "report_run3"
        rpr_dir.mkdir(parents=True)
        text, meta = rpr.render(run, str(rpr_dir), profiles)
        self.assertEqual([], rpr.validate_document(text, meta["date"]))
        self.assertEqual("GO", meta["verdict"])
        self.assertIn("Container lane **PASSED**; ran **1** profiles in **1** module", text)
        self.assertIn("All **1** module passed with no failures.", text)
        self.assertIn("| Chaos | Report only; scenario verdicts never block a release | "
                      "1 scenarios; 1 passed, 0 failed | PASS |", text)

    def test_public_report_accepts_list_blocks_and_preserves_non_chaos_render(self):
        blocks = [self.merge(fragment()),
                  dict(self.merge(fragment(status="failed",
                                           reason="fault_not_reached")),
                       scenario="master-rpc-delay")]
        rpr_dir = Path(self.tmp.name) / "report_run2"
        (rpr_dir / "suites" / "ltp").mkdir(parents=True)
        json_write(rpr_dir / "suites" / "ltp" / "result.json", {
            "tool": "ltp", "suite": "posix-cv-smoke", "status": "completed",
            "return_code": 0, "passed_count": 1, "failed_count": 0,
            "total_count": 1, "test_cases": []})
        text, meta = rpr.render(self.report_run(blocks), str(rpr_dir))
        self.assertEqual([], rpr.validate_document(text, meta["date"]))
        self.assertIn("| Chaos | Report only; scenario verdicts never block a release | "
                      "2 scenarios; 1 passed, 1 failed | PASS |", text)
        self.assertIn("| master-rpc-delay | code_failpoint | FAIL |", text)
        plain, plain_meta = rpr.render(self.report_run(None), str(rpr_dir))
        self.assertNotIn("### Chaos", plain)
        self.assertNotIn("| Chaos |", plain)
        self.assertEqual([], rpr.validate_document(plain, plain_meta["date"]))
        self.assertIn("| Container lane |", plain)


class NightlyChaosTest(unittest.TestCase):
    BASE = {
        "COMMIT": COMMIT,
        "IMAGE": IMAGE,
        "SUITES": "",
        "RUN_NEXTEST": "1",
        "RUN_PERF": "1",
        "RUN_CURVINE_CI": "1",
        "CONCURRENCY": "2",
    }

    def build(self, **overrides):
        env = dict(self.BASE)
        env.update(overrides)
        return nightly_plan.build(env, REGISTRY)

    def test_chaos_is_off_by_default_and_enabled_by_toggle(self):
        default = self.build()
        self.assertNotIn("chaos", default["modules"])
        self.assertFalse(any(job["kind"] == "chaos" for job in default["jobs"]))
        enabled = self.build(RUN_CHAOS="1")
        self.assertIn("chaos", enabled["modules"])
        chaos_jobs = [job["id"] for job in enabled["jobs"] if job["kind"] == "chaos"]
        self.assertEqual(chaos_jobs, ["chaos:" + name for name in SCENARIO_NAMES])
        self.assertEqual(enabled["jobs"][0]["features"],
                         ["curvine-server/fault-injection"])

    def test_scenario_filter_requires_chaos_toggle(self):
        env = self.build(RUN_CHAOS="1",
                         CHAOS_SCENARIOS="master-rpc-error,chaos:worker-fill-cleanup,"
                                         "master-rpc-error")
        ids = [job["id"] for job in env["jobs"] if job["kind"] == "chaos"]
        self.assertEqual(ids, ["chaos:master-rpc-error", "chaos:worker-fill-cleanup"])
        with self.assertRaises(nightly_plan.PlanError) as raised:
            self.build(CHAOS_SCENARIOS="master-rpc-error")
        self.assertIn("RUN_CHAOS=1", str(raised.exception))
        with self.assertRaises(nightly_plan.PlanError):
            self.build(RUN_CHAOS="1", CHAOS_SCENARIOS="does-not-exist")
        with self.assertRaises(nightly_plan.PlanError):
            self.build(RUN_CHAOS="1", CHAOS_SCENARIOS="../escape")

    def test_nightly_plan_env_carries_chaos_settings(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
            subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@example.com",
                            "-c", "user.name=t", "commit", "--allow-empty", "-qm", "x"],
                           check=True)
            nightly = load("chaos_nightly_run", ROOT / "tools" / "nightly" / "run.py")
            env = nightly.plan_env(str(repo), IMAGE, "ltp:fsx", False, True, True, 2,
                                   chaos=True, scenarios="master-rpc-error")
            self.assertEqual(env["RUN_CHAOS"], "1")
            self.assertEqual(env["CHAOS_SCENARIOS"], "master-rpc-error")
            env = nightly.plan_env(str(repo), IMAGE, "ltp:fsx", True, True, True, 1)
            self.assertEqual(env["RUN_CHAOS"], "0")
            self.assertEqual(env["CHAOS_SCENARIOS"], "")


if __name__ == "__main__":
    unittest.main()
