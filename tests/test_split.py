import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from cvdeploy import config_patch, manifest  # noqa: E402
from cvdeploy.contract import normalize_topology, role_ports  # noqa: E402
from orchestrator import artifact, executor, modules, plan, split  # noqa: E402
from orchestrator.backends.base import JobResult  # noqa: E402

COMMIT = "d" * 40
IMAGE = "sha256:" + "e" * 64
VERSION = "test-split-1"
TARGETS = ["core", "fuse"]
REGISTRY = modules.load_registry(ROOT)
CONF_FIXTURE = os.path.join(ROOT, "tests", "fixtures", "curvine-cluster.toml")
MANIFEST_EXAMPLE = os.path.join(ROOT, "manifests", "deploy-local.example.json")


class SplitConfigTest(unittest.TestCase):
    def test_config_parses_split_environment(self):
        cfg = split.SplitConfig.from_env({
            "CVTEST_SPLIT_SERVER_HOST": "192.0.2.10",
            "CVTEST_SPLIT_CLIENT_HOST": "192.0.2.11",
            "CVTEST_SPLIT_SSH_PORT": "2222",
            "CVTEST_SPLIT_SSH_KEY": "/path/to/split_cvtest_key",
            "CVTEST_SPLIT_REMOTE_ROOT": "/var/lib/cvtest-split/",
            "CVTEST_SPLIT_PORT_BASE": "23000",
            "CVTEST_SPLIT_LOCAL_HOSTS": "192.0.2.11",
        })
        self.assertEqual(cfg.server_host, "192.0.2.10")
        self.assertEqual(cfg.client_host, "192.0.2.11")
        self.assertEqual(cfg.ssh_port, 2222)
        self.assertEqual(cfg.ssh_key, "/path/to/split_cvtest_key")
        self.assertEqual(cfg.remote_root, "/var/lib/cvtest-split")
        self.assertEqual(cfg.port_base, 23000)
        self.assertEqual(cfg.local_hosts, ("192.0.2.11",))
        self.assertEqual(cfg.topology("client"), {
            "role": "client",
            "master_host": "192.0.2.10",
            "worker_host": "192.0.2.10",
            "client_host": "192.0.2.11",
        })
        self.assertEqual(cfg.cli_args("server"), [
            "--role", "server",
            "--master-host", "192.0.2.10",
            "--worker-host", "192.0.2.10",
            "--client-host", "192.0.2.11",
        ])

    def test_split_environment_is_always_required(self):
        with self.assertRaises(ValueError):
            split.SplitConfig.from_env({})
        cfg = split.SplitConfig.from_env({
            "CVTEST_SPLIT_SERVER_HOST": "192.0.2.10",
            "CVTEST_SPLIT_CLIENT_HOST": "192.0.2.11",
            "CVTEST_SPLIT": "0",
        })
        self.assertEqual(cfg.server_host, "192.0.2.10")

    def test_split_rejects_incomplete_or_invalid_environment(self):
        with self.assertRaises(ValueError):
            split.SplitConfig.from_env({"CVTEST_SPLIT_SERVER_HOST": "10.0.0.1"})
        with self.assertRaises(ValueError):
            split.SplitConfig.from_env({"CVTEST_SPLIT": "1"})
        with self.assertRaises(ValueError):
            split.SplitConfig.from_env({
                "CVTEST_SPLIT_SERVER_HOST": "10.0.0.1",
                "CVTEST_SPLIT_CLIENT_HOST": "10.0.0.2",
                "CVTEST_SPLIT_SSH_PORT": "not-a-port",
            })
        with self.assertRaises(ValueError):
            split.SplitConfig.from_env({
                "CVTEST_SPLIT_SERVER_HOST": "10.0.0.1",
                "CVTEST_SPLIT_CLIENT_HOST": "10.0.0.2",
                "CVTEST_SPLIT_REMOTE_ROOT": "/",
            })
        for env in (
            {"CVTEST_SPLIT_REMOTE_ROOT": "/var/lib/bad path"},
            {"CVTEST_SPLIT_REMOTE_ROOT": "/var/lib/../escape"},
            {"CVTEST_SPLIT_SSH_USER": "bad user"},
        ):
            env.update({
                "CVTEST_SPLIT_SERVER_HOST": "10.0.0.1",
                "CVTEST_SPLIT_CLIENT_HOST": "10.0.0.2",
            })
            with self.assertRaises(ValueError):
                split.SplitConfig.from_env(env)
        with self.assertRaises(ValueError):
            split.SplitConfig.from_env({
                "CVTEST_SPLIT_SERVER_HOST": "-oProxyCommand=bad",
                "CVTEST_SPLIT_CLIENT_HOST": "10.0.0.2",
            })


