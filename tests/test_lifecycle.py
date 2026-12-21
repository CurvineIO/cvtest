import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from cvdeploy import lifecycle  # noqa: E402

SERVER = {
    "role": "server",
    "master_host": "192.0.2.10",
    "worker_host": "192.0.2.10",
    "client_host": "192.0.2.11",
}
CLIENT = dict(SERVER, role="client")


def make_manifest(base, reset_policy="restart"):
    work = os.path.join(base, "p1")
    return {
        "schema_version": 1,
        "instance": {
            "id": "p1",
            "work_dir": work,
            "mount_path": os.path.join(work, "mnt"),
            "worker_count": 1,
            "reset_policy": reset_policy,
        },
        "artifact": {
            "source": "file",
            "version": "0.6.1-alpha",
            "path": os.path.join(base, "curvine.tar.gz"),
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
        "timeouts": {"startup": 10, "readiness": 10, "teardown": 5},
    }


def make_build_dir_manifest(base, reset_policy="restart"):
    manifest = make_manifest(base, reset_policy=reset_policy)
    manifest["artifact"] = {
        "source": "build_dir",
        "version": "main-dec55ca3",
        "path": os.path.join(base, "dist"),
        "arch": "x86_64",
    }
    manifest["build"] = {
        "commit": "dec55ca3" + "0" * 32,
        "image": "curvine/curvine-tests@sha256:" + "b" * 64,
        "toolchain": "rustc test",
        "dirty": False,
    }
    return manifest


def make_cluster(manifest, names=("fuse", "worker", "master"), state="ready"):
    paths = lifecycle.instance_paths(manifest)
    cluster = lifecycle._new_cluster(manifest, paths)
    cluster["state"] = state
    cluster["processes"] = [
        {"name": name, "pid": 100 + idx, "pgid": 100 + idx, "started_at": "x"}
        for idx, name in enumerate(names)
    ]
    return paths, cluster


class TransitionTest(unittest.TestCase):
    def test_cap_drops_oldest_entries(self):
        manifest = make_manifest(tempfile.mkdtemp())
        paths, cluster = make_cluster(manifest, names=())
        for index in range(lifecycle.STATE_TRANSITION_CAP + 50):
            lifecycle._transition(cluster, "starting", reason=str(index))
        transitions = cluster["transitions"]
        self.assertEqual(len(transitions), lifecycle.STATE_TRANSITION_CAP)
        self.assertEqual(transitions[0]["reason"], "50")
        self.assertEqual(transitions[-1]["reason"], "249")
        self.assertEqual(cluster["state"], "starting")

    def test_ready_and_stopped_timestamps(self):
        manifest = make_manifest(tempfile.mkdtemp())
        _, cluster = make_cluster(manifest, names=(), state="starting")
        lifecycle._transition(cluster, "ready")
        self.assertIsNotNone(cluster["timestamps"]["ready_at"])
        lifecycle._transition(cluster, "stopped")
        self.assertIsNotNone(cluster["timestamps"]["stopped_at"])
        self.assertEqual(cluster["transitions"][-1]["from"], "ready")
        self.assertEqual(cluster["transitions"][-1]["to"], "stopped")

    def test_reason_is_recorded(self):
        manifest = make_manifest(tempfile.mkdtemp())
        _, cluster = make_cluster(manifest, names=(), state="ready")
        lifecycle._transition(cluster, "failed", reason="startup_timeout")
        self.assertEqual(cluster["transitions"][-1]["reason"], "startup_timeout")


class TeardownTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        os.environ["CVDEPLOY_STATE_ROOT"] = self.tmp

    def tearDown(self):
        os.environ.pop("CVDEPLOY_STATE_ROOT", None)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_order_is_fuse_umount_worker_master(self):
        manifest = make_manifest(self.tmp)
        paths, cluster = make_cluster(manifest)
        lifecycle._write_cluster(paths, cluster)
        calls = []

        def stop(pgid, timeout, log, expected_comm=None):
            calls.append(("stop", pgid))
            return True

        def umount(path, timeout, log):
            calls.append(("umount", path))
            return True

        with mock.patch.object(lifecycle, "_stop_group", side_effect=stop), mock.patch.object(
            lifecycle, "_umount", side_effect=umount
        ), mock.patch.object(lifecycle, "_alive", return_value=False):
            cleanup = lifecycle._down_internal(manifest, paths, cluster, lifecycle._Log(), SERVER)

        self.assertEqual(
            calls,
            [
                ("stop", 100),
                ("umount", manifest["instance"]["mount_path"]),
                ("stop", 101),
                ("stop", 102),
            ],
        )
        self.assertEqual(lifecycle.read_cluster(paths)["state"], "stopped")
        self.assertEqual(cleanup["processes_left"], 0)
        self.assertEqual(cleanup["mounts_left"], 0)

    def test_umount_only_when_fuse_is_recorded(self):
        manifest = make_manifest(self.tmp)
        paths, cluster = make_cluster(manifest, names=("worker", "master"))
        lifecycle._write_cluster(paths, cluster)
        with mock.patch.object(lifecycle, "_stop_group", return_value=True), mock.patch.object(
            lifecycle, "_umount", side_effect=AssertionError("must not umount")
        ), mock.patch.object(lifecycle, "_alive", return_value=False):
            lifecycle._down_internal(manifest, paths, cluster, lifecycle._Log(), SERVER)
        self.assertEqual(lifecycle.read_cluster(paths)["state"], "stopped")

    def test_stop_timeout_is_attributed(self):
        manifest = make_manifest(self.tmp)
        paths, cluster = make_cluster(manifest)
        lifecycle._write_cluster(paths, cluster)

        def stop(pgid, timeout, log, expected_comm=None):
            return pgid != 100  # fuse refuses to stop

        with mock.patch.object(lifecycle, "_stop_group", side_effect=stop), mock.patch.object(
            lifecycle, "_umount", return_value=True
        ), mock.patch.object(lifecycle, "_alive", return_value=False):
            lifecycle._down_internal(manifest, paths, cluster, lifecycle._Log(), SERVER)

        recorded = lifecycle.read_cluster(paths)
        self.assertEqual(recorded["state"], "failed")
        self.assertEqual(recorded["failure"]["phase"], "teardown")
        self.assertEqual(recorded["failure"]["reason"], "stop_timeout")

    def test_umount_failure_is_attributed(self):
        manifest = make_manifest(self.tmp)
        paths, cluster = make_cluster(manifest)
        lifecycle._write_cluster(paths, cluster)
        with mock.patch.object(lifecycle, "_stop_group", return_value=True), mock.patch.object(
            lifecycle, "_umount", return_value=False
        ), mock.patch.object(lifecycle, "_alive", return_value=False):
            lifecycle._down_internal(manifest, paths, cluster, lifecycle._Log(), SERVER)
        recorded = lifecycle.read_cluster(paths)
        self.assertEqual(recorded["failure"]["reason"], "umount_failed")

    def test_failed_state_and_attribution_survive_teardown(self):
        manifest = make_manifest(self.tmp)
        paths, cluster = make_cluster(manifest, names=(), state="failed")
        cluster["failure"] = {"phase": "readiness", "reason": "startup_timeout", "message": "x"}
        cluster["phase"] = "readiness"
        lifecycle._write_cluster(paths, cluster)
        transitions = list(cluster["transitions"])

        with mock.patch.object(lifecycle, "_stop_group", return_value=True), mock.patch.object(
            lifecycle, "_umount", return_value=True
        ), mock.patch.object(lifecycle, "_alive", return_value=False):
            lifecycle._down_internal(manifest, paths, cluster, lifecycle._Log(), SERVER)

        recorded = lifecycle.read_cluster(paths)
        self.assertEqual(recorded["state"], "failed")
        self.assertEqual(recorded["failure"], cluster["failure"])
        self.assertEqual(recorded["transitions"], transitions)
        self.assertIsNone(recorded["timestamps"]["stopped_at"])

    def test_stopped_cluster_is_not_retransitioned(self):
        manifest = make_manifest(self.tmp)
        paths, cluster = make_cluster(manifest, names=(), state="stopped")
        lifecycle._write_cluster(paths, cluster)
        transitions = list(cluster["transitions"])

        with mock.patch.object(lifecycle, "_alive", return_value=False):
            lifecycle._down_internal(manifest, paths, cluster, lifecycle._Log(), SERVER)

        self.assertEqual(lifecycle.read_cluster(paths)["transitions"], transitions)

    def test_stop_passes_expected_service_names(self):
        manifest = make_manifest(self.tmp)
        paths, cluster = make_cluster(manifest)
        lifecycle._write_cluster(paths, cluster)
        seen = {}

        def stop(pgid, timeout, log, expected_comm=None):
            seen[pgid] = expected_comm
            return True

        with mock.patch.object(lifecycle, "_stop_group", side_effect=stop), mock.patch.object(
            lifecycle, "_umount", return_value=True
        ), mock.patch.object(lifecycle, "_alive", return_value=False):
            lifecycle._down_internal(manifest, paths, cluster, lifecycle._Log(), SERVER)

        self.assertEqual(
            seen,
            {100: "curvine-fuse", 101: "curvine-server", 102: "curvine-server"},
        )

    def test_unrecorded_mount_is_never_unmounted(self):
        manifest = make_manifest(self.tmp)
        paths = lifecycle.instance_paths(manifest)
        with mock.patch.object(
            lifecycle, "mount_entry", return_value={"fstype": "fuse", "mount_point": "x"}
        ), mock.patch.object(lifecycle, "_umount", side_effect=AssertionError("must not umount")):
            cleanup = lifecycle._down_internal(manifest, paths, None, lifecycle._Log(), SERVER)
        self.assertEqual(cleanup["mounts_left"], 0)
        self.assertEqual(cleanup["processes_left"], 0)

    def test_refuses_to_umount_non_fuse_fstype(self):
        manifest = make_manifest(self.tmp)
        paths = lifecycle.instance_paths(manifest)
        with mock.patch.object(
            lifecycle, "mount_entry", return_value={"fstype": "ext4", "mount_point": "x"}
        ), mock.patch.object(lifecycle.subprocess, "run") as run:
            self.assertFalse(lifecycle._umount("/x", 5, lifecycle._Log()))
        run.assert_not_called()

    def test_unmounts_curvinefs_fstype(self):
        entries = [{"fstype": "fuse.curvinefs", "mount_point": "/x"}, None]
        with mock.patch.object(lifecycle, "mount_entry", side_effect=entries), \
                mock.patch.object(lifecycle.subprocess, "run") as run:
            self.assertTrue(lifecycle._umount("/x", 5, lifecycle._Log()))
        run.assert_called_once_with(
            ["umount", "/x"], check=True, capture_output=True, timeout=5)


class StopGroupTest(unittest.TestCase):
    def _run_named(self, name):
        if name is None:
            return subprocess.Popen(["/bin/sleep", "30"], start_new_session=True)
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        path = os.path.join(tmp, name)
        shutil.copy2("/bin/sleep", path)
        return subprocess.Popen([path, "30"], start_new_session=True)

    def _kill(self, proc):
        if proc.poll() is None:
            proc.kill()
        proc.wait()

    def test_refuses_to_signal_mismatched_comm(self):
        proc = self._run_named(None)
        self.addCleanup(self._kill, proc)
        self.assertFalse(
            lifecycle._stop_group(proc.pid, 1, lifecycle._Log(), "curvine-server")
        )
        self.assertIsNone(proc.poll())

    def test_signals_matching_comm(self):
        proc = self._run_named("curvine-server")
        self.addCleanup(self._kill, proc)
        self.assertTrue(
            lifecycle._stop_group(proc.pid, 5, lifecycle._Log(), "curvine-server")
        )
        self.assertIsNotNone(proc.poll())

    def test_absent_group_is_not_an_error(self):
        proc = self._run_named(None)
        pid = proc.pid
        self._kill(proc)
        self.assertTrue(
            lifecycle._stop_group(pid, 1, lifecycle._Log(), "curvine-server")
        )


class ResetPolicyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        os.environ["CVDEPLOY_STATE_ROOT"] = self.tmp

    def tearDown(self):
        os.environ.pop("CVDEPLOY_STATE_ROOT", None)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_reuse_with_changed_manifest_fails_preflight(self):
        manifest = make_manifest(self.tmp, reset_policy="reuse")
        paths, cluster = make_cluster(manifest, names=())
        cluster["artifact"] = {"version": "0.6.0-alpha", "sha256": "b" * 64, "build_version": ""}
        lifecycle._write_cluster(paths, cluster)

        with self.assertRaises(lifecycle.DeployFailure) as caught:
            lifecycle.up(manifest, {"master_rpc": 18995, "worker_rpc": 18997,
                                    "master_web": 19001}, lifecycle._Log(), topology=SERVER)
        self.assertEqual(caught.exception.phase, "preflight")
        self.assertEqual(caught.exception.reason, "state_conflict")
        recorded = lifecycle.read_cluster(paths)
        self.assertEqual(recorded["state"], "failed")
        self.assertEqual(recorded["failure"]["reason"], "state_conflict")

    def test_reuse_rejects_new_commit_for_same_version(self):
        manifest = make_build_dir_manifest(self.tmp, reset_policy="reuse")
        paths, cluster = make_cluster(manifest, names=())
        cluster["artifact"]["build"]["commit"] = "a" * 40
        lifecycle._write_cluster(paths, cluster)

        with self.assertRaises(lifecycle.DeployFailure) as caught:
            lifecycle.up(
                manifest,
                {"master_rpc": 18995, "worker_rpc": 18997, "master_web": 19001},
                lifecycle._Log(),
                topology=SERVER,
            )
        self.assertEqual(caught.exception.phase, "preflight")
        self.assertEqual(caught.exception.reason, "state_conflict")

    def test_reuse_ready_cluster_is_left_untouched(self):
        manifest = make_manifest(self.tmp, reset_policy="reuse")
        paths, cluster = make_cluster(manifest)
        lifecycle._write_cluster(paths, cluster)
        with open(paths["cluster"], "rb") as handle:
            before = handle.read()

        stages = {}
        with mock.patch.object(lifecycle, "_alive", return_value=True), mock.patch.object(
            lifecycle, "_connect", return_value=True
        ):
            returned = lifecycle.up(
                manifest,
                {"master_rpc": 18995, "worker_rpc": 18997, "master_web": 19001},
                lifecycle._Log(),
                stages,
                SERVER,
            )

        self.assertEqual(returned["state"], "ready")
        with open(paths["cluster"], "rb") as handle:
            self.assertEqual(handle.read(), before)
        self.assertEqual(
            {name: stage["status"] for name, stage in stages.items()},
            {"preflight": "passed", "artifact": "passed", "deploy": "passed", "readiness": "passed"},
        )


class CleanTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        os.environ["CVDEPLOY_STATE_ROOT"] = self.tmp

    def tearDown(self):
        os.environ.pop("CVDEPLOY_STATE_ROOT", None)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_clean_removes_work_dir(self):
        manifest = make_manifest(self.tmp)
        paths, cluster = make_cluster(manifest, names=(), state="stopped")
        os.makedirs(paths["work_dir"], exist_ok=True)
        lifecycle._write_cluster(paths, cluster)
        with mock.patch.object(lifecycle, "_alive", return_value=False):
            cleanup = lifecycle.clean(manifest, lifecycle._Log(), SERVER)
        self.assertTrue(cleanup["state_removed"])
        self.assertFalse(os.path.exists(paths["work_dir"]))

    def test_clean_refuses_work_dir_outside_state_root(self):
        os.environ["CVDEPLOY_STATE_ROOT"] = os.path.join(self.tmp, "state")
        manifest = make_manifest(os.path.join(self.tmp, "outside"))
        paths, cluster = make_cluster(manifest, names=(), state="stopped")
        os.makedirs(paths["work_dir"], exist_ok=True)
        lifecycle._write_cluster(paths, cluster)
        with mock.patch.object(lifecycle, "_alive", return_value=False):
            with self.assertRaises(lifecycle.DeployFailure) as caught:
                lifecycle.clean(manifest, lifecycle._Log(), SERVER)
        self.assertEqual(caught.exception.reason, "cleanup_incomplete")
        self.assertTrue(os.path.exists(paths["work_dir"]))


class StatusTest(unittest.TestCase):
    def test_status_never_rewrites_cluster_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest = make_manifest(tmp)
            paths, cluster = make_cluster(manifest, names=())
            lifecycle._write_cluster(paths, cluster)
            with open(paths["cluster"], "rb") as handle:
                before = handle.read()
            with mock.patch.object(lifecycle, "_connect", return_value=False), mock.patch.object(
                lifecycle, "mount_entry", return_value=None
            ), mock.patch.object(lifecycle, "_alive", return_value=False):
                result = lifecycle.status(
                    manifest,
                    {"master_rpc": 18995, "worker_rpc": 18997, "master_web": 19001},
                    SERVER,
                )
            with open(paths["cluster"], "rb") as handle:
                self.assertEqual(handle.read(), before)
            self.assertFalse(result["observed"]["mount"])
            self.assertEqual(result["recorded"]["state"], "ready")


class PortProbeTest(unittest.TestCase):
    def test_listening_port_is_busy(self):
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            port = listener.getsockname()[1]
            self.assertFalse(lifecycle._port_free(port))
        finally:
            listener.close()

    def test_time_wait_port_is_free(self):
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        # curvine (tokio) listens with SO_REUSEADDR; accepted sockets inherit
        # it, and only then may a probe socket with reuse bind to TIME_WAIT.
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        client = socket.create_connection(("127.0.0.1", port))
        accepted, _ = listener.accept()
        # The server side closes first, so the port stays in TIME_WAIT.
        accepted.close()
        client.close()
        listener.close()
        # Wait out the FIN_WAIT_2 -> TIME_WAIT transition; TIME_WAIT itself
        # lasts ~60s, far longer than this poll window.
        deadline = time.time() + 2.0
        while time.time() < deadline and not lifecycle._port_free(port):
            time.sleep(0.05)
        self.assertTrue(lifecycle._port_free(port))


class HostDistroTest(unittest.TestCase):
    def _check(self, os_id, version):
        manifest = {"fuse": {"enabled": True}, "instance": {}}
        with mock.patch.object(
            lifecycle, "_os_release", return_value={"ID": os_id, "VERSION_ID": version}
        ):
            return lifecycle.host_checks(manifest, {}, SERVER)

    def test_unknown_distribution_is_rejected(self):
        ok, reason, message = self._check("centos", "7")
        self.assertFalse(ok)
        self.assertEqual(reason, "host_unsupported")
        self.assertIn("ubuntu>=22.04 or rocky>=9", message)

    def test_old_rocky_is_rejected(self):
        ok, reason, message = self._check("rocky", "8.10")
        self.assertFalse(ok)
        self.assertEqual(reason, "host_unsupported")
        self.assertIn("rocky 8.10 < 9.0", message)


if __name__ == "__main__":
    unittest.main()