class TopologyContractTest(unittest.TestCase):
    def test_server_host_shorthand_fills_master_and_worker(self):
        topology = normalize_topology(
            role="server", server_host="192.0.2.10",
            client_host="192.0.2.11")
        self.assertEqual(topology["role"], "server")
        self.assertEqual(topology["master_host"], "192.0.2.10")
        self.assertEqual(topology["worker_host"], "192.0.2.10")
        self.assertEqual(topology["client_host"], "192.0.2.11")
        ports = {"master_rpc": 1, "journal_rpc": 2, "master_web": 3,
                 "worker_rpc": 4, "worker_web": 5}
        self.assertEqual(role_ports(ports, "server"),
                         {"master_rpc": 1, "journal_rpc": 2, "master_web": 3,
                          "worker_rpc": 4, "worker_web": 5})
        self.assertEqual(role_ports(ports, "client"), {})

    def test_single_host_all_role_is_rejected(self):
        for role in ("all", "master", "worker", "", None):
            with self.assertRaises(ValueError):
                normalize_topology(role=role, master_host="10.0.0.1",
                                   worker_host="10.0.0.1",
                                   client_host="10.0.0.2")
        with self.assertRaises(ValueError):
            normalize_topology(role="server", master_host="10.0.0.1",
                               worker_host="10.0.0.2",
                               client_host="10.0.0.3")
        with self.assertRaises(ValueError):
            normalize_topology(role="client", master_host="10.0.0.1",
                               worker_host="10.0.0.1")
        with self.assertRaises(ValueError):
            normalize_topology(role="server", server_host="10.0.0.1")

    def test_config_patch_uses_master_host_for_journal_and_client(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        conf = os.path.join(tmp, "curvine-cluster.toml")
        shutil.copyfile(CONF_FIXTURE, conf)
        data, ports = manifest.load(MANIFEST_EXAMPLE)
        topology = normalize_topology(
            role="server", server_host="192.0.2.10",
            client_host="192.0.2.11")
        config_patch.patch(conf, data, ports, topology)
        text = Path(conf).read_text(encoding="utf-8")
        self.assertIn(
            'journal_addrs = [{id = 1, hostname = "192.0.2.10", port = 18996}]',
            text)
        self.assertIn(
            'master_addrs = [{hostname = "192.0.2.10", port = 18995}]', text)


class DummyHost:
    def __init__(self):
        self.calls = []

    def run(self, argv, timeout=None, log_path=None, check=False):
        self.calls.append(list(argv))
        return 0, "container-id"


class SplitClusterTest(unittest.TestCase):
    def test_ports_are_allocated_per_job_and_released(self):
        cfg = split.SplitConfig(
            server_host="127.0.0.1", client_host="127.0.0.1",
            port_base=45000)
        cluster = split.SplitCluster(cfg, ROOT)
        ports, base = cluster.allocate_ports()
        self.assertEqual(base, 45000)
        self.assertEqual(ports, {
            "master_rpc": 45000, "worker_rpc": 45004, "web": 45002})
        second, base2 = cluster.allocate_ports()
        self.assertNotEqual(base2, base)
        self.assertEqual(second["master_rpc"], base2)
        self.assertEqual(second["worker_rpc"], base2 + 4)
        self.assertEqual(second["web"], base2 + 2)
        cluster.release_ports(base)
        cluster.release_ports(base2)
        third, base3 = cluster.allocate_ports()
        self.assertEqual(base3, 45000)
        cluster.release_ports(base3)

    def test_server_container_is_host_network_without_sysctls_or_fuse(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        cfg = split.SplitConfig(
            server_host="127.0.0.1", client_host="127.0.0.1")
        cluster = split.SplitCluster(cfg, ROOT)
        dummy = DummyHost()
        cluster.server = dummy
        job_dir = Path(tmp) / "job"
        (job_dir / "work").mkdir(parents=True)
        handle = split.ServerHandle(
            container="cvtest-test-server", image=IMAGE,
            job_dir=str(job_dir), job_host=str(job_dir),
            host=dummy, remote=False, code_host=str(ROOT),
            state_host=str(job_dir / "roles/server/state"),
            dist_host=str(job_dir / "roles/server/dist"),
            work_host=str(job_dir / "work"))
        cluster._docker_run(handle, {"memory": "8g", "cpus": "2"})
        self.assertEqual(len(dummy.calls), 1)
        argv = dummy.calls[0]
        joined = " ".join(argv)
        self.assertIn("--network host", joined)
        self.assertNotIn("--sysctl", joined)
        self.assertNotIn("--privileged", joined)
        self.assertNotIn("/dev/fuse", joined)
        self.assertIn("--memory 8g", joined)
        self.assertIn("--cpus 2", joined)
        self.assertIn(":/runs", joined)
        self.assertIn(":/var/lib/curvine-cvtest", joined)
        self.assertIn(":/workspace/build/dist", joined)
        self.assertIn(":/cvtest:ro", joined)
        self.assertIn("--entrypoint /bin/sh", joined)
        self.assertIn("exec sleep 2147483647", joined)


class SplitImageRecoveryTest(unittest.TestCase):
    def test_chain_ids_match_docker_layerdb_chain_formula(self):
        first = "sha256:" + "a" * 64
        second = "sha256:" + "b" * 64
        chain_ids = split._image_chain_ids([first, second])
        expected_second = hashlib.sha256(
            ("sha256:" + "a" * 64 + " " + second).encode()
        ).hexdigest()
        self.assertEqual(chain_ids, ["a" * 64, expected_second])

    def _fake_docker_env(self, root):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        fake_bin = tmp / "bin"
        fake_bin.mkdir()
        docker = fake_bin / "docker"
        docker.write_text(
            "#!/usr/bin/env python3\n"
            "import os, sys\n"
            "args = sys.argv[1:]\n"
            "if args[:2] == ['info', '--format'] and len(args) == 3:\n"
            "    if args[2] == '{{.DockerRootDir}}':\n"
            "        print(os.environ['FAKE_DOCKER_ROOT'])\n"
            "        raise SystemExit(0)\n"
            "    if args[2] == '{{.Driver}}':\n"
            "        print('overlay2')\n"
            "        raise SystemExit(0)\n"
            "if args[:2] == ['image', 'inspect'] and '--format' not in args:\n"
            "    print('Error response from daemon: layer does not exist')\n"
            "    raise SystemExit(int(os.environ.get('FAKE_IMAGE_RC', '1')))\n"
            "if args[:2] == ['ps', '-aq']:\n"
            "    if os.environ.get('FAKE_CONTAINERS') == '1':\n"
            "        print('container123')\n"
            "    raise SystemExit(0)\n"
            "if args[:3] == ['image', 'ls', '-aq']:\n"
            "    raise SystemExit(0)\n"
            "raise SystemExit(3)\n",
            encoding="utf-8",
        )
        docker.chmod(docker.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        env = os.environ.copy()
        env["PATH"] = str(fake_bin) + os.pathsep + env.get("PATH", "")
        env["FAKE_DOCKER_ROOT"] = str(root)
        return env

    def _run_recovery_script(self, env, *args):
        return subprocess.run(
            [sys.executable, "-c", split._IMAGE_RECOVERY_SCRIPT] + list(args),
            env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )

    def test_recovery_script_quarantines_restores_and_deletes_layers(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        root = tmp / "docker-root"
        cid = "a" * 64
        cache_id = "cacheid123"
        link_name = "LINKABC"
        layer_dir = root / "image" / "overlay2" / "layerdb" / "sha256" / cid
        layer_dir.mkdir(parents=True)
        (layer_dir / "cache-id").write_text(cache_id, encoding="utf-8")
        cache_dir = root / "overlay2" / cache_id
        cache_dir.mkdir(parents=True)
        (cache_dir / "link").write_text(link_name, encoding="utf-8")
        link_path = root / "overlay2" / "l" / link_name
        link_path.parent.mkdir(parents=True)
        link_path.symlink_to("../%s/diff" % cache_id)
        env = self._fake_docker_env(root)
        proc = self._run_recovery_script(env, "recover", IMAGE, cid)
        self.assertEqual(proc.returncode, 0, proc.stdout)
        marker = [
            line for line in proc.stdout.splitlines()
            if line.startswith("CVTEST_LAYER_QUARANTINE=")
        ]
        self.assertEqual(len(marker), 1, proc.stdout)
        quarantine = marker[0].split("=", 1)[1].strip()
        self.assertFalse(layer_dir.exists())
        self.assertFalse(cache_dir.exists())
        self.assertFalse(link_path.is_symlink())
        self.assertTrue((Path(quarantine) / "layerdb" / cid).is_dir())
        self.assertTrue((Path(quarantine) / "cache" / cache_id).is_dir())
        self.assertTrue((Path(quarantine) / "manifest.json").is_file())

        proc = self._run_recovery_script(env, "restore", quarantine)
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertTrue(layer_dir.is_dir())
        self.assertTrue(cache_dir.is_dir())
        self.assertTrue(link_path.is_symlink())
        self.assertFalse(Path(quarantine).exists())

        proc = self._run_recovery_script(env, "recover", IMAGE, cid)
        self.assertEqual(proc.returncode, 0, proc.stdout)
        quarantine = [
            line for line in proc.stdout.splitlines()
            if line.startswith("CVTEST_LAYER_QUARANTINE=")
        ][0].split("=", 1)[1].strip()
        proc = self._run_recovery_script(env, "delete", quarantine)
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertFalse(Path(quarantine).exists())

    def test_recovery_script_refuses_when_server_has_containers(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        root = tmp / "docker-root"
        cid = "a" * 64
        layer_dir = root / "image" / "overlay2" / "layerdb" / "sha256" / cid
        layer_dir.mkdir(parents=True)
        env = self._fake_docker_env(root)
        env["FAKE_CONTAINERS"] = "1"
        proc = self._run_recovery_script(env, "recover", IMAGE, cid)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("refusing layer recovery", proc.stdout)
        self.assertTrue(layer_dir.is_dir())

    def test_ensure_image_recovers_conflict_and_retries_transfer(self):
        cfg = split.SplitConfig(
            server_host="192.0.2.10", client_host="127.0.0.1")
        cluster = split.SplitCluster(cfg, ROOT)
        conflict = (
            "rename /data/data1/docker/image/overlay2/layerdb/tmp/write-set-123 "
            "/data/data1/docker/image/overlay2/layerdb/sha256/%s: file exists"
            % ("a" * 64)
        )
        quarantine = "/data/data1/docker/cvtest-stale-layers/test"
        host = mock.Mock(name="server")
        host.name = "192.0.2.10"
        host.local = False
        host.remote = True

        def run(argv, timeout=None, log_path=None, check=False):
            host.calls.append(list(argv))
            if argv[:3] == ["docker", "image", "inspect"]:
                return 1, ""
            if argv[:2] == ["python3", "-c"] and argv[3] == "recover":
                return 0, "CVTEST_LAYER_QUARANTINE=" + quarantine
            if argv[:2] == ["python3", "-c"] and argv[3] == "delete":
                return 0, "deleted"
            return 0, ""

        host.run = run
        host.calls = []
        host.ssh_argv = lambda argv: ["ssh", "server"] + list(argv)
        cluster.server = host
        local_inspect = mock.Mock(returncode=0)
        with mock.patch(
            "orchestrator.split.subprocess.run", return_value=local_inspect,
        ), mock.patch.object(
            cluster, "_local_image_chain_ids",
            return_value=["a" * 64, "b" * 64],
        ), mock.patch.object(
            cluster, "_transfer_image",
            side_effect=[(0, 1, conflict), (0, 0, "Loaded image")],
        ) as transfer:
            cluster._ensure_image(IMAGE)
        self.assertEqual(transfer.call_count, 2)
        recover_calls = [
            call for call in host.calls
            if call[:2] == ["python3", "-c"] and call[3] == "recover"
        ]
        self.assertEqual(len(recover_calls), 1)
        self.assertEqual(recover_calls[0][4:], [IMAGE, "a" * 64, "b" * 64])
        delete_calls = [
            call for call in host.calls
            if call[:2] == ["python3", "-c"] and call[3] == "delete"
        ]
        self.assertEqual(delete_calls, [
            ["python3", "-c", split._IMAGE_RECOVERY_SCRIPT, "delete", quarantine]
        ])

    def test_ensure_image_restores_quarantine_when_retry_fails(self):
        cfg = split.SplitConfig(
            server_host="192.0.2.10", client_host="127.0.0.1")
        cluster = split.SplitCluster(cfg, ROOT)
        conflict = (
            "rename /var/lib/docker/image/overlay2/layerdb/tmp/write-set-1 "
            "/var/lib/docker/image/overlay2/layerdb/sha256/%s: file exists"
            % ("a" * 64)
        )
        quarantine = "/var/lib/docker/cvtest-stale-layers/test"
        host = mock.Mock(name="server")
        host.name = "192.0.2.10"
        host.local = False
        host.remote = True
        host.calls = []

        def run(argv, timeout=None, log_path=None, check=False):
            host.calls.append(list(argv))
            if argv[:3] == ["docker", "image", "inspect"]:
                return 1, ""
            if argv[:2] == ["python3", "-c"] and argv[3] == "recover":
                return 0, "CVTEST_LAYER_QUARANTINE=" + quarantine
            if argv[:2] == ["python3", "-c"] and argv[3] == "restore":
                return 0, "restored"
            return 0, ""

        host.run = run
        host.ssh_argv = lambda argv: ["ssh", "server"] + list(argv)
        cluster.server = host
        with mock.patch(
            "orchestrator.split.subprocess.run",
            return_value=mock.Mock(returncode=0),
        ), mock.patch.object(
            cluster, "_local_image_chain_ids", return_value=["a" * 64],
        ), mock.patch.object(
            cluster, "_transfer_image",
            side_effect=[(0, 1, conflict), (0, 1, "load failed again")],
        ), self.assertRaises(split.SplitError) as caught:
            cluster._ensure_image(IMAGE)
        self.assertIn("retry after layer recovery failed", str(caught.exception))
        restore_calls = [
            call for call in host.calls
            if call[:2] == ["python3", "-c"] and call[3] == "restore"
        ]
        self.assertEqual(len(restore_calls), 1)
        self.assertEqual(restore_calls[0][4:], [quarantine])


class FakeBackend:
    def __init__(self, hook=None):
        self.hook = hook
        self.specs = []

    def run(self, spec, log_path=None):
        self.specs.append(spec)
        if self.hook is not None:
            return self.hook(spec)
        run_dir = Path(mount_target(spec, "/runs")) / spec.env["RUN_ID"]
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "run.json").write_text(json.dumps({
            "status": "passed",
            "artifacts": [],
        }), encoding="utf-8")
        return JobResult(exit=0)


def mount_target(spec, target):
    for source, dest, _readonly in spec.mounts:
        if dest == target:
            return Path(source)
    raise AssertionError("no mount for %s in %r" % (target, spec.mounts))


class FakeSplit:
    def __init__(self, fail=False):
        self.config = split.SplitConfig(
            server_host="192.0.2.10", client_host="127.0.0.1",
            local_hosts=("127.0.0.1",))
        self.fail = fail
        self.events = []

    def allocate_ports(self):
        self.events.append("alloc")
        return {"master_rpc": 23000, "worker_rpc": 23004, "web": 23002}, 23000

    def release_ports(self, base):
        self.events.append(("release", base))

    def server_up(self, name, job_dir, image, limits, manifest_path, topology,
                  timeout=600):
        self.events.append(("up", manifest_path))
        filename = manifest_path.rsplit("/", 1)[-1]
        with open(os.path.join(job_dir, "work", filename), encoding="utf-8") as handle:
            data = json.load(handle)
        assert data["ports"]["master_rpc"] == 23000
        assert data["ports"]["worker_rpc"] == 23004
        assert data["ports"]["web"] == 23002
        if self.fail:
            raise split.SplitError("server boom")
        roles = Path(job_dir) / "roles" / "server"
        (roles / "state" / "m1-lane" / "logs").mkdir(parents=True, exist_ok=True)
        (roles / "deploy.log").write_text("server deploy\n", encoding="utf-8")
        (roles / "state" / "m1-lane" / "logs" / "master.out").write_text(
            "master out\n", encoding="utf-8")
        return object()

    def start_control(self, handle, port, token_path, timeout=120):
        self.events.append(("control", port, os.path.basename(token_path)))

    def server_down(self, handle, topology):
        self.events.append("down")


class SplitExecutorTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "runs"
        self.repo = Path(self._tmp.name) / "repo"
        self.repo.mkdir()
        self.env = mock.patch.dict(os.environ, {
            "CVTEST_SPLIT_SERVER_HOST": "127.0.0.1",
            "CVTEST_SPLIT_CLIENT_HOST": "127.0.0.1",
        }, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)

    def seed_cache(self):
        key = artifact.cache_key(COMMIT, IMAGE, TARGETS)
        cache = artifact.cache_path(self.root, key)
        seed = Path(self._tmp.name) / "seed"
        (seed / "conf").mkdir(parents=True)
        (seed / "build-version").write_text(
            "version=%s\npackage_version=%s\ncommit=%s\n"
            % (VERSION, VERSION, COMMIT[:7]), encoding="utf-8")
        (seed / "conf" / "curvine-cluster.toml").write_text("seed", encoding="utf-8")
        artifact.publish(seed, cache)
        artifact.write_meta(cache, {
            "schema_version": 1, "commit": COMMIT, "image": IMAGE,
            "targets": TARGETS, "dirty": False})
        return cache

    def run_plan(self, plan_doc, backend, fake_split):
        runner = executor.Executor(
            plan_doc, self.root, backend, self.repo, ROOT, VERSION,
            lanes=ROOT / "lanes", log=lambda _message: None)
        runner.split = fake_split
        return runner.run()

    def test_deploy_plan_requires_split_environment(self):
        plan_doc = plan.build_plan(
            REGISTRY, ["ltp"], ["ltp:fs_perms_simple"], COMMIT,
            image=IMAGE, concurrency=1)
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(executor.ExecutorError) as caught:
                executor.Executor(
                    plan_doc, self.root, FakeBackend(), self.repo, ROOT,
                    VERSION, lanes=ROOT / "lanes", log=lambda _message: None)
        self.assertIn("split topology is required", str(caught.exception))

    def test_cluster_free_module_does_not_require_split_environment(self):
        plan_doc = plan.build_plan(
            REGISTRY, ["nextest"], [], COMMIT, image=IMAGE, concurrency=1)
        with mock.patch.dict(os.environ, {}, clear=True):
            runner = executor.Executor(
                plan_doc, self.root, FakeBackend(), self.repo, ROOT,
                VERSION, lanes=ROOT / "lanes", log=lambda _message: None)
        self.assertIsNone(runner.split)

    def test_suite_runs_client_on_control_host_with_remote_server(self):
        self.seed_cache()
        seen = {}

        def hook(spec):
            seen["env"] = dict(spec.env)
            seen["mounts"] = [(str(s), d, ro) for s, d, ro in spec.mounts]
            run_dir = mount_target(spec, "/runs") / spec.env["RUN_ID"]
            run_dir.mkdir(parents=True, exist_ok=True)
            (run_dir / "run.json").write_text(
                json.dumps({"status": "passed", "artifacts": []}),
                encoding="utf-8")
            return JobResult(exit=0)

        plan_doc = plan.build_plan(
            REGISTRY, ["ltp"], ["ltp:fs_perms_simple"], COMMIT,
            image=IMAGE, concurrency=1)
        fake_split = FakeSplit()
        backend = FakeBackend(hook=hook)
        lane_doc = self.run_plan(plan_doc, backend, fake_split)

        self.assertEqual(lane_doc["status"], "completed")
        self.assertEqual(seen["env"]["TOPOLOGY_ROLE"], "client")
        self.assertEqual(seen["env"]["TOPOLOGY_MASTER_HOST"], "192.0.2.10")
        self.assertEqual(seen["env"]["TOPOLOGY_WORKER_HOST"], "192.0.2.10")
        self.assertEqual(seen["env"]["TOPOLOGY_CLIENT_HOST"], "127.0.0.1")
        targets = dict((target, source) for source, target, _ro in seen["mounts"])
        self.assertIn("/var/lib/curvine-cvtest", targets)
        self.assertTrue(targets["/var/lib/curvine-cvtest"].endswith(
            os.path.join("roles", "client", "state")))
        self.assertTrue(targets["/workspace/build/dist"].endswith(
            os.path.join("roles", "client", "dist")))
        self.assertEqual(fake_split.events[0], "alloc")
        self.assertEqual(fake_split.events[1], ("up", "/runs/work/manifest.json"))
        self.assertIn("down", fake_split.events)
        self.assertEqual(fake_split.events[-1], ("release", 23000))
        run_path = (self.root / "jobs" / "ltp-fs_perms_simple" /
                    "ltp-fs_perms_simple" / "run.json")
        run = json.loads(run_path.read_text(encoding="utf-8"))
        self.assertIn("logs/server/deploy.log", run["artifacts"])
        self.assertIn("logs/server/m1-lane/logs/master.out", run["artifacts"])

    def test_server_deploy_failure_is_recorded_without_running_client(self):
        self.seed_cache()
        plan_doc = plan.build_plan(
            REGISTRY, ["ltp"], ["ltp:fs_perms_simple"], COMMIT,
            image=IMAGE, concurrency=1)
        fake_split = FakeSplit(fail=True)
        backend = FakeBackend()
        lane_doc = self.run_plan(plan_doc, backend, fake_split)

        self.assertEqual(backend.specs, [])
        jobs = {job["name"]: job for job in lane_doc["jobs"]}
        self.assertEqual(jobs["ltp:fs_perms_simple"]["status"], "deploy_failed")
        self.assertEqual(lane_doc["status"], "failed")
        run_path = (self.root / "jobs" / "ltp-fs_perms_simple" /
                    "ltp-fs_perms_simple" / "run.json")
        run = json.loads(run_path.read_text(encoding="utf-8"))
        self.assertEqual(run["status"], "deploy_failed")
        self.assertEqual(run["failure_attribution"]["phase"], "deploy")
        self.assertIn("server boom", run["failure_attribution"]["message"])
        self.assertEqual(fake_split.events[-1], ("release", 23000))

    def test_perf_runs_client_role_with_external_manifest(self):
        self.seed_cache()
        plan_doc = plan.build_plan(
            REGISTRY, ["perf"], [], COMMIT, image=IMAGE, concurrency=1)
        fake_split = FakeSplit()
        recorded = {}

        def fake_profile_build(repo, image, instance, mount_path, ports=None):
            recorded["ports"] = dict(ports or {})
            work = "/var/lib/curvine-cvtest/%s" % instance
            return {
                "schema_version": 1,
                "instance": {
                    "id": instance, "work_dir": work,
                    "mount_path": mount_path, "worker_count": 1,
                    "reset_policy": "clean",
                },
                "artifact": {
                    "source": "build_dir", "version": VERSION,
                    "path": "/workspace/build/dist", "arch": "x86_64",
                },
                "build": {"commit": COMMIT, "image": image,
                          "toolchain": "prebuilt", "dirty": False},
                "ports": dict(ports or {}),
                "dirs": {
                    "meta": os.path.join(work, "meta"),
                    "journal": os.path.join(work, "journal"),
                    "worker_data": [os.path.join(work, "data")],
                    "logs": os.path.join(work, "logs"),
                },
                "fuse": {"enabled": True, "mount_options": []},
                "timeouts": {"startup": 180, "readiness": 120, "teardown": 60},
                "env": {"RUST_LOG": "info"},
            }

        def hook(spec):
            seen_spec["spec"] = spec
            run_dir = mount_target(spec, "/runs") / spec.env["RUN_ID"]
            run_dir.mkdir(parents=True, exist_ok=True)
            (run_dir / "run.json").write_text(
                json.dumps({"status": "passed", "artifacts": []}),
                encoding="utf-8")
            return JobResult(exit=0)

        seen_spec = {}
        with mock.patch("lanes.profile_manifest.build", side_effect=fake_profile_build):
            lane_doc = self.run_plan(plan_doc, FakeBackend(hook=hook), fake_split)
        self.assertEqual(lane_doc["status"], "completed")
        self.assertEqual(recorded["ports"], {
            "master_rpc": 23000, "worker_rpc": 23004, "web": 23002})
        spec = seen_spec["spec"]
        self.assertEqual(spec.command, ["bash", "/lane/perf_container.sh"])
        self.assertEqual(spec.env["PERF_MANIFEST"], "/runs/work/perf-manifest.json")
        self.assertEqual(spec.env["TOPOLOGY_ROLE"], "client")
        self.assertEqual(spec.env["TOPOLOGY_MASTER_HOST"], "192.0.2.10")
        manifest_file = (self.root / "jobs" / "perf" / "work" /
                         "perf-manifest.json")
        data = json.loads(manifest_file.read_text(encoding="utf-8"))
        self.assertEqual(data["ports"]["master_rpc"], 23000)


class LaneScriptTest(unittest.TestCase):
    def test_main_lane_passes_topology_arguments(self):
        text = (ROOT / "lanes" / "main_lane_container.sh").read_text(encoding="utf-8")
        self.assertIn("TOPOLOGY_ROLE", text)
        self.assertIn("--role", text)
        self.assertIn("--master-host", text)
        self.assertIn("--worker-host", text)
        self.assertIn("--client-host", text)

    def test_perf_lane_accepts_split_manifest_and_topology(self):
        text = (ROOT / "lanes" / "perf_container.sh").read_text(encoding="utf-8")
        self.assertIn("PERF_MANIFEST", text)
        self.assertIn("TOPOLOGY_ROLE", text)
        self.assertIn("--role", text)
        self.assertIn("--master-host", text)

    def test_common_profile_helpers_require_client_topology(self):
        text = (ROOT / "lanes" / "profiles" / "common.sh").read_text(encoding="utf-8")
        for name in ("TOPOLOGY_ROLE", "TOPOLOGY_MASTER_HOST",
                     "TOPOLOGY_WORKER_HOST", "TOPOLOGY_CLIENT_HOST"):
            self.assertIn(name, text)
        self.assertIn("$TOPOLOGY_ROLE", text)
        self.assertIn("client", text)
        self.assertIn("--master-host", text)
        self.assertIn("--worker-host", text)
        self.assertIn("--client-host", text)

    def test_legacy_wrappers_pass_topology(self):
        for rel in ("legacy/lane-b.sh", "legacy/lane-b-stop.sh"):
            text = (ROOT / rel).read_text(encoding="utf-8")
            for name in ("TOPOLOGY_ROLE", "TOPOLOGY_MASTER_HOST",
                         "TOPOLOGY_WORKER_HOST", "TOPOLOGY_CLIENT_HOST"):
                self.assertIn(name, text)
            self.assertIn("--role", text)
            self.assertIn("--master-host", text)
            self.assertIn("--worker-host", text)
            self.assertIn("--client-host", text)

    def test_workflows_no_longer_launch_single_container_lane(self):
        workflow = ROOT / ".github" / "workflows"
        for path in workflow.glob("*.yml"):
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("main_lane.py", text)
            self.assertNotIn("profile_runner.py", text)
        self.assertFalse((workflow / "full-chain-nightly.yml").exists())


class ProfileManifestTest(unittest.TestCase):
    def test_toolchain_is_unknown_when_rustc_is_absent(self):
        from lanes import profile_manifest
        with mock.patch("lanes.profile_manifest.subprocess.run",
                        side_effect=FileNotFoundError("rustc")):
            self.assertEqual(profile_manifest._toolchain(), "unknown")


if __name__ == "__main__":
    unittest.main()
