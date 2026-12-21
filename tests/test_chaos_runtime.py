import contextlib
import http.client
import importlib.util
import io
import json
import os
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from cvdeploy import lifecycle, manifest as manifest_mod  # noqa: E402
from lanes import chaos_runner  # noqa: E402
from tools.chaos import control  # noqa: E402

FUSE_SCRIPT = ROOT / "lanes" / "chaos_fuse_op.py"
TOKEN = "T" * 64


def payload(seed, size):
    import hashlib
    block = hashlib.sha256(str(seed).encode()).digest()
    return (block * ((size + len(block) - 1) // len(block)))[:size]


def manifest_data(work, fault=True, **fault_overrides):
    data = {
        "schema_version": 1,
        "instance": {
            "id": "p1-chaos",
            "work_dir": str(work),
            "mount_path": os.path.join(str(work), "mnt"),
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
            "meta": os.path.join(str(work), "meta"),
            "journal": os.path.join(str(work), "journal"),
            "worker_data": [os.path.join(str(work), "data")],
            "logs": os.path.join(str(work), "logs"),
        },
        "fuse": {"enabled": True, "mount_options": []},
        "timeouts": {"startup": 180, "readiness": 120, "teardown": 60},
    }
    if fault:
        cfg = {
            "enabled": True,
            "auth_token_env": "CURVINE_FAULT_TOKEN",
            "token_file": "/runs/work/chaos-token",
            "control_port": 19010,
        }
        cfg.update(fault_overrides)
        data["fault_injection"] = cfg
    return data


def write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return path


class FuseOpScriptTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def run_op(self, *args):
        proc = subprocess.run(
            [sys.executable, str(FUSE_SCRIPT)] + list(args),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout.strip().splitlines()[-1])

    def test_payload_is_deterministic_and_block_aligned(self):
        a = payload(7, 32768)
        b = payload(7, 32768)
        self.assertEqual(a, b)
        import hashlib
        block = hashlib.sha256(b"7").digest()
        self.assertEqual(a[:32], block)
        self.assertEqual(a[32:64], block)
        self.assertEqual(len(payload(7, 100)), 100)

    def test_directory_lifecycle_and_errors(self):
        d = self.root / "dir"
        res = self.run_op("--op", "mkdir", "--path", str(d))
        self.assertTrue(res["ok"])
        self.assertEqual(res["op"], "mkdir")
        self.assertIsInstance(res["elapsed_ms"], int)
        again = self.run_op("--op", "mkdir", "--path", str(d))
        self.assertFalse(again["ok"])
        self.assertEqual(again["errno"], 17)
        self.assertIn("FileExistsError", again["error"])
        stat = self.run_op("--op", "stat", "--path", str(d))
        self.assertTrue(stat["ok"])
        self.assertTrue(stat["is_dir"])
        removed = self.run_op("--op", "remove", "--path", str(d))
        self.assertTrue(removed["ok"])
        self.assertFalse(d.exists())
        missing = self.run_op("--op", "stat", "--path", str(d))
        self.assertFalse(missing["ok"])
        self.assertEqual(missing["errno"], 2)
        remove_missing = self.run_op("--op", "remove", "--path", str(d))
        self.assertFalse(remove_missing["ok"])
        self.assertEqual(remove_missing["errno"], 2)

    def test_write_read_remove_roundtrip(self):
        d = self.root / "data"
        d.mkdir()
        f = d / "file.bin"
        data = payload(3, 65536)
        import hashlib
        digest = hashlib.sha256(data).hexdigest()
        wrote = self.run_op("--op", "write", "--path", str(f),
                            "--seed", "3", "--size", "65536")
        self.assertTrue(wrote["ok"])
        self.assertEqual(wrote["sha256"], digest)
        self.assertEqual(wrote["size"], 65536)
        self.assertEqual(stat.S_IMODE(f.stat().st_mode), 0o600)
        self.assertEqual(f.read_bytes(), data)
        read = self.run_op("--op", "read", "--path", str(f))
        self.assertTrue(read["ok"])
        self.assertEqual(read["sha256"], digest)
        self.assertEqual(read["size"], 65536)
        stat_res = self.run_op("--op", "stat", "--path", str(f))
        self.assertTrue(stat_res["ok"])
        self.assertFalse(stat_res["is_dir"])
        self.assertEqual(stat_res["size"], 65536)
        self.assertTrue(self.run_op("--op", "remove", "--path", str(f))["ok"])
        self.assertFalse(f.exists())
        missing = self.run_op("--op", "read", "--path", str(f))
        self.assertFalse(missing["ok"])
        self.assertEqual(missing["errno"], 2)
        self.assertIn("FileNotFoundError", missing["error"])

    def test_write_into_missing_parent_reports_enoent(self):
        res = self.run_op("--op", "write", "--path",
                          str(self.root / "absent" / "x"), "--seed", "1",
                          "--size", "10")
        self.assertFalse(res["ok"])
        self.assertEqual(res["errno"], 2)

    def test_invalid_usage_exits_nonzero(self):
        proc = subprocess.run([sys.executable, str(FUSE_SCRIPT), "--op", "bogus"],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.assertNotEqual(proc.returncode, 0)


def small_manifest(work):
    data = manifest_data(work)
    data["fault_injection"]["token_file"] = "/runs/work/chaos-token"
    data["fault_injection"]["control_port"] = 19010
    return data


class ControlControllerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.work = self.root / "work"
        for name in ("meta", "journal", "data", "logs"):
            (self.work / name).mkdir(parents=True)
        self.manifest_path = write_json(self.root / "manifest.json",
                                        small_manifest(self.work))
        self.log_path = self.root / "logs" / "control.log"
        self.topology = {
            "role": "server", "master_host": "192.0.2.10",
            "worker_host": "192.0.2.10", "client_host": "192.0.2.11",
        }

    def make_controller(self, port=19010, topology=None, manifest_path=None):
        with mock.patch.object(lifecycle, "_fault_token", return_value=TOKEN):
            return control.Controller(
                str(manifest_path or self.manifest_path), port,
                str(self.log_path), topology or self.topology)

    def test_controller_validation_errors(self):
        with mock.patch.object(lifecycle, "_fault_token", return_value=TOKEN):
            for port in (1023, 65536, True, "19010", 19010.0):
                with self.assertRaises(control.ActionError) as raised:
                    control.Controller(str(self.manifest_path), port,
                                       str(self.log_path), self.topology)
                self.assertEqual(raised.exception.status, 400)
            bad_manifest = write_json(self.root / "bad.json", {"x": 1})
            with self.assertRaises(control.ActionError) as raised:
                control.Controller(str(bad_manifest), 19010,
                                   str(self.log_path), self.topology)
            self.assertEqual(raised.exception.status, 400)
            with self.assertRaises(control.ActionError) as raised:
                control.Controller(str(self.manifest_path), 19010,
                                   str(self.log_path), dict(self.topology, role="client"))
            self.assertEqual(raised.exception.status, 400)
            with self.assertRaises(control.ActionError) as raised:
                control.Controller(str(self.manifest_path), 19010,
                                   str(self.log_path),
                                   {"role": "server", "master_host": "a b",
                                    "worker_host": "a b", "client_host": "c"})
            self.assertEqual(raised.exception.status, 400)
            disabled_path = write_json(self.root / "disabled.json",
                                       manifest_data(self.work, fault=False))
            with self.assertRaises(control.ActionError) as raised:
                control.Controller(str(disabled_path), 19010,
                                   str(self.log_path), self.topology)
            self.assertEqual(raised.exception.status, 400)
            mismatch = write_json(self.root / "mismatch.json",
                                  small_manifest(self.work))
            with self.assertRaises(control.ActionError) as raised:
                control.Controller(str(mismatch), 19011,
                                   str(self.log_path), self.topology)
            self.assertEqual(raised.exception.status, 400)
        for error in (ValueError("bad token"),):
            with mock.patch.object(lifecycle, "_fault_token", side_effect=error):
                with self.assertRaises(control.ActionError) as raised:
                    control.Controller(str(self.manifest_path), 19010,
                                       str(self.log_path), self.topology)
                self.assertEqual(raised.exception.status, 400)
        with mock.patch.object(lifecycle, "_fault_token", return_value=""):
            with self.assertRaises(control.ActionError) as raised:
                control.Controller(str(self.manifest_path), 19010,
                                   str(self.log_path), self.topology)
            self.assertEqual(raised.exception.status, 400)

    def test_controller_defaults_and_paths(self):
        controller = self.make_controller()
        self.assertEqual(controller.token, TOKEN)
        self.assertEqual(controller.port, 19010)
        self.assertEqual(controller.events_path,
                         str(self.log_path.parent / "chaos-events.jsonl"))
        custom = self.root / "events" / "e.jsonl"
        with mock.patch.object(lifecycle, "_fault_token", return_value=TOKEN):
            controller = control.Controller(
                str(self.manifest_path), 19010, str(self.log_path),
                self.topology, events_path=str(custom))
        self.assertEqual(controller.events_path, str(custom))
        self.assertEqual(controller.work_dir, os.path.realpath(self.work))

    def test_log_and_event_append_and_swallow_io_errors(self):
        controller = self.make_controller()
        controller.log("hello world")
        controller.event({"action": "audit", "ok": True})
        log_text = self.log_path.read_text()
        self.assertRegex(log_text, r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z hello world\n$")
        lines = Path(controller.events_path).read_text().splitlines()
        self.assertEqual(len(lines), 1)
        entry = json.loads(lines[0])
        self.assertEqual(entry["action"], "audit")
        self.assertTrue(entry["ok"])
        self.assertRegex(entry["at"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
        bad = self.make_controller()
        bad.log_path = str(self.root)
        bad.events_path = str(self.root)
        bad.log("ignored")
        bad.event({"x": 1})

    def test_cluster_absent_and_present(self):
        controller = self.make_controller()
        with mock.patch.object(lifecycle, "read_cluster", return_value=None):
            with self.assertRaises(control.ActionError) as raised:
                controller.cluster()
            self.assertEqual(raised.exception.status, 409)
        data = {"state": "ready", "processes": []}
        with mock.patch.object(lifecycle, "read_cluster", return_value=data):
            self.assertIs(controller.cluster(), data)

    def test_crash_markers_tail_and_cap(self):
        controller = self.make_controller()
        logs = self.work / "logs"
        marker = "[curvine-fault] crash action executed for rule "
        master = logs / "master.out"
        master.write_text("\n".join(
            ["x" * 100] * 10 + ["%sr%d" % (marker, i) for i in range(7)] + ["tail"]),
            encoding="utf-8")
        (logs / "worker.out").write_text("nothing\n", encoding="utf-8")
        markers = controller.crash_markers()
        self.assertEqual(len(markers["master"]), 5)
        self.assertEqual(markers["master"][0], marker + "r2")
        self.assertEqual(markers["master"][-1], marker + "r6")
        self.assertEqual(markers["worker"], [])
        # A marker beyond the last 256 KiB is ignored.
        big = logs / "master.out"
        big.write_text(marker + "old\n" + "y" * (300 * 1024) + "\n",
                       encoding="utf-8")
        self.assertEqual(controller.crash_markers()["master"], [])
        big.unlink()
        self.assertEqual(controller.crash_markers()["master"], [])

    def test_audit_reports_processes_endpoints_disk_and_fill(self):
        controller = self.make_controller()
        cluster = {"state": "ready", "processes": [
            {"name": "master", "pid": 100, "pgid": 100},
            {"name": "worker", "pid": 101, "pgid": 101},
            {"name": "bad", "pid": "x", "pgid": None},
        ]}
        states = {100: "S", 101: "Z"}

        class FakeSock:
            def __init__(self):
                self.closed = False

            def settimeout(self, value):
                pass

            def connect(self, address):
                if address[1] == 18997:
                    raise OSError("refused")

            def close(self):
                self.closed = True

        sock = FakeSock()
        with mock.patch.object(lifecycle, "read_cluster", return_value=cluster), \
                mock.patch.object(control, "_proc_state",
                                  side_effect=lambda pid: states.get(pid, "")), \
                mock.patch.object(control, "_proc_comm",
                                  side_effect=lambda pid: "curvine-server"), \
                mock.patch.object(control.socket, "socket", return_value=sock), \
                mock.patch.object(control, "_read_uptime", return_value=123.5), \
                mock.patch.object(control, "_read_loadavg", return_value=[0.1, 0.2, 0.3]), \
                mock.patch.object(control, "_boot_id", return_value="boot-a"), \
                mock.patch.object(control, "_read_meminfo",
                                  return_value={"MemTotal": 100}), \
                mock.patch.object(control, "shutil") as shutil_mock:
            shutil_mock.disk_usage.return_value = SimpleNamespace(
                total=100, used=40, free=60)
            audit = controller.audit()
        self.assertTrue(audit["ok"])
        self.assertEqual(audit["hostname"], socket.gethostname())
        self.assertEqual(audit["boot_id"], "boot-a")
        self.assertEqual(audit["uptime_seconds"], 123.5)
        self.assertEqual(audit["loadavg"], [0.1, 0.2, 0.3])
        self.assertEqual(audit["meminfo_kb"], {"MemTotal": 100})
        self.assertEqual(audit["cluster_state"], "ready")
        procs = {item["name"]: item for item in audit["processes"]}
        self.assertTrue(procs["master"]["alive"])
        self.assertFalse(procs["worker"]["alive"])
        self.assertEqual(procs["master"]["comm"], "curvine-server")
        self.assertFalse(procs["bad"]["alive"])
        self.assertEqual(audit["endpoints"]["master_rpc"],
                         {"host": "192.0.2.10", "port": 18995, "reachable": True})
        self.assertEqual(audit["endpoints"]["worker_rpc"],
                         {"host": "192.0.2.10", "port": 18997, "reachable": False})
        self.assertEqual(audit["endpoints"]["master_web"]["port"], 19001)
        self.assertEqual(set(audit["disk"]), {"work", "meta", "journal",
                                              "worker_data", "logs"})
        self.assertEqual(audit["disk"]["work"]["free"], 60)
        self.assertEqual(audit["fill"], [])
        self.assertEqual(audit["crash_markers"], {"master": [], "worker": []})
        with mock.patch.object(lifecycle, "read_cluster", return_value=None), \
                mock.patch.object(control, "shutil"):
            audit = controller.audit()
        self.assertIsNone(audit["cluster_state"])
        self.assertEqual(audit["processes"], [])

    def test_target_process_normalizes_and_rejects(self):
        controller = self.make_controller()
        original = {"name": "master", "pid": 100}
        with mock.patch.object(lifecycle, "read_cluster",
                               return_value={"processes": [original]}):
            result = controller.target_process("master")
        self.assertEqual(result, {"name": "master", "pid": 100, "pgid": 100})
        self.assertNotIn("pgid", original)
        with mock.patch.object(lifecycle, "read_cluster",
                               return_value={"processes": [
                                   {"name": "worker", "pid": 5, "pgid": 9}]}):
            self.assertEqual(controller.target_process("worker")["pgid"], 9)
        for target in (None, "fuse", 1):
            with self.assertRaises(control.ActionError) as raised:
                controller.target_process(target)
            self.assertEqual(raised.exception.status, 400)
        bad_records = [
            {"processes": []},
            {"processes": [{"name": "master", "pid": "100"}]},
            {"processes": [{"name": "master", "pid": 1, "pgid": 2}]},
            {"processes": [{"name": "master", "pid": 100, "pgid": -1}]},
            {"processes": [{"name": "master", "pid": -1, "pgid": 2}]},
        ]
        for cluster in bad_records:
            with mock.patch.object(lifecycle, "read_cluster", return_value=cluster):
                with self.assertRaises(control.ActionError) as raised:
                    controller.target_process("master")
                self.assertEqual(raised.exception.status, 409)
        with mock.patch.object(lifecycle, "read_cluster", return_value=None):
            with self.assertRaises(control.ActionError) as raised:
                controller.target_process("master")
            self.assertEqual(raised.exception.status, 409)

    def test_signal_target_real_child_pause_resume_kill(self):
        controller = self.make_controller()
        child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            start_new_session=True)
        self.addCleanup(self._reap, child)
        pgid = os.getpgid(child.pid)
        proc = {"name": "master", "pid": child.pid, "pgid": pgid}
        with mock.patch.object(controller, "target_process", return_value=proc):
            paused = controller.signal_target("master", "SIGSTOP")
            self.assertTrue(paused["ok"])
            self.assertEqual(paused["signal"], "SIGSTOP")
            self.assertEqual(paused["pid"], child.pid)
            self.assertIn(paused["state"], ("T", "t"))
            self.assertTrue(paused["alive"])
            resumed = controller.signal_target("master", "SIGCONT")
            self.assertEqual(resumed["signal"], "SIGCONT")
            self.assertNotIn(resumed["state"], ("T", "t"))
            self.assertTrue(resumed["alive"])
            killed = controller.signal_target("master", "SIGKILL")
            self.assertEqual(killed["signal"], "SIGKILL")
            child.wait(timeout=5)
            self.assertEqual(child.returncode, -signal.SIGKILL)
            with self.assertRaises(control.ActionError) as raised:
                controller.target_process("master") if False else \
                    controller.signal_target("master", "BOGUS")
            self.assertEqual(raised.exception.status, 400)

    def _reap(self, child):
        if child.poll() is None:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except OSError:
                pass
            child.wait(timeout=5)

    def test_signal_target_error_mapping(self):
        controller = self.make_controller()
        proc = {"name": "master", "pid": 100, "pgid": 100}
        with mock.patch.object(controller, "target_process", return_value=proc):
            for exc, message in ((ProcessLookupError(), "already gone"),
                                 (PermissionError("denied"), "cannot signal")):
                with mock.patch.object(control.os, "killpg", side_effect=exc):
                    with self.assertRaises(control.ActionError) as raised:
                        controller.signal_target("master", "SIGKILL")
                    self.assertEqual(raised.exception.status, 409)
                    self.assertIn(message, raised.exception.message)
            with self.assertRaises(control.ActionError) as raised:
                controller.signal_target("master", "SIGBOGUS")
            self.assertEqual(raised.exception.status, 400)

    def test_restart_validation_and_delegation(self):
        controller = self.make_controller()
        for target, env in (("fuse", None), (None, None), ("master", "x"),
                            ("master", {"BAD": "1"}),
                            ("master", {"CURVINE_FAULT_CRASH_POINT": True}),
                            ("master", dict(("K%d" % i, "v") for i in range(9)))):
            with self.assertRaises(control.ActionError) as raised:
                controller.restart(target, env)
            self.assertEqual(raised.exception.status, 400)
        result = {"old_pid": 10, "process": {"pid": 20}}
        with mock.patch.object(lifecycle, "restart_service",
                               return_value=result) as restart:
            out = controller.restart(
                "worker", {"CURVINE_FAULT_CRASH_HITS": 2,
                           "CURVINE_FAULT_CRASH_POINT": "p"})
        self.assertEqual(out, {"ok": True, "target": "worker", "old_pid": 10,
                               "process": {"pid": 20},
                               "env_keys": ["CURVINE_FAULT_CRASH_HITS",
                                            "CURVINE_FAULT_CRASH_POINT"]})
        args, kwargs = restart.call_args
        self.assertEqual(args[:3], (controller.manifest, controller.ports, "worker"))
        self.assertEqual(kwargs["extra_env"]["CURVINE_FAULT_CRASH_HITS"], 2)
        self.assertEqual(kwargs["topology"], controller.topology)
        with mock.patch.object(lifecycle, "restart_service",
                               side_effect=lifecycle.DeployFailure(
                                   "ready", "recovery_failed", "boom")):
            with self.assertRaises(control.ActionError) as raised:
                controller.restart("master", None)
        self.assertEqual(raised.exception.status, 409)
        self.assertIn("ready/recovery_failed: boom", raised.exception.message)

    def test_dataset_dir_and_fill_lifecycle(self):
        controller = self.make_controller()
        self.assertEqual(controller._dataset_dir("worker_data"),
                         os.path.realpath(self.work / "data"))
        for target in ("bad", None, 1):
            with self.assertRaises(control.ActionError) as raised:
                controller._dataset_dir(target)
            self.assertEqual(raised.exception.status, 400)
        for target, setup in (
                ("meta", lambda m: m["dirs"].__setitem__("meta", "/tmp/elsewhere")),
                ("meta", lambda m: m["dirs"].__setitem__("meta", str(self.work))),
                ("meta", lambda m: m["dirs"].__setitem__("meta", str(self.root / "missing")))):
            saved = json.loads(json.dumps(controller.manifest))
            setup(controller.manifest)
            with self.assertRaises(control.ActionError) as raised:
                controller._dataset_dir(target)
            self.assertEqual(raised.exception.status, 409)
            controller.manifest = saved
        for target in ("meta", "journal"):
            self.assertEqual(controller.fill_files(), [])
        path = controller._fill_path("worker_data")
        res = controller.fill("worker_data", 1)
        self.assertTrue(res["ok"])
        self.assertEqual(res["bytes"], 1024 * 1024)
        self.assertEqual(res["path"], path)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        self.assertEqual(os.path.getsize(path), 1024 * 1024)
        self.assertEqual(Path(path).read_bytes()[:1024], b"\0" * 1024)
        files = controller.fill_files()
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0]["target"], "worker_data")
        self.assertEqual(files[0]["size"], 1024 * 1024)
        cleaned = controller.clean_fill("worker_data")
        self.assertTrue(cleaned["ok"])
        self.assertEqual(len(cleaned["removed"]), 1)
        self.assertFalse(os.path.exists(path))
        again = controller.clean_fill("worker_data")
        self.assertEqual(again["removed"], [])
        controller.fill("meta", 1)
        controller.fill("journal", 1)
        cleaned = controller.clean_fill(None)
        self.assertEqual(len(cleaned["removed"]), 2)

    def test_fill_rejects_bad_inputs_symlinks_low_disk_and_write_errors(self):
        controller = self.make_controller()
        for size in (0, -1, 2049, True, "1", 1.0):
            with self.assertRaises(control.ActionError) as raised:
                controller.fill("worker_data", size)
            self.assertEqual(raised.exception.status, 400)
        with self.assertRaises(control.ActionError) as raised:
            controller.fill("bad", 1)
        self.assertEqual(raised.exception.status, 400)
        path = Path(controller._fill_path("worker_data"))
        os.symlink("/tmp/elsewhere", path)
        with self.assertRaises(control.ActionError) as raised:
            controller.fill("worker_data", 1)
        self.assertEqual(raised.exception.status, 409)
        with self.assertRaises(control.ActionError) as raised:
            controller.clean_fill("worker_data")
        self.assertEqual(raised.exception.status, 409)
        os.unlink(path)
        usage = SimpleNamespace(total=10, used=8,
                                free=1024 * 1024 + control.RESERVED_FREE_BYTES - 1)
        with mock.patch.object(control.shutil, "disk_usage", return_value=usage):
            with self.assertRaises(control.ActionError) as raised:
                controller.fill("worker_data", 1)
            self.assertEqual(raised.exception.status, 409)
            self.assertIn("insufficient free space", raised.exception.message)
        with mock.patch.object(control.os, "open", side_effect=OSError("no write")):
            with self.assertRaises(control.ActionError) as raised:
                controller.fill("worker_data", 1)
            self.assertEqual(raised.exception.status, 409)
            self.assertIn("cannot fill", raised.exception.message)
        with self.assertRaises(control.ActionError) as raised:
            controller.clean_fill("bad")
        self.assertEqual(raised.exception.status, 400)

    def _dispatch_controller(self):
        controller = object.__new__(control.Controller)
        controller.event = mock.Mock()
        controller.audit = mock.Mock(return_value={"ok": True, "kind": "audit"})
        controller.signal_target = mock.Mock(return_value={"ok": True, "sig": "x"})
        controller.restart = mock.Mock(return_value={"ok": True, "kind": "restart"})
        controller.fill = mock.Mock(return_value={"ok": True, "kind": "fill"})
        controller.clean_fill = mock.Mock(return_value={"ok": True, "kind": "clean"})
        return controller

    def test_handle_action_dispatch(self):
        controller = self._dispatch_controller()
        self.assertEqual(controller.handle_action({"action": "status"})["kind"], "audit")
        self.assertEqual(controller.handle_action({"action": "audit"})["kind"], "audit")
        controller.handle_action({"action": "kill", "target": "master"})
        controller.signal_target.assert_called_with("master", "SIGKILL")
        controller.handle_action({"action": "signal", "target": "worker"})
        controller.signal_target.assert_called_with("worker", "SIGTERM")
        controller.handle_action({"action": "signal", "target": "worker",
                                  "signal": "SIGCONT"})
        controller.signal_target.assert_called_with("worker", "SIGCONT")
        controller.handle_action({"action": "pause", "target": "master"})
        controller.signal_target.assert_called_with("master", "SIGSTOP")
        controller.handle_action({"action": "resume", "target": "master"})
        controller.signal_target.assert_called_with("master", "SIGCONT")
        controller.handle_action({"action": "restart", "target": "master",
                                  "env": {"CURVINE_FAULT_CRASH_AFTER": "1"}})
        controller.restart.assert_called_with(
            "master", {"CURVINE_FAULT_CRASH_AFTER": "1"})
        controller.handle_action({"action": "fill", "target": "worker_data",
                                  "size_mb": 4})
        controller.fill.assert_called_with("worker_data", 4)
        controller.handle_action({"action": "clean_fill", "target": "meta"})
        controller.clean_fill.assert_called_with("meta")
        controller.handle_action({"action": "clean_fill"})
        controller.clean_fill.assert_called_with(None)
        self.assertEqual(controller.event.call_count, 11)
        for bad in (None, [], "x", {"action": "bogus"}, {"action": "kill",
                                                          "target": "master",
                                                          "signal": 5}):
            with self.assertRaises(control.ActionError) as raised:
                controller.handle_action(bad)
            self.assertEqual(raised.exception.status, 400)

    def test_small_helpers(self):
        with mock.patch("builtins.open", mock.mock_open(
                read_data="MemTotal:       1000 kB\nMemFree: 5\nMemAvailable: 400 kB\n"
                          "SwapTotal: 1 kB\nSwapFree: 0 kB\n")):
            self.assertEqual(control._read_meminfo(),
                             {"MemTotal": 1000, "MemAvailable": 400,
                              "SwapTotal": 1, "SwapFree": 0})
        with mock.patch("builtins.open", mock.mock_open(read_data="123.5 4.0\n")):
            self.assertEqual(control._read_uptime(), 123.5)
        with mock.patch("builtins.open", mock.mock_open(read_data="0.5 1.5 2.5 1/1\n")):
            self.assertEqual(control._read_loadavg(), [0.5, 1.5, 2.5])
        with mock.patch("builtins.open", mock.mock_open(read_data=" boot-1 \n")):
            self.assertEqual(control._boot_id(), "boot-1")
        with mock.patch("builtins.open", side_effect=OSError("no")):
            self.assertEqual(control._read_meminfo(), {})
            self.assertIsNone(control._read_uptime())
            self.assertIsNone(control._read_loadavg())
            self.assertIsNone(control._boot_id())
        with mock.patch("builtins.open", mock.mock_open(
                read_data="123 (curvine) S 1 2 3\n")):
            self.assertEqual(control._proc_state(123), "S")
            with mock.patch("builtins.open", mock.mock_open(read_data="curvine-fuse\n")):
                self.assertEqual(control._proc_comm(123), "curvine-fuse")
        self.assertTrue(control._disk(str(self.work))["free"] > 0)
        self.assertIsNone(control._disk(str(self.root / "missing")))
        self.assertRegex(control.now_iso(), r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


class ControlHttpTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.controller = SimpleNamespace(
            token=TOKEN,
            log=mock.Mock(),
            event=mock.Mock(),
            audit=mock.Mock(return_value={"ok": True, "cluster_state": "ready"}),
            handle_action=mock.Mock(return_value={"ok": True, "result": 1}),
        )
        handler = control.make_handler(self.controller)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       kwargs={"poll_interval": 0.02}, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop)

    def _stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)

    def request(self, method, path, body=None, token=TOKEN, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            hdrs = {"Connection": "close"}
            hdrs.update(headers or {})
            if token is not None:
                hdrs["Authorization"] = "Bearer " + token
            if body is not None:
                raw = body if isinstance(body, bytes) else json.dumps(body).encode()
                conn.request(method, path, body=raw, headers=hdrs)
            else:
                conn.request(method, path, headers=hdrs)
            response = conn.getresponse()
            data = response.read()
            return response.status, dict(response.getheaders()), data
        finally:
            conn.close()

    def test_health_and_auth(self):
        for token in (None, "wrong", TOKEN[:-1]):
            status, headers, data = self.request("GET", "/health", token=token)
            self.assertEqual(status, 401)
            self.assertEqual(json.loads(data), {"ok": False, "error": "unauthorized"})
            self.assertEqual(headers.get("Cache-Control"), "no-store")
        for token in (TOKEN, " " + TOKEN, TOKEN + " "):
            status, headers, data = self.request("GET", "/health", token=token)
            self.assertEqual(status, 200)
            payload = json.loads(data)
            self.assertEqual(payload["ok"], True)
            self.assertEqual(payload["service"], "chaos-control")
            self.assertIsInstance(payload["server_time"], float)
            self.assertEqual(headers.get("Content-Type"), "application/json")
            self.assertEqual(headers.get("Cache-Control"), "no-store")
            self.assertTrue(headers.get("Server", "").startswith("cvtest-chaos"))
        self.assertNotIn(TOKEN.encode(), data)

    def test_get_routes(self):
        for route in ("/status", "/audit"):
            status, _headers, data = self.request("GET", route + "?x=1")
            self.assertEqual(status, 200)
            payload = json.loads(data)
            self.assertEqual(payload["service"], "chaos-control")
            self.assertTrue(payload["ok"])
        self.controller.log.assert_any_call("http GET /status")
        self.controller.log.assert_any_call("http GET /audit")
        status, _headers, data = self.request("GET", "/unknown")
        self.assertEqual(status, 404)
        self.assertEqual(json.loads(data), {"ok": False, "error": "not found"})

    def test_audit_errors_are_mapped_and_sanitized(self):
        self.controller.audit.side_effect = control.ActionError(409, "cluster gone")
        status, _headers, data = self.request("GET", "/status")
        self.assertEqual(status, 409)
        self.assertEqual(json.loads(data), {"ok": False, "error": "cluster gone"})
        self.controller.event.assert_called_with(
            {"action": "audit", "ok": False, "error": "cluster gone"})
        self.controller.audit.side_effect = RuntimeError("secret " + TOKEN)
        status, _headers, data = self.request("GET", "/audit")
        self.assertEqual(status, 500)
        self.assertEqual(json.loads(data), {"ok": False, "error": "internal error"})
        self.assertNotIn(TOKEN.encode(), data)
        self.controller.event.assert_called_with(
            {"action": "audit", "ok": False, "error": "internal error"})
        for call in self.controller.event.call_args_list:
            self.assertNotIn(TOKEN, json.dumps(call.args[0]))

    def test_post_action_validation(self):
        status, _headers, data = self.request(
            "POST", "/action", body={"action": "audit"})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data), {"ok": True, "result": 1})
        self.controller.handle_action.assert_called_with({"action": "audit"})
        status, _headers, data = self.request("POST", "/wrong", body={"action": "audit"})
        self.assertEqual(status, 404)
        status, _headers, data = self.request("POST", "/action", body=b"")
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(data), {"ok": False, "error": "invalid request size"})
        status, _headers, data = self.request("POST", "/action", body=b"x" * (control.MAX_BODY + 1))
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(data), {"ok": False, "error": "invalid request size"})
        status, _headers, data = self.request("POST", "/action", body=b"{bad")
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(data), {"ok": False, "error": "invalid JSON"})
        # A request without Content-Length is rejected as an invalid size.
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.putrequest("POST", "/action")
            conn.putheader("Authorization", "Bearer " + TOKEN)
            conn.putheader("Connection", "close")
            conn.endheaders()
            response = conn.getresponse()
            body = response.read()
            self.assertEqual(response.status, 400)
            self.assertEqual(json.loads(body),
                             {"ok": False, "error": "invalid request size"})
        finally:
            conn.close()

    def test_post_action_errors_and_auth(self):
        status, _headers, data = self.request(
            "POST", "/action", body={"action": "audit"}, token=None)
        self.assertEqual(status, 401)
        self.controller.handle_action.assert_not_called()
        self.controller.handle_action.side_effect = control.ActionError(
            400, "unsupported action 'bad'")
        status, _headers, data = self.request("POST", "/action", body={"action": "bad"})
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(data),
                         {"ok": False, "error": "unsupported action 'bad'"})
        self.controller.event.assert_called_with(
            {"action": "bad", "ok": False, "error": "unsupported action 'bad'"})
        self.controller.handle_action.side_effect = RuntimeError("secret " + TOKEN)
        status, _headers, data = self.request("POST", "/action", body={"action": "x"})
        self.assertEqual(status, 500)
        self.assertEqual(json.loads(data), {"ok": False, "error": "internal error"})
        self.controller.event.assert_called_with(
            {"action": "x", "ok": False, "error": "internal error"})
        self.assertNotIn(TOKEN.encode(), data)

    def test_cli_failures_and_success_shutdown(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = control.main(["--manifest", "x", "--port", "80", "--log", "x",
                               "--role", "server", "--master-host", "a",
                               "--worker-host", "a", "--client-host", "b"])
        self.assertEqual(rc, 2)
        self.assertIn("--port must be in 1024..65535", err.getvalue())
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "manifest.json"
            bad.write_text("{}", encoding="utf-8")
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                rc = control.main(["--manifest", str(bad), "--port", "19010",
                                   "--log", str(Path(tmp) / "log"),
                                   "--role", "server", "--master-host", "a",
                                   "--worker-host", "a", "--client-host", "b"])
            self.assertEqual(rc, 2)
            self.assertIn("invalid manifest", err.getvalue())
            good = write_json(Path(tmp) / "good.json", small_manifest(Path(tmp) / "work"))
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                rc = control.main(["--manifest", str(good), "--port", "19010",
                                   "--log", str(Path(tmp) / "log"),
                                   "--role", "client", "--master-host", "a",
                                   "--worker-host", "a", "--client-host", "b"])
            self.assertEqual(rc, 2)
            self.assertIn("server role", err.getvalue())
            seen = {}

            class FakeServer:
                def __init__(inner, address, handler):
                    seen["address"] = address
                    seen["handler"] = handler
                    inner.daemon_threads = False
                    inner.closed = False

                def serve_forever(inner, poll_interval=0.5):
                    seen["poll"] = poll_interval
                    raise KeyboardInterrupt

                def server_close(inner):
                    inner.closed = True
                    seen["closed"] = True

            fake_controller = SimpleNamespace(log=mock.Mock())
            with mock.patch.object(control, "Controller",
                                   return_value=fake_controller) as ctor, \
                    mock.patch.object(control, "ThreadingHTTPServer", FakeServer):
                rc = control.main(["--manifest", str(good), "--port", "19010",
                                   "--log", str(Path(tmp) / "log"), "--bind",
                                   "127.0.0.1", "--role", "server",
                                   "--server-host", "192.0.2.10",
                                   "--client-host", "192.0.2.11"])
            self.assertEqual(rc, 0)
            self.assertEqual(seen["address"], ("127.0.0.1", 19010))
            self.assertEqual(seen["poll"], 0.5)
            self.assertTrue(seen["closed"])
            args = ctor.call_args
            self.assertEqual(args.args[0], str(good))
            self.assertEqual(args.args[1], 19010)
            self.assertEqual(args.args[3]["master_host"], "192.0.2.10")
            self.assertEqual(args.args[3]["worker_host"], "192.0.2.10")
            self.assertEqual(args.args[3]["client_host"], "192.0.2.11")
            self.assertEqual(args.args[3]["role"], "server")




class FakeClock:
    def __init__(self, start=1000.0):
        self.now = start

    def monotonic(self):
        self.now += 0.001
        return self.now

    def sleep(self, seconds):
        self.now += max(seconds, 0.01)

    def time(self):
        return 1700000000.0 + self.now


class LoopbackServerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):
                pass

            def _send(self, status, payload, ctype="application/json"):
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def _echo(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                return {"path": self.path, "method": self.command,
                        "auth": self.headers.get("Authorization"),
                        "ctype": self.headers.get("Content-Type"),
                        "body": body.decode("utf-8", "replace")}

            def do_GET(self):
                if self.path == "/json":
                    self._send(200, json.dumps({"ok": True, "server_time": 100.0}).encode())
                elif self.path == "/empty":
                    self._send(200, b"")
                elif self.path == "/text":
                    self._send(200, ("x" * 500).encode(), "text/plain")
                elif self.path == "/error-json":
                    self._send(409, json.dumps({"error": "conflict here"}).encode())
                elif self.path == "/error-message":
                    self._send(500, json.dumps({"message": "boom"}).encode())
                elif self.path == "/error-raw":
                    self._send(503, b"upstream down", "text/plain")
                elif self.path in ("/echo", "/audit"):
                    self._send(200, json.dumps(self._echo()).encode())
                elif self.path == "/slow":
                    time.sleep(0.5)
                    self._send(200, b"{}")
                else:
                    self._send(404, b"{}")

            def do_POST(self):
                self._send(200, json.dumps(self._echo()).encode())

        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.server.daemon_threads = True
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever,
                                      kwargs={"poll_interval": 0.02}, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=3)

    def test_http_json_success_and_errors(self):
        data = chaos_runner.http_json("127.0.0.1", self.port, "GET", "/json", TOKEN)
        self.assertEqual(data["ok"], True)
        data = chaos_runner.http_json("127.0.0.1", self.port, "GET", "/empty", TOKEN)
        self.assertEqual(data, {})
        data = chaos_runner.http_json("127.0.0.1", self.port, "GET", "/text", TOKEN)
        self.assertEqual(len(data["raw"]), 200)
        echo = chaos_runner.http_json("127.0.0.1", self.port, "POST", "/echo?x=1",
                                      TOKEN, body={"b": 2, "a": 1})
        self.assertEqual(echo["method"], "POST")
        self.assertEqual(echo["path"], "/echo?x=1")
        self.assertEqual(echo["auth"], "Bearer " + TOKEN)
        self.assertEqual(echo["ctype"], "application/json")
        self.assertEqual(json.loads(echo["body"]), {"a": 1, "b": 2})
        for path, status, expected in (
                ("/error-json", 409, "HTTP 409: conflict here"),
                ("/error-message", 500, "HTTP 500: boom"),
                ("/error-raw", 503, "HTTP 503: upstream down")):
            with self.assertRaises(chaos_runner.ProbeError) as raised:
                chaos_runner.http_json("127.0.0.1", self.port, "GET", path, TOKEN)
            self.assertEqual(raised.exception.status, status)
            self.assertEqual(raised.exception.message, expected)
        with self.assertRaises(chaos_runner.ProbeError) as raised:
            chaos_runner.http_json("127.0.0.1", self.port, "GET", "/json", TOKEN,
                                   timeout=0.05) if False else \
                chaos_runner.http_json("127.0.0.1", self.port, "GET", "/slow", TOKEN,
                                       timeout=0.05)
        self.assertEqual(raised.exception.status, 0)
        self.assertIn("/slow failed: TimeoutError", raised.exception.message)
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        closed_port = sock.getsockname()[1]
        sock.close()
        with self.assertRaises(chaos_runner.ProbeError) as raised:
            chaos_runner.http_json("127.0.0.1", closed_port, "GET", "/json", TOKEN,
                                   timeout=1)
        self.assertEqual(raised.exception.status, 0)
        self.assertIn("ConnectionRefusedError", raised.exception.message)

    def test_clients_and_routes(self):
        helper = chaos_runner.HelperClient("127.0.0.1", self.port, TOKEN)
        with mock.patch.object(chaos_runner, "http_json",
                               return_value={"ok": True, "server_time": 100.0}), \
                mock.patch.object(chaos_runner.time, "time",
                                  side_effect=[100.1, 100.1]):
            data = helper.call("GET", "/json")
        self.assertTrue(data["ok"])
        self.assertEqual(helper.last_skew_ms, -100)
        with mock.patch.object(chaos_runner, "http_json",
                               return_value={"ok": True, "server_time": 100.0}), \
                mock.patch.object(chaos_runner.time, "time",
                                  side_effect=[100.0, 100.0]):
            helper.call("GET", "/json")
        self.assertEqual(helper.last_skew_ms, 0)
        with mock.patch.object(chaos_runner, "http_json",
                               return_value={"ok": True}), \
                mock.patch.object(chaos_runner.time, "time",
                                  side_effect=[100.0, 100.0]):
            helper.call("GET", "/json")
        self.assertEqual(helper.last_skew_ms, 0)
        echo = helper.action({"action": "pause", "target": "master"})
        self.assertEqual(json.loads(echo["body"]), {"action": "pause", "target": "master"})
        audit = helper.audit()
        self.assertEqual(audit["path"], "/audit")
        with mock.patch.object(chaos_runner, "http_json") as http:
            http.return_value = {"ok": True}
            client = chaos_runner.FaultClient("example", "1234", TOKEN)
            client.status(timeout=3)
            client.rule("r1", timeout=4)
            client.configure("r1", {"a": 1}, timeout=5)
            client.remove("r1", timeout=6)
            client.clear(timeout=7)
            calls = [(c.args[0], c.args[1], c.args[2], c.args[3], c.kwargs)
                     for c in http.call_args_list]
        self.assertEqual(calls, [
            ("example", 1234, "GET", "/api/v1/debug/faults",
             {"body": None, "timeout": 3}),
            ("example", 1234, "GET", "/api/v1/debug/faults/rules/r1",
             {"body": None, "timeout": 4}),
            ("example", 1234, "PUT", "/api/v1/debug/faults/rules/r1",
             {"body": {"a": 1}, "timeout": 5}),
            ("example", 1234, "DELETE", "/api/v1/debug/faults/rules/r1",
             {"body": None, "timeout": 6}),
            ("example", 1234, "DELETE", "/api/v1/debug/faults/rules",
             {"body": None, "timeout": 7}),
        ])

    def test_helper_audit_and_audit_target(self):
        runner = chaos_runner.ScenarioRunner({})
        runner.log = lambda *args, **kwargs: None
        runner.helper = mock.Mock()
        runner.helper.audit.return_value = {"ok": True}
        self.assertEqual(runner.helper_audit(timeout=2), {"ok": True})
        runner.helper.audit.assert_called_with(timeout=2)
        runner.helper.audit.side_effect = chaos_runner.ProbeError(0, "refused")
        with self.assertRaises(chaos_runner.ScenarioError) as raised:
            runner.helper_audit()
        self.assertEqual(raised.exception.status, "blocked")
        self.assertEqual(raised.exception.reason, "environment_unsupported")
        self.assertEqual(raised.exception.message, "server audit failed: refused")
        self.assertEqual(runner.timeline[-1]["event"], "audit_failed")
        audit = {"processes": [{"name": "master", "pid": 1}, "junk",
                               {"name": "worker", "pid": 2}]}
        self.assertEqual(runner.audit_target(audit, "worker")["pid"], 2)
        self.assertIsNone(runner.audit_target(audit, "fuse"))
        self.assertIsNone(runner.audit_target({}, "master"))
        self.assertIsNone(runner.audit_target({"processes": None}, "master"))


class RunnerCoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.work = self.root / "work"
        for name in ("meta", "journal", "data", "logs"):
            (self.work / name).mkdir(parents=True)
        self.manifest_path = write_json(self.root / "manifest.json",
                                        manifest_data(self.work))
        self.token_path = self.root / "token"
        self.token_path.write_text(TOKEN + "\n", encoding="utf-8")
        os.chmod(self.token_path, 0o600)
        self.runs = self.root / "runs"

    def env(self, **overrides):
        env = {
            "RUNS_DIR": str(self.runs),
            "RUN_ID": "run-1",
            "CHAOS_MANIFEST": str(self.manifest_path),
            "CHAOS_SCENARIO": "master-rpc-error",
            "CHAOS_SCENARIO_ID": "chaos:master-rpc-error",
            "CHAOS_CONTROL_HOST": "127.0.0.1",
            "CHAOS_CONTROL_PORT": "19010",
            "CHAOS_MASTER_WEB_PORT": "19001",
            "CHAOS_WORKER_WEB_PORT": "19002",
            "CHAOS_TOKEN_FILE": str(self.token_path),
            "TOPOLOGY_ROLE": "client",
            "TOPOLOGY_MASTER_HOST": "192.0.2.10",
            "TOPOLOGY_WORKER_HOST": "192.0.2.10",
            "TOPOLOGY_CLIENT_HOST": "192.0.2.11",
            "CHAOS_SCENARIO_TIMEOUT": "240",
        }
        env.update(overrides)
        return env

    def new_runner(self, env=None):
        runner = chaos_runner.ScenarioRunner(env or self.env())
        return runner

    def loaded_runner(self, scenario="master-rpc-error", **overrides):
        runner = self.new_runner(self.env(CHAOS_SCENARIO=scenario, **overrides))
        with mock.patch.object(chaos_runner.os.path, "ismount", return_value=True), \
                mock.patch.object(chaos_runner.HelperClient, "call",
                                  return_value={"ok": True}) as call, \
                contextlib.redirect_stdout(io.StringIO()):
            runner.load_inputs()
        runner.health_call = call
        return runner

    def test_payload_sha_and_proc_helpers(self):
        self.assertEqual(len(chaos_runner.payload(9, 100)), 100)
        f = self.root / "f.bin"
        data = chaos_runner.payload(3, 70000)
        f.write_bytes(data)
        import hashlib
        self.assertEqual(chaos_runner.sha256_file(str(f)),
                         hashlib.sha256(data).hexdigest())
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        self.addCleanup(lambda: (child.kill(), child.wait()))
        state = chaos_runner.proc_state(child.pid)
        self.assertIn(state, ("S", "R"))
        self.assertTrue(chaos_runner.proc_comm(child.pid).startswith("python"))
        self.assertEqual(chaos_runner.proc_state(999999999), "")
        self.assertEqual(chaos_runner.proc_comm(999999999), "")
        with mock.patch("builtins.open", side_effect=OSError("x")):
            self.assertEqual(chaos_runner.proc_state(1), "")
            self.assertEqual(chaos_runner.proc_comm(1), "")

    def test_client_snapshot_and_partial_reads(self):
        snap = chaos_runner.client_snapshot()
        self.assertEqual(snap["hostname"], os.uname().nodename)
        self.assertIsInstance(snap["cpu_count"], int)
        self.assertIn("meminfo_kb", snap)
        lines = ["MemTotal:       2048 kB\n", "MemFree: 1 kB\n",
                 "MemAvailable:   1024 kB\n"]
        files = {
            "/proc/sys/kernel/random/boot_id": "boot-42\n",
            "/proc/loadavg": "0.1 0.2 0.3 1/1 1\n",
            "/proc/meminfo": "".join(lines),
        }
        real_open = open
        opened = []

        def fake_open(path, *args, **kwargs):
            opened.append(path)
            if path in files:
                return io.StringIO(files[path])
            if path.startswith("/proc/meminfo"):
                return io.StringIO(files["/proc/meminfo"])
            raise OSError("no %s" % path)
        with mock.patch("builtins.open", side_effect=fake_open):
            snap = chaos_runner.client_snapshot()
        self.assertEqual(snap["boot_id"], "boot-42")
        self.assertEqual(snap["loadavg"], [0.1, 0.2, 0.3])
        self.assertEqual(snap["meminfo_kb"], {"MemTotal": 2048, "MemAvailable": 1024})
        with mock.patch("builtins.open", side_effect=OSError("x")):
            snap = chaos_runner.client_snapshot()
        self.assertNotIn("boot_id", snap)
        self.assertNotIn("loadavg", snap)
        self.assertEqual(snap["meminfo_kb"], {})

    def test_token_reader(self):
        self.assertEqual(chaos_runner.ScenarioRunner._read_token(str(self.token_path)), TOKEN)
        self.token_path.write_text("  " + TOKEN + "  \n", encoding="utf-8")
        self.assertEqual(chaos_runner.ScenarioRunner._read_token(str(self.token_path)), TOKEN)
        for content in ("", "   \n", "two parts", TOKEN + "\n" + TOKEN,
                        "A" * 513, TOKEN[:-1] + "\t" + "x"):
            self.token_path.write_text(content, encoding="utf-8")
            with self.assertRaises(ValueError) as raised:
                chaos_runner.ScenarioRunner._read_token(str(self.token_path))
            self.assertEqual(str(raised.exception), "token file content is invalid")
        self.token_path.write_text(TOKEN + "\n", encoding="utf-8")
        os.chmod(self.token_path, 0o640)
        with self.assertRaises(ValueError) as raised:
            chaos_runner.ScenarioRunner._read_token(str(self.token_path))
        self.assertEqual(str(raised.exception), "token file permissions are too broad")
        os.chmod(self.token_path, 0o600)
        link = self.root / "token-link"
        os.symlink(self.token_path, link)
        with self.assertRaises(ValueError) as raised:
            chaos_runner.ScenarioRunner._read_token(str(link))
        self.assertEqual(str(raised.exception), "token path is not a regular file")
        with self.assertRaises(ValueError) as raised:
            chaos_runner.ScenarioRunner._read_token(str(self.root))
        self.assertEqual(str(raised.exception), "token path is not a regular file")
        with self.assertRaises(FileNotFoundError):
            chaos_runner.ScenarioRunner._read_token(str(self.root / "absent"))
        # Race between lstat and open: fstat recheck rejects a swapped file.
        real_fstat = os.fstat

        def fake_fstat(fd):
            result = real_fstat(fd)
            return SimpleNamespace(st_mode=stat.S_IFIFO | 0o600, st_size=result.st_size)
        with mock.patch.object(chaos_runner.os, "fstat", side_effect=fake_fstat):
            with self.assertRaises(ValueError) as raised:
                chaos_runner.ScenarioRunner._read_token(str(self.token_path))
        self.assertEqual(str(raised.exception), "token path is not a regular file")
        def broad_fstat(fd):
            result = real_fstat(fd)
            return SimpleNamespace(st_mode=stat.S_IFREG | 0o644, st_size=result.st_size)
        with mock.patch.object(chaos_runner.os, "fstat", side_effect=broad_fstat):
            with self.assertRaises(ValueError) as raised:
                chaos_runner.ScenarioRunner._read_token(str(self.token_path))
        self.assertEqual(str(raised.exception), "token file permissions are too broad")

    def test_load_inputs_success(self):
        runner = self.loaded_runner()
        self.assertEqual(runner.phase, "preflight")
        self.assertEqual(runner.scenario["id"], "master-rpc-error")
        self.assertEqual(runner.instance_id, "p1-chaos")
        self.assertEqual(runner.mount_path, str(self.work / "mnt"))
        self.assertEqual(runner.token, TOKEN)
        self.assertEqual(runner.helper.host, "127.0.0.1")
        self.assertEqual(runner.helper.port, 19010)
        self.assertEqual(runner.helper.token, TOKEN)
        self.assertEqual(runner.fault_clients["master_web"].port, 19001)
        self.assertEqual(runner.fault_clients["worker_web"].port, 19002)
        self.assertEqual(runner.fault_clients["master_web"].token, TOKEN)
        self.assertEqual(runner.topology["client_host"], "192.0.2.11")
        self.assertEqual(runner.scenario_root, str(self.work / "mnt" / "chaos-master-rpc-error"))
        names = [c["name"] for c in runner.checks]
        self.assertEqual(names, ["mount_present", "control_helper_ready"])
        self.assertTrue(all(c["ok"] for c in runner.checks))
        self.assertEqual(runner.health_call.call_args, mock.call("GET", "/health", timeout=5))
        events = [e["event"] for e in runner.timeline]
        self.assertEqual(events, ["preflight_start", "preflight_ready"])
        self.assertTrue((self.runs / "run-1" / "chaos").is_dir())

    def assert_load_error(self, runner, status, reason, contains, check=None):
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(chaos_runner.ScenarioError) as raised:
                runner.load_inputs()
        self.assertEqual(raised.exception.status, status)
        self.assertEqual(raised.exception.reason, reason)
        self.assertIn(contains, raised.exception.message)
        self.assertEqual(raised.exception.check, check)

    def test_load_inputs_failure_branches(self):
        runner = self.new_runner(self.env(TOPOLOGY_ROLE=""))
        self.assert_load_error(runner, "invalid", "harness_error", "missing environment")
        runner = self.new_runner(self.env(TOPOLOGY_ROLE="server"))
        self.assert_load_error(runner, "invalid", "environment_unsupported",
                               "requires the client role")
        runner = self.new_runner(self.env(CHAOS_SCENARIO="../escape"))
        self.assert_load_error(runner, "invalid", "harness_error", "invalid scenario id")
        runner = self.new_runner(self.env(CHAOS_SCENARIO="does-not-exist"))
        self.assert_load_error(runner, "blocked", "environment_unsupported",
                               "cannot load scenario definition")
        runner = self.new_runner()
        with mock.patch.object(chaos_runner.json, "load",
                               return_value={"id": "other"}):
            self.assert_load_error(runner, "blocked", "environment_unsupported",
                                   "scenario id mismatch")
        bad = write_json(self.root / "bad-manifest.json", {"x": 1})
        runner = self.new_runner(self.env(CHAOS_MANIFEST=str(bad)))
        self.assert_load_error(runner, "blocked", "environment_unsupported",
                               "invalid manifest")
        disabled = write_json(self.root / "disabled.json",
                              manifest_data(self.work, fault=False))
        runner = self.new_runner(self.env(CHAOS_MANIFEST=str(disabled)))
        self.assert_load_error(runner, "blocked", "environment_unsupported",
                               "fault_injection is not enabled")
        commit = "b" * 40
        build_manifest = manifest_data(self.work, fault=True)
        build_manifest["artifact"] = {
            "source": "build_dir", "version": "main-" + commit[:12],
            "path": str(self.work / "build"), "arch": "x86_64"}
        build_manifest["build"] = {
            "commit": commit, "image": "sha256:" + "c" * 64,
            "toolchain": "rust 1.80", "dirty": False}
        build_path = write_json(self.root / "build.json", build_manifest)
        runner = self.new_runner(self.env(CHAOS_MANIFEST=str(build_path),
                                          EXPECTED_COMMIT="a" * 40))
        self.assert_load_error(runner, "invalid", "harness_error",
                               "commit does not match")
        runner = self.new_runner(self.env(TOPOLOGY_MASTER_HOST="bad host"))
        self.assert_load_error(runner, "blocked", "environment_unsupported",
                               "invalid topology")
        runner = self.new_runner(self.env(CHAOS_TOKEN_FILE=str(self.root / "missing")))
        self.assert_load_error(runner, "invalid", "harness_error",
                               "cannot read fault token")
        self.token_path.write_text(TOKEN, encoding="utf-8")
        os.chmod(self.token_path, 0o644)
        runner = self.new_runner()
        self.assert_load_error(runner, "invalid", "harness_error",
                               "cannot read fault token")
        os.chmod(self.token_path, 0o600)
        runner = self.new_runner()
        with mock.patch.object(chaos_runner.os.path, "ismount", return_value=False):
            self.assert_load_error(runner, "blocked", "environment_unsupported",
                                   "FUSE mount is not present", "mount_present")
            self.assertFalse(runner.checks[-1]["ok"])
        runner = self.new_runner()
        with mock.patch.object(chaos_runner.os.path, "ismount", return_value=True), \
                mock.patch.object(chaos_runner.HelperClient, "call",
                                  side_effect=chaos_runner.ProbeError(0, "refused")):
            self.assert_load_error(runner, "blocked", "environment_unsupported",
                                   "chaos control helper is unavailable")
        runner = self.new_runner()
        with mock.patch.object(chaos_runner.os.path, "ismount", return_value=True), \
                mock.patch.object(chaos_runner.HelperClient, "call",
                                  return_value={"ok": False}):
            self.assert_load_error(runner, "blocked", "environment_unsupported",
                                   "health check failed")

    def test_fuse_op_and_remove_tree(self):
        runner = self.new_runner()
        runner.scenario_root = str(self.root / "mount")
        path = str(self.root / "mount" / "f")
        os.makedirs(os.path.dirname(path))
        res = runner.fuse_op("write", path, seed=4, size=4096)
        self.assertTrue(res["ok"])
        self.assertEqual(res["op"], "write")
        read = runner.fuse_op("read", path)
        self.assertTrue(read["ok"])
        self.assertEqual(read["sha256"], res["sha256"])
        with mock.patch.object(chaos_runner.subprocess, "run",
                               side_effect=subprocess.TimeoutExpired("x", 1)):
            res = runner.fuse_op("mkdir", path)
            self.assertEqual(res, {"ok": False, "op": "mkdir", "timeout": True,
                                   "error": "timeout"})
        with mock.patch.object(chaos_runner.subprocess, "run",
                               side_effect=OSError("no exec")):
            res = runner.fuse_op("mkdir", path)
            self.assertEqual(res, {"ok": False, "op": "mkdir", "error": "no exec"})
        weird = SimpleNamespace(stdout="", stderr="", returncode=2)
        with mock.patch.object(chaos_runner.subprocess, "run", return_value=weird):
            res = runner.fuse_op("stat", path)
            self.assertEqual(res, {"ok": False, "op": "stat", "error": "exit 2"})
        not_json = SimpleNamespace(stdout="not json\n", stderr="", returncode=0)
        with mock.patch.object(chaos_runner.subprocess, "run", return_value=not_json):
            res = runner.fuse_op("stat", path)
            self.assertEqual(res, {"ok": False, "op": "stat"})
        list_json = SimpleNamespace(stdout="[1]\n", stderr="", returncode=0)
        with mock.patch.object(chaos_runner.subprocess, "run", return_value=list_json):
            res = runner.fuse_op("stat", path)
            self.assertEqual(res, {"ok": False, "op": "stat"})
        exit_json = SimpleNamespace(stdout='{"errno": 5}\n', stderr="", returncode=3)
        with mock.patch.object(chaos_runner.subprocess, "run", return_value=exit_json):
            res = runner.fuse_op("stat", path)
            self.assertEqual(res, {"ok": False, "errno": 5, "error": "exit 3",
                                   "op": "stat"})
        self.assertIsNone(runner.remove_tree(str(self.root / "mount")))
        self.assertFalse(os.path.exists(str(self.root / "mount")))
        err = runner.remove_tree(str(self.root / "mount"))
        self.assertIn("No such file or directory", err)
        with mock.patch.object(chaos_runner.subprocess, "run",
                               side_effect=subprocess.TimeoutExpired("x", 1)):
            self.assertEqual(runner.remove_tree(path), "timeout removing scenario path")
        with mock.patch.object(chaos_runner.subprocess, "run",
                               side_effect=OSError("no exec")):
            self.assertEqual(runner.remove_tree(path), "no exec")
        failed = SimpleNamespace(returncode=1, stderr="boom", stdout="")
        with mock.patch.object(chaos_runner.subprocess, "run", return_value=failed):
            self.assertEqual(runner.remove_tree(path), "boom")
        failed_no_stderr = SimpleNamespace(returncode=1, stderr="", stdout="")
        with mock.patch.object(chaos_runner.subprocess, "run",
                               return_value=failed_no_stderr):
            self.assertEqual(runner.remove_tree(path), "remove failed")

    def test_timeline_event_cap(self):
        runner = self.new_runner()
        runner.log = lambda *args, **kwargs: None
        for i in range(305):
            runner.event("e%d" % i, "d" * 300)
        self.assertLess(len(runner.timeline), 300)
        self.assertEqual(runner.timeline[0]["event"], "e0")
        self.assertEqual(runner.timeline[-1]["event"], "e304")
        self.assertEqual(len(runner.timeline[-1]["detail"]), 240)

    def test_ensure_time_and_slot_remaining(self):
        runner = self.new_runner()
        clock = FakeClock()
        with mock.patch("lanes.chaos_runner.time.monotonic", clock.monotonic):
            runner.deadline = clock.now + 10
            self.assertGreaterEqual(runner.slot_remaining(), 9)
            runner.deadline = clock.now - 1
            with self.assertRaises(chaos_runner.ScenarioError) as raised:
                runner.ensure_time()
        self.assertEqual(raised.exception.status, "aborted")
        self.assertEqual(raised.exception.reason, "scenario_aborted")




class RunnerBaselineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.runner = chaos_runner.ScenarioRunner({
            "RUNS_DIR": str(self.root / "runs"),
            "CHAOS_SCENARIO": "master-rpc-error",
        })
        self.runner.log = lambda *args, **kwargs: None
        self.runner.scenario = {"id": "master-rpc-error",
                                "fault": {"component": "master"}}
        self.runner.scenario_root = str(self.root / "mount" / "chaos-test")
        self.runner.helper = mock.Mock()

    def expected_hash(self, seed, size):
        import hashlib
        return hashlib.sha256(chaos_runner.payload(seed, size)).hexdigest()

    def test_setup_baseline_success(self):
        calls = []

        def fuse_op(op, path, seed=1, size=0, timeout=15):
            calls.append((op, os.path.basename(path), seed, size))
            if op in ("mkdir", "write"):
                return {"ok": True}
            if op == "read":
                for name, fseed, fsize in chaos_runner.BASELINE_FILES:
                    if path.endswith("/" + name):
                        return {"ok": True, "size": fsize,
                                "sha256": self.expected_hash(fseed, fsize)}
            raise AssertionError((op, path))

        audit = {"cluster_state": "ready", "processes": [
            {"name": "master", "alive": True, "state": "S"}]}
        self.runner.fuse_op = fuse_op
        self.runner.helper_audit = mock.Mock(return_value=audit)
        with mock.patch.object(chaos_runner, "client_snapshot",
                               return_value={"hostname": "client"}):
            self.runner.setup_baseline()
        self.assertEqual([c[:2] for c in calls[:2]],
                         [("mkdir", "chaos-test"), ("mkdir", "baseline")])
        self.assertEqual([c[1] for c in calls[2:5]],
                         ["small.bin", "medium.bin", "large.bin"])
        self.assertTrue(all(c[2] >= 1 for c in calls[2:5]))
        self.assertEqual(self.runner.phase, "evidence")
        self.assertEqual(self.runner.initial_audit, audit)
        self.assertEqual(self.runner.environment_full["server_initial"], audit)
        self.assertEqual(self.runner.environment_full["client_initial"],
                         {"hostname": "client"})
        checks = {c["name"]: c["ok"] for c in self.runner.checks}
        self.assertEqual(checks, {"steady_state_baseline": True,
                                  "server_cluster_ready": True,
                                  "component_initial_alive": True})
        events = [e["event"] for e in self.runner.timeline]
        self.assertEqual(events, ["baseline_start", "steady_state_ready"])

    def test_setup_baseline_failures(self):
        for fail_op, fail_path, check in (
                ("mkdir", "chaos-test", "baseline_prepare"),
                ("mkdir", "baseline", "baseline_prepare"),
                ("write", "medium.bin", "steady_state_write")):
            runner = self.runner
            runner.checks = []
            runner.timeline = []
            runner.environment_full = {}
            runner.initial_audit = None
            runner.phase = "init"

            def fuse_op(op, path, seed=1, size=0, timeout=15, fail_op=fail_op,
                        fail_path=fail_path):
                if op == fail_op and os.path.basename(path) == fail_path:
                    return {"ok": False, "error": "boom"}
                if op == "read":
                    for name, fseed, fsize in chaos_runner.BASELINE_FILES:
                        if path.endswith("/" + name):
                            return {"ok": True, "size": fsize,
                                    "sha256": self.expected_hash(fseed, fsize)}
                return {"ok": True}

            runner.fuse_op = fuse_op
            with self.assertRaises(chaos_runner.ScenarioError) as raised:
                runner.setup_baseline()
            self.assertEqual(raised.exception.status, "blocked")
            self.assertEqual(raised.exception.reason, "environment_unsupported")
            self.assertEqual(raised.exception.check, check)

        runner = self.runner
        runner.checks = []
        runner.timeline = []
        runner.phase = "init"
        runner.fuse_op = lambda op, path, seed=1, size=0, timeout=15: {"ok": True}
        with self.assertRaises(chaos_runner.ScenarioError) as raised:
            runner.setup_baseline()
        self.assertIn("steady-state baseline failed", raised.exception.message)
        self.assertEqual(raised.exception.check, "steady_state_baseline")
        self.assertFalse(runner.checks[-1]["ok"])

    def test_setup_baseline_audit_error_propagates(self):
        self.runner.fuse_op = mock.Mock(return_value={"ok": True})
        self.runner.verify_baseline = mock.Mock(return_value=(True, ""))
        self.runner.helper_audit = mock.Mock(
            side_effect=chaos_runner.ScenarioError("blocked", "environment_unsupported", "x"))
        with mock.patch.object(chaos_runner, "client_snapshot") as snap:
            with self.assertRaises(chaos_runner.ScenarioError):
                self.runner.setup_baseline()
        snap.assert_not_called()

    def test_setup_baseline_cluster_not_ready_and_proc_missing(self):
        self.runner.fuse_op = mock.Mock(return_value={"ok": True})
        self.runner.verify_baseline = mock.Mock(return_value=(True, ""))
        audit = {"cluster_state": "stopped", "processes": []}
        self.runner.helper_audit = mock.Mock(return_value=audit)
        with mock.patch.object(chaos_runner, "client_snapshot", return_value={}):
            self.runner.setup_baseline()
        checks = {c["name"]: c for c in self.runner.checks}
        self.assertFalse(checks["server_cluster_ready"]["ok"])
        self.assertFalse(checks["component_initial_alive"]["ok"])
        self.assertIn("missing", checks["component_initial_alive"]["detail"])

    def test_verify_baseline_errors(self):
        def fuse_op(op, path, seed=1, size=0, timeout=15):
            name = os.path.basename(path)
            if name == "small.bin":
                return {"ok": False, "error": "eio"}
            if name == "medium.bin":
                return {"ok": True, "size": 1, "sha256": "bad"}
            return {"ok": False, "timeout": True}
        self.runner.fuse_op = fuse_op
        ok, detail = self.runner.verify_baseline()
        self.assertFalse(ok)
        self.assertIn("small.bin:eio", detail)
        self.assertIn("medium.bin:corrupt", detail)
        self.assertIn("large.bin:True", detail)

    def test_verify_recovery_write_paths(self):
        fhash = self.expected_hash(*chaos_runner.RECOVERY_FILE[1:])
        # Success with write and read checksums matching.
        results = [{"ok": True, "sha256": fhash},
                   {"ok": True, "sha256": fhash, "size": 32768}]
        self.runner.fuse_op = mock.Mock(side_effect=results)
        self.assertEqual(self.runner.verify_recovery_write(), (True, "size=32768"))
        for results, expected in (
                ([{"ok": False, "error": "eacces"}], "write failed: eacces"),
                ([{"ok": False, "timeout": True}], "write failed: True"),
                ([{"ok": True, "sha256": "bad"}], "write checksum mismatch"),
                ([{"ok": True, "sha256": fhash},
                  {"ok": False, "error": "eio"}], "read failed: eio"),
                ([{"ok": True, "sha256": fhash},
                  {"ok": True, "sha256": "bad", "size": 32768}],
                 "read checksum mismatch"),
                ([{"ok": True, "sha256": fhash},
                  {"ok": True, "sha256": fhash, "size": 1}],
                 "read checksum mismatch")):
            self.runner.fuse_op = mock.Mock(side_effect=list(results))
            ok, detail = self.runner.verify_recovery_write()
            self.assertFalse(ok)
            self.assertEqual(detail, expected)

    def test_wait_baseline_recovered_success_and_timeout(self):
        runner = self.runner
        runner.verify_baseline = mock.Mock(return_value=(True, "ok"))
        self.assertEqual(runner.wait_baseline_recovered(timeout=5), (True, "ok"))
        runner.verify_baseline = mock.Mock(return_value=(False, "still bad"))
        clock = FakeClock()
        with mock.patch("lanes.chaos_runner.time.monotonic", clock.monotonic), \
                mock.patch("lanes.chaos_runner.time.sleep", clock.sleep):
            self.assertEqual(runner.wait_baseline_recovered(timeout=2),
                             (False, "still bad"))
        self.assertGreaterEqual(runner.verify_baseline.call_count, 2)


class RunnerFailpointTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.runner = chaos_runner.ScenarioRunner({"RUNS_DIR": str(self.root / "runs")})
        self.runner.log = lambda *args, **kwargs: None
        self.runner.deadline = 10 ** 9
        self.runner.scenario_root = str(self.root / "mount" / "chaos-test")
        os.makedirs(self.runner.scenario_root)
        self.runner.scenario = {
            "id": "master-rpc-error",
            "fault": {
                "kind": "failpoint", "component": "master",
                "endpoint": "master_web", "rule_id": "rid",
                "point": "master.rpc.before_sync_dispatch",
                "matcher": {"rpc_code": 2},
                "trigger": {"after": 0, "max_hits": 1, "probability": 1.0},
                "action": {"type": "return_error", "error": {"message": "x"}},
            },
            "expect": {"trigger": "failure", "target_state": "absent"},
        }
        self.client = mock.Mock()
        self.runner.fault_clients = {"master_web": self.client}
        self.runner.helper = mock.Mock()

    def status_payload(self, rules=None, points=None, actions=None):
        if points is None:
            points = [{"name": "master.rpc.before_sync_dispatch",
                       "actions": actions or ["return_error"]}]
        return {"points": points, "rules": rules or []}

    def test_failpoint_success_flow_with_matcher(self):
        runner = self.runner
        runner.fault_clients["worker_web"] = mock.Mock()
        self.client.status.side_effect = [self.status_payload(),
                                          self.status_payload()]
        self.client.configure.return_value = {"id": "rid", "executions": 0}
        self.client.rule.return_value = {"executions": 2, "evaluations": 5,
                                         "matches": 2}
        self.client.remove.return_value = {"removed": True}
        runner.fuse_op = mock.Mock(side_effect=[
            {"ok": False, "error": "errno=5", "elapsed_ms": 12, "errno": 5},
            {"ok": False, "errno": 2},
        ])
        runner.verify_baseline = mock.Mock(return_value=(True, ""))
        runner.verify_recovery_write = mock.Mock(return_value=(True, "size=32768"))
        runner.scenario_fault_failpoint()
        body = self.client.configure.call_args.args[1]
        self.assertEqual(self.client.configure.call_args.args[0], "rid")
        self.assertEqual(body["description"], "cvtest chaos scenario master-rpc-error")
        self.assertEqual(body["point"], "master.rpc.before_sync_dispatch")
        self.assertEqual(body["action"]["type"], "return_error")
        self.assertEqual(body["matcher"], {"rpc_code": 2})
        self.assertEqual(body["trigger"]["seed"], runner.seed)
        self.assertEqual(self.client.rule.call_args.args[0], "rid")
        self.assertEqual(self.client.remove.call_args.args[0], "rid")
        self.assertEqual(runner.evidence["rule"],
                         {"evaluations": 5, "matches": 2, "executions": 2})
        self.assertEqual(runner.evidence["trigger"],
                         {"op": "mkdir", "ok": False, "error": "errno=5",
                          "timeout": False, "elapsed_ms": 12})
        self.assertEqual(runner.evidence["target"]["expected"], "absent")
        self.assertFalse(runner.evidence["target"]["present"])
        checks = {c["name"]: c["ok"] for c in runner.checks}
        self.assertTrue(all(checks.values()))
        self.assertEqual(set(checks), {"fault_point_registered",
                                       "fault_action_supported",
                                       "no_preexisting_rule", "rule_configured",
                                       "fault_hit", "trigger_rejected",
                                       "rule_removed", "target_state_absent",
                                       "baseline_intact", "recovery_write"})
        self.assertEqual(runner.state_flags, {})
        events = [e["event"] for e in runner.timeline]
        self.assertIn("rule_install" + "ed", events)
        self.assertIn("rule_remove", events)
        self.assertIn("trigger_returned", events)

    def test_failpoint_delay_trigger_success_min_latency(self):
        runner = self.runner
        runner.scenario["fault"]["action"] = {"type": "delay", "duration_ms": 800}
        runner.scenario["fault"].pop("matcher")
        runner.scenario["expect"] = {"trigger": "success", "min_latency_ms": 700,
                                     "target_state": "present"}
        self.client.status.side_effect = [
            self.status_payload(actions=["delay"]), self.status_payload()]
        self.client.configure.return_value = {"id": "rid", "executions": 0}
        self.client.rule.return_value = {"executions": 1}
        self.client.remove.return_value = {"removed": True}
        runner.fuse_op = mock.Mock(side_effect=[
            {"ok": True, "elapsed_ms": 800},
            {"ok": True, "is_dir": True},
        ])
        runner.verify_baseline = mock.Mock(return_value=(True, ""))
        runner.verify_recovery_write = mock.Mock(return_value=(True, "size=32768"))
        runner.scenario_fault_failpoint()
        body = self.client.configure.call_args.args[1]
        self.assertNotIn("matcher", body)
        checks = {c["name"]: c["ok"] for c in runner.checks}
        self.assertTrue(checks["trigger_succeeded"])
        self.assertTrue(checks["target_state_present"])
        self.assertEqual(runner.evidence["target"]["expected"], "present")
        self.assertTrue(runner.evidence["target"]["is_dir"])

    def test_trigger_success_latency_too_low_and_absent_timeout(self):
        runner = self.runner
        runner.scenario["fault"]["action"] = {"type": "delay", "duration_ms": 800}
        runner.scenario["expect"] = {"trigger": "success", "min_latency_ms": 700,
                                     "target_state": "absent"}
        self.client.status.side_effect = [
            self.status_payload(actions=["delay"]), self.status_payload()]
        self.client.configure.return_value = {"id": "rid", "executions": 0}
        self.client.rule.return_value = {"executions": 1}
        self.client.remove.return_value = {"removed": True}
        runner.fuse_op = mock.Mock(side_effect=[
            {"ok": True, "elapsed_ms": 650},
            {"ok": False, "timeout": True, "error": "timeout"},
        ])
        runner.verify_baseline = mock.Mock(return_value=(True, ""))
        runner.verify_recovery_write = mock.Mock(return_value=(True, "size=32768"))
        runner.scenario_fault_failpoint()
        checks = {c["name"]: c["ok"] for c in runner.checks}
        self.assertFalse(checks["trigger_succeeded"])
        self.assertFalse(checks["target_state_absent"])
        self.assertIn("timeout", runner.evidence["target"])

    def test_failpoint_preflight_blocked_branches(self):
        runner = self.runner
        scenario = runner.scenario
        saved_fault = json.loads(json.dumps(scenario["fault"]))
        runner.scenario["fault"]["endpoint"] = "other"
        with self.assertRaises(chaos_runner.ScenarioError) as raised:
            runner.scenario_fault_failpoint()
        self.assertEqual(raised.exception.status, "blocked")
        self.assertIn("unsupported fault endpoint", raised.exception.message)
        runner.scenario["fault"] = saved_fault
        self.client.status.side_effect = chaos_runner.ProbeError(0, "refused")
        with self.assertRaises(chaos_runner.ScenarioError) as raised:
            runner.scenario_fault_failpoint()
        self.assertEqual(raised.exception.status, "blocked")
        self.assertIn("fault status request failed", raised.exception.message)
        for side_effect, expected_check, expected_message in (
                ({"points": [], "rules": []}, "fault_point_registered",
                 "fault point master.rpc.before_sync_dispatch is not registered"),
                (self.status_payload(actions=["delay"]), "fault_action_supported",
                 "fault action return_error is not supported"),
                (self.status_payload(rules=[{"id": "old"}]), "no_preexisting_rule",
                 "unexpected preexisting fault rules: old")):
            self.client.status.side_effect = None
            self.client.status.return_value = side_effect
            runner.checks = []
            with self.assertRaises(chaos_runner.ScenarioError) as raised:
                runner.scenario_fault_failpoint()
            self.assertEqual(raised.exception.status, "blocked")
            self.assertEqual(raised.exception.check, expected_check)
            self.assertIn(expected_message, raised.exception.message)

    def test_configure_error_classification(self):
        runner = self.runner
        self.client.status.return_value = self.status_payload()
        for status_code, expected_status, expected_reason in (
                (400, "blocked", "environment_unsupported"),
                (404, "blocked", "environment_unsupported"),
                (409, "blocked", "environment_unsupported"),
                (422, "blocked", "environment_unsupported"),
                (500, "invalid", "harness_error"),
                (0, "invalid", "harness_error")):
            self.client.configure.side_effect = chaos_runner.ProbeError(
                status_code, "bad rule")
            with self.assertRaises(chaos_runner.ScenarioError) as raised:
                runner.scenario_fault_failpoint()
            self.assertEqual(raised.exception.status, expected_status)
            self.assertEqual(raised.exception.reason, expected_reason)
            self.assertEqual(raised.exception.check, "rule_configured")
            self.assertEqual(raised.exception.message, "rule configuration rejected: bad rule"
                             if status_code in (400, 404, 409, 422)
                             else "rule configuration failed: bad rule")
        self.client.configure.side_effect = None
        self.client.configure.return_value = {"id": "other"}
        with self.assertRaises(chaos_runner.ScenarioError) as raised:
            runner.scenario_fault_failpoint()
        self.assertEqual(raised.exception.status, "blocked")
        self.assertEqual(raised.exception.check, "rule_configured")
        self.assertIn("response mismatch", raised.exception.message)

    def test_poll_rule_without_execution_marks_fault_not_reached(self):
        runner = self.runner
        self.client.status.side_effect = [self.status_payload(), self.status_payload()]
        self.client.configure.return_value = {"id": "rid", "executions": 0}
        self.client.rule.return_value = {"executions": 0, "evaluations": 3,
                                         "matches": 0}
        self.client.remove.return_value = {"removed": True}
        runner.fuse_op = mock.Mock(side_effect=[
            {"ok": False, "error": "errno=5", "elapsed_ms": 1},
            {"ok": False, "errno": 2},
        ])
        runner.verify_baseline = mock.Mock(return_value=(True, ""))
        runner.verify_recovery_write = mock.Mock(return_value=(True, "size=32768"))
        clock = FakeClock()
        with mock.patch("lanes.chaos_runner.time.monotonic", clock.monotonic), \
                mock.patch("lanes.chaos_runner.time.sleep", clock.sleep):
            runner.scenario_fault_failpoint()
        self.assertEqual(runner.status, "failed")
        self.assertEqual(runner.reason, "fault_not_reached")
        self.assertEqual(runner.evidence["rule"],
                         {"evaluations": 3, "matches": 0, "executions": 0})
        checks = {c["name"]: c["ok"] for c in runner.checks}
        self.assertFalse(checks["fault_hit"])

    def test_poll_rule_poll_errors_and_retry(self):
        runner = self.runner
        self.client.status.side_effect = [self.status_payload(), self.status_payload()]
        self.client.configure.return_value = {"id": "rid", "executions": 0}
        self.client.remove.return_value = {"removed": True}
        runner.fuse_op = mock.Mock(side_effect=[
            {"ok": False, "errno": 5},
            {"ok": False, "errno": 2},
        ])
        runner.verify_baseline = mock.Mock(return_value=(True, ""))
        runner.verify_recovery_write = mock.Mock(return_value=(True, "size=32768"))
        self.client.rule.side_effect = [
            chaos_runner.ProbeError(0, "reset"),
            {"executions": 0, "evaluations": 1, "matches": 0},
            {"executions": 1, "evaluations": 2, "matches": 1}]
        clock = FakeClock()
        with mock.patch("lanes.chaos_runner.time.monotonic", clock.monotonic), \
                mock.patch("lanes.chaos_runner.time.sleep", clock.sleep):
            runner.scenario_fault_failpoint()
        checks = {c["name"]: c["ok"] for c in runner.checks}
        self.assertTrue(checks["fault_hit"])
        self.assertEqual(runner.evidence["rule"],
                         {"evaluations": 2, "matches": 1, "executions": 1})
        self.assertTrue(any(e["event"] == "rule_poll_failed" for e in runner.timeline))

    def test_poll_rule_errors_only_finish_without_evidence(self):
        runner = self.runner
        self.client.status.side_effect = [self.status_payload(), self.status_payload()]
        self.client.configure.return_value = {"id": "rid", "executions": 0}
        self.client.rule.side_effect = chaos_runner.ProbeError(0, "reset")
        self.client.remove.return_value = {"removed": True}
        runner.fuse_op = mock.Mock(side_effect=[
            {"ok": False, "errno": 5}, {"ok": False, "errno": 2}])
        runner.verify_baseline = mock.Mock(return_value=(True, ""))
        runner.verify_recovery_write = mock.Mock(return_value=(True, "size=32768"))
        clock = FakeClock()
        with mock.patch("lanes.chaos_runner.time.monotonic", clock.monotonic), \
                mock.patch("lanes.chaos_runner.time.sleep", clock.sleep):
            runner.scenario_fault_failpoint()
        self.assertNotIn("rule", runner.evidence)
        self.assertEqual(runner.reason, "fault_not_reached")

    def test_remove_rule_variants(self):
        runner = self.runner
        runner.state_flags.update({"rule_installed": True, "rule_id": "rid",
                                   "rule_endpoint": "master_web"})
        self.client.remove.return_value = {"removed": True}
        self.client.status.return_value = {"rules": [{"id": "rid"}]}
        self.assertFalse(runner._remove_rule_and_verify(self.client, "rid"))
        self.assertIn("rule_id", runner.state_flags)
        checks = {c["name"]: c for c in runner.checks}
        self.assertFalse(checks["rule_removed"]["ok"])
        self.assertIn("remaining=rid", checks["rule_removed"]["detail"])
        self.client.remove.side_effect = chaos_runner.ProbeError(0, "gone")
        self.client.status.return_value = {"rules": []}
        runner.checks = []
        self.assertTrue(runner._remove_rule_and_verify(self.client, "rid"))
        self.assertEqual(runner.state_flags, {})
        self.assertIn("rule_remove_failed", [e["event"] for e in runner.timeline])
        self.client.remove.side_effect = None
        self.client.remove.return_value = {"removed": False}
        runner.state_flags.update({"rule_installed": True, "rule_id": "rid",
                                   "rule_endpoint": "master_web"})
        self.client.status.side_effect = chaos_runner.ProbeError(500, "boom")
        runner.checks = []
        self.assertFalse(runner._remove_rule_and_verify(self.client, "rid"))
        checks = {c["name"]: c for c in runner.checks}
        self.assertIn("status failed: boom", checks["rule_removed"]["detail"])

    def test_check_target_state_variants(self):
        runner = self.runner
        runner.fuse_op = mock.Mock(return_value={"ok": False, "errno": 2})
        with self.assertRaises(chaos_runner.ScenarioError) as raised:
            runner._check_target_state("weird")
        self.assertEqual(raised.exception.check, "target_state_expected")
        runner._check_target_state(None)
        runner.checks = []
        runner._check_target_state("absent")
        self.assertTrue(runner.checks[-1]["ok"])
        runner.checks = []
        runner.fuse_op = mock.Mock(return_value={"ok": True, "is_dir": True})
        runner._check_target_state("present")
        self.assertTrue(runner.checks[-1]["ok"])
        self.assertTrue(runner.evidence["target"]["is_dir"])
        runner.checks = []
        runner.fuse_op = mock.Mock(return_value={"ok": True, "is_dir": False})
        runner._check_target_state("present")
        self.assertFalse(runner.checks[-1]["ok"])
        runner.checks = []
        runner.fuse_op = mock.Mock(return_value={"ok": True, "is_dir": False})
        runner._check_target_state("absent")
        self.assertFalse(runner.checks[-1]["ok"])

    def test_restart_component_success_and_failure(self):
        runner = self.runner
        runner.helper.action.return_value = {
            "ok": True, "old_pid": 10, "process": {"pid": 20}}
        result = runner._restart_component("master", timeout=30)
        runner.helper.action.assert_called_with(
            {"action": "restart", "target": "master"}, timeout=30)
        self.assertEqual(result["old_pid"], 10)
        self.assertEqual(runner.evidence["restarts"],
                         [{"component": "master", "old_pid": 10, "new_pid": 20}])
        self.assertEqual(runner.checks[-1]["name"], "component_restarted")
        self.assertTrue(runner.checks[-1]["ok"])
        self.assertEqual([e["event"] for e in runner.timeline],
                         ["restart_start", "restart_done"])
        runner.helper.action.side_effect = chaos_runner.ProbeError(500, "boom")
        with self.assertRaises(chaos_runner.ScenarioError) as raised:
            runner._restart_component("worker")
        self.assertEqual(raised.exception.status, "failed")
        self.assertEqual(raised.exception.reason, "recovery_failed")
        self.assertEqual(raised.exception.check, "component_restarted")

    def test_crash_evidence_and_recovery(self):
        runner = self.runner
        runner.scenario = {
            "id": "master-journal-crash",
            "fault": {
                "kind": "failpoint", "component": "master",
                "endpoint": "master_web", "rule_id": "rid",
                "point": "master.journal.before_enqueue",
                "trigger": {"after": 0, "max_hits": 1, "probability": 1.0},
                "action": {"type": "crash"},
            },
            "expect": {"trigger": "crash", "target_state": "absent"},
        }
        payload = self.status_payload(
            actions=["crash"],
            points=[{"name": "master.journal.before_enqueue",
                     "actions": ["crash"]}])
        self.client.status.side_effect = [payload, self.status_payload()]
        self.client.configure.return_value = {"id": "rid", "executions": 0}
        self.client.remove.return_value = {"removed": True}
        marker = "[curvine-fault] crash action executed for rule rid"
        audit = {
            "processes": [{"name": "master", "alive": False, "state": "Z",
                           "pid": 10}],
            "crash_markers": {"master": [marker]},
        }
        runner.helper.audit.return_value = audit
        runner.helper.action.return_value = {
            "ok": True, "old_pid": 10, "process": {"pid": 20}}
        runner.fuse_op = mock.Mock(side_effect=[
            {"ok": True, "elapsed_ms": 50}, {"ok": False, "errno": 2}])
        runner.wait_baseline_recovered = mock.Mock(return_value=(True, "ok"))
        runner.verify_recovery_write = mock.Mock(return_value=(True, "size=32768"))
        runner.scenario_fault_failpoint()
        self.client.rule.assert_not_called()
        self.assertEqual(runner.evidence["crash"],
                         {"component": "master", "marker_matched": True,
                          "process_dead": True, "rule_id": "rid"})
        self.assertTrue(runner.evidence["trigger"]["crash_expected"])
        self.assertEqual(runner.evidence["process_state"], audit["processes"][0])
        self.assertEqual(runner.evidence["restarts"],
                         [{"component": "master", "old_pid": 10, "new_pid": 20}])
        checks = {c["name"]: c["ok"] for c in runner.checks}
        self.assertTrue(checks["crash_marker"])
        self.assertTrue(checks["process_dead"])
        self.assertTrue(checks["component_restarted"])
        self.assertTrue(checks["baseline_intact"])
        # A marker for another component does not match the master.
        runner.helper.audit.return_value = {
            "processes": [{"name": "master", "alive": True}],
            "crash_markers": {"worker": [marker]}}
        runner.checks = []
        runner.status = None
        runner.reason = None
        clock = FakeClock()
        with mock.patch("lanes.chaos_runner.time.monotonic", clock.monotonic), \
                mock.patch("lanes.chaos_runner.time.sleep", clock.sleep):
            runner._crash_evidence(self.client, "rid", "master")
        self.assertFalse(runner.evidence["crash"]["marker_matched"])
        self.assertFalse(runner.evidence["crash"]["process_dead"])
        self.assertEqual(runner.status, "failed")
        self.assertEqual(runner.reason, "fault_not_reached")
        # Audit probe errors are swallowed while polling.
        runner.helper.audit.side_effect = chaos_runner.ProbeError(0, "down")
        runner.helper.audit.return_value = None
        runner.status = None
        runner.reason = None
        runner.checks = []
        runner.evidence.pop("process_state", None)
        clock = FakeClock()
        with mock.patch("lanes.chaos_runner.time.monotonic", clock.monotonic), \
                mock.patch("lanes.chaos_runner.time.sleep", clock.sleep):
            runner._crash_evidence(self.client, "rid", "master")
        self.assertFalse(runner.evidence["crash"]["marker_matched"])
        self.assertNotIn("process_state", runner.evidence)


class RunnerProcessTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.runner = chaos_runner.ScenarioRunner({"RUNS_DIR": str(self.root / "runs")})
        self.runner.log = lambda *args, **kwargs: None
        self.runner.deadline = 10 ** 9
        self.runner.helper = mock.Mock()

    def kill_scenario(self):
        return {"id": "master-kill-restart",
                "fault": {"kind": "process", "component": "master",
                          "operation": "kill", "signal": "SIGKILL"}}

    def pause_scenario(self):
        return {"id": "master-pause-resume",
                "fault": {"kind": "process", "component": "master",
                          "operation": "pause"}}

    def audit(self, alive=True, state="S", reachable=True):
        return {
            "processes": [{"name": "master", "alive": alive, "state": state,
                           "pid": 10}],
            "endpoints": {"master_rpc": {"reachable": reachable},
                          "worker_rpc": {"reachable": True}},
        }

    def test_validation_unsupported_process_fault(self):
        for fault in ({"component": "fuse", "operation": "kill"},
                      {"component": "master", "operation": "restart"},
                      {"component": "worker", "operation": None}):
            self.runner.scenario = {"id": "x", "fault": dict(fault, kind="process")}
            with self.assertRaises(chaos_runner.ScenarioError) as raised:
                self.runner._scenario_process()
            self.assertEqual(raised.exception.status, "blocked")
            self.assertEqual(raised.exception.reason, "environment_unsupported")
            self.assertIn("unsupported process fault", raised.exception.message)

    def test_kill_success(self):
        runner = self.runner
        runner.scenario = self.kill_scenario()
        runner.helper.action.side_effect = [
            {"ok": True, "signal": "SIGKILL", "pid": 10, "pgid": 10,
             "state": "S", "alive": True},
            {"ok": True, "old_pid": 10, "process": {"pid": 20}},
        ]
        runner.helper.audit.side_effect = [
            self.audit(alive=False, state="Z"), self.audit()]
        runner.wait_baseline_recovered = mock.Mock(return_value=(True, "ok"))
        runner.verify_recovery_write = mock.Mock(return_value=(True, "size=32768"))
        runner._scenario_process()
        calls = runner.helper.action.call_args_list
        self.assertEqual(calls[0], mock.call(
            {"action": "kill", "target": "master", "signal": "SIGKILL"}, timeout=15))
        self.assertEqual(calls[1], mock.call(
            {"action": "restart", "target": "master"}, timeout=210))
        self.assertEqual(runner.evidence["injection"],
                         {"action": "kill", "target": "master", "signal": "SIGKILL",
                          "pid": 10, "pgid": 10, "state": "S", "alive": True})
        self.assertEqual(runner.evidence["operation_observed"], "process_dead")
        self.assertEqual(runner.evidence["process_state"],
                         {"name": "master", "alive": False, "state": "Z", "pid": 10})
        self.assertEqual(runner.evidence["restarts"],
                         [{"component": "master", "old_pid": 10, "new_pid": 20}])
        checks = {c["name"]: c["ok"] for c in runner.checks}
        self.assertTrue(checks["fault_action_ok"])
        self.assertTrue(checks["operation_observed"])
        self.assertTrue(checks["component_restarted"])
        self.assertTrue(checks["component_alive_after_recovery"])
        self.assertTrue(checks["endpoint_reachable_after_recovery"])
        self.assertTrue(checks["baseline_intact"])
        self.assertTrue(checks["recovery_write"])
        self.assertEqual(runner.state_flags, {})
        self.assertEqual(runner.environment_full["server_final"],
                         self.audit())

    def test_kill_signal_default_and_injection_errors(self):
        runner = self.runner
        runner.scenario = self.kill_scenario()
        runner.scenario["fault"].pop("signal")
        runner.helper.action.return_value = {"ok": True, "pid": 10, "pgid": 10,
                                             "signal": "SIGKILL", "state": "S",
                                             "alive": True}
        runner.helper.audit.return_value = self.audit(alive=False, state="Z")
        runner.wait_baseline_recovered = mock.Mock(return_value=(True, "ok"))
        runner.verify_recovery_write = mock.Mock(return_value=(True, "size=32768"))
        runner._scenario_process()
        runner.helper.action.assert_any_call(
            {"action": "kill", "target": "master", "signal": "SIGKILL"}, timeout=15)
        for error in (chaos_runner.ProbeError(500, "boom"), None):
            runner.helper.action.reset_mock()
            runner.helper.action.side_effect = error
            runner.evidence.clear()
            runner.checks = []
            if error is None:
                runner.helper.action.side_effect = None
                runner.helper.action.return_value = {"ok": False}
            with self.assertRaises(chaos_runner.ScenarioError) as raised:
                runner._scenario_process()
            self.assertEqual(raised.exception.status, "failed")
            self.assertEqual(raised.exception.reason, "fault_not_reached")
            self.assertEqual(raised.exception.check, "fault_action_ok")

    def test_kill_wait_timeout_still_recovers(self):
        runner = self.runner
        runner.scenario = self.kill_scenario()
        runner.helper.action.return_value = {
            "ok": True, "signal": "SIGKILL", "pid": 10, "pgid": 10,
            "state": "S", "alive": True}
        runner.helper.action.side_effect = [
            {"ok": True, "signal": "SIGKILL", "pid": 10, "pgid": 10,
             "state": "S", "alive": True},
            {"ok": True, "old_pid": 10, "process": {"pid": 20}},
        ]
        runner.helper.audit.return_value = self.audit()
        runner.wait_baseline_recovered = mock.Mock(return_value=(True, "ok"))
        runner.verify_recovery_write = mock.Mock(return_value=(True, "size=32768"))
        clock = FakeClock()
        with mock.patch("lanes.chaos_runner.time.monotonic", clock.monotonic), \
                mock.patch("lanes.chaos_runner.time.sleep", clock.sleep):
            runner._scenario_process()
        self.assertEqual(runner.evidence["operation_observed"], "timeout")
        checks = {c["name"]: c["ok"] for c in runner.checks}
        self.assertFalse(checks["operation_observed"])
        self.assertTrue(checks["component_restarted"])
        self.assertEqual(runner.state_flags, {})

    def test_pause_success(self):
        runner = self.runner
        runner.scenario = self.pause_scenario()
        runner.helper.action.side_effect = [
            {"ok": True, "signal": "SIGSTOP", "pid": 10, "pgid": 10,
             "state": "T", "alive": True},
            {"ok": True},
        ]
        runner.helper.audit.side_effect = [
            self.audit(state="T"), self.audit(state="S"), self.audit(state="S")]
        runner.wait_baseline_recovered = mock.Mock(return_value=(True, "ok"))
        runner.verify_recovery_write = mock.Mock(return_value=(True, "size=32768"))
        runner._scenario_process()
        calls = runner.helper.action.call_args_list
        self.assertEqual(calls[0], mock.call(
            {"action": "pause", "target": "master"}, timeout=15))
        self.assertEqual(calls[1], mock.call(
            {"action": "resume", "target": "master"}, timeout=15))
        self.assertEqual(runner.evidence["injection"]["action"], "pause")
        self.assertEqual(runner.evidence["operation_observed"], "process_stopped")
        self.assertEqual(runner.evidence["process_state"]["state"], "S")
        checks = {c["name"]: c["ok"] for c in runner.checks}
        self.assertTrue(checks["fault_action_ok"])
        self.assertTrue(checks["operation_observed"])
        self.assertTrue(checks["process_resumed"])
        self.assertTrue(checks["component_alive_after_recovery"])
        self.assertEqual(runner.state_flags, {})
        events = [e["event"] for e in runner.timeline]
        self.assertIn("inject_pause", events)
        self.assertIn("inject_resume", events)

    def test_pause_resume_failures(self):
        runner = self.runner
        runner.scenario = self.pause_scenario()
        runner.helper.action.side_effect = None
        for second, expected in (
                (chaos_runner.ProbeError(500, "boom"), "resume failed: boom"),
                ({"ok": False}, "resume action returned failure")):
            runner.helper.action.reset_mock()
            runner.checks = []
            runner.evidence.clear()
            runner.helper.action.side_effect = [{"ok": True, "pid": 10}, second]
            runner.helper.audit.return_value = self.audit(state="T")
            clock = FakeClock()
            with mock.patch("lanes.chaos_runner.time.monotonic", clock.monotonic), \
                    mock.patch("lanes.chaos_runner.time.sleep", clock.sleep):
                with self.assertRaises(chaos_runner.ScenarioError) as raised:
                    runner._scenario_process()
            self.assertEqual(raised.exception.status, "failed")
            self.assertEqual(raised.exception.reason, "recovery_failed")
            self.assertEqual(raised.exception.check, "process_resumed")
            if expected:
                self.assertIn(expected, raised.exception.message)
        self.assertEqual(runner.state_flags.get("paused_component"), "master")

    def test_pause_resume_state_not_running(self):
        runner = self.runner
        runner.scenario = self.pause_scenario()
        runner.helper.action.side_effect = [
            {"ok": True, "pid": 10}, {"ok": True}]
        runner.helper.audit.return_value = self.audit(state="T")
        clock = FakeClock()
        with mock.patch("lanes.chaos_runner.time.monotonic", clock.monotonic), \
                mock.patch("lanes.chaos_runner.time.sleep", clock.sleep):
            with self.assertRaises(chaos_runner.ScenarioError) as raised:
                runner._scenario_process()
        self.assertEqual(raised.exception.status, "failed")
        self.assertEqual(raised.exception.reason, "recovery_failed")
        self.assertEqual(raised.exception.check, "process_resumed")
        self.assertIn("did not leave stopped state", raised.exception.message)

    def test_pause_observed_timeout_then_resume_ok(self):
        runner = self.runner
        runner.scenario = self.pause_scenario()
        runner.helper.action.side_effect = [
            {"ok": True, "signal": "SIGSTOP", "pid": 10},
            {"ok": True}]
        runner.helper.audit.side_effect = None
        runner.helper.audit.return_value = self.audit(state="S")
        runner.wait_baseline_recovered = mock.Mock(return_value=(True, "ok"))
        runner.verify_recovery_write = mock.Mock(return_value=(True, "size=32768"))
        clock = FakeClock()
        with mock.patch("lanes.chaos_runner.time.monotonic", clock.monotonic), \
                mock.patch("lanes.chaos_runner.time.sleep", clock.sleep):
            runner._scenario_process()
        self.assertEqual(runner.evidence["operation_observed"], "timeout")
        checks = {c["name"]: c["ok"] for c in runner.checks}
        self.assertFalse(checks["operation_observed"])
        self.assertTrue(checks["process_resumed"])

    def test_wait_process_helpers_swallow_probe_errors(self):
        runner = self.runner
        runner.helper.audit.side_effect = chaos_runner.ProbeError(0, "down")
        clock = FakeClock()
        with mock.patch("lanes.chaos_runner.time.monotonic", clock.monotonic), \
                mock.patch("lanes.chaos_runner.time.sleep", clock.sleep):
            self.assertEqual(runner._wait_process_dead("master", timeout=1), "timeout")
            self.assertEqual(runner._wait_process_stopped("master", True, timeout=1),
                             "timeout")
            self.assertEqual(runner._wait_process_stopped("master", False, timeout=1),
                             "timeout")
        self.assertIsNone(runner.evidence["process_state"])


class RunnerFillTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.runner = chaos_runner.ScenarioRunner({"RUNS_DIR": str(self.root / "runs")})
        self.runner.log = lambda *args, **kwargs: None
        self.runner.deadline = 10 ** 9
        self.runner.helper = mock.Mock()
        self.runner.scenario = {
            "id": "worker-fill-cleanup",
            "fault": {"kind": "fill", "target": "worker_data", "size_mb": 2}}

    def initial(self, **overrides):
        data = {
            "fill": [],
            "disk": {"worker_data": {"free": 10_000_000_000}},
            "processes": [{"name": "worker", "alive": True, "state": "S"}],
        }
        data.update(overrides)
        return data

    def during(self, **overrides):
        data = {
            "fill": [{"target": "worker_data", "size": 2 * 1024 * 1024}],
            "disk": {"worker_data": {"free": 9_000_000_000}},
            "processes": [{"name": "worker", "alive": True, "state": "S"}],
        }
        data.update(overrides)
        return data

    def prepare(self, initial=None, during=None, final=None):
        runner = self.runner
        runner.initial_audit = initial if initial is not None else self.initial()
        runner.helper.audit.side_effect = [
            during if during is not None else self.during(),
            final if final is not None else self.initial(),
        ]
        runner.helper.action.side_effect = None
        runner.helper.action.return_value = {"ok": True, "bytes": 2 * 1024 * 1024}
        runner.wait_baseline_recovered = mock.Mock(return_value=(True, "ok"))
        runner.verify_baseline = mock.Mock(return_value=(True, ""))
        runner.verify_recovery_write = mock.Mock(return_value=(True, "size=32768"))
        runner.checks = []
        runner.evidence = {}
        runner.timeline = []
        runner.phase = "init"
        runner.state_flags = {}
        runner.environment_full = {}
        runner.final_audit = None
        return runner

    def test_fill_validation(self):
        runner = self.runner
        for fault in ({"target": "bad", "size_mb": 1},
                      {"target": "meta", "size_mb": 0},
                      {"target": "meta", "size_mb": -1},
                      {"target": "meta", "size_mb": 2049},
                      {"target": "meta", "size_mb": True},
                      {"target": "meta", "size_mb": "1"},
                      {"target": "meta", "size_mb": 1.0}):
            runner.scenario = {"id": "x", "fault": dict(fault, kind="fill")}
            with self.assertRaises(chaos_runner.ScenarioError) as raised:
                runner.scenario_fill()
            self.assertEqual(raised.exception.status, "blocked")
            self.assertEqual(raised.exception.reason, "environment_unsupported")
            self.assertIn("unsupported fill fault definition", raised.exception.message)

    def test_stale_fill_blocks(self):
        runner = self.prepare(initial=self.initial(
            fill=[{"target": "worker_data", "size": 1}]))
        with self.assertRaises(chaos_runner.ScenarioError) as raised:
            runner.scenario_fill()
        self.assertEqual(raised.exception.status, "blocked")
        self.assertEqual(raised.exception.check, "fill_target_clean")
        self.assertIn("stale fill file", raised.exception.message)
        self.assertFalse(runner.checks[-1]["ok"])
        runner.helper.action.assert_not_called()

    def test_fill_success_flow(self):
        runner = self.prepare()
        runner.scenario_fill()
        calls = runner.helper.action.call_args_list
        self.assertEqual(calls[0], mock.call(
            {"action": "fill", "target": "worker_data", "size_mb": 2}, timeout=60))
        self.assertEqual(calls[1], mock.call(
            {"action": "clean_fill", "target": "worker_data"}, timeout=30))
        self.assertEqual(runner.evidence["injection"],
                         {"action": "fill", "target": "worker_data",
                          "bytes": 2 * 1024 * 1024, "size_mb": 2})
        self.assertEqual(runner.evidence["fill"], {
            "present": True,
            "files": [{"target": "worker_data", "size": 2 * 1024 * 1024}],
            "disk_before_free": 10_000_000_000,
            "disk_during_free": 9_000_000_000,
            "disk_after_clean_free": 10_000_000_000,
            "disk_delta_bytes": 0,
        })
        checks = {c["name"]: c["ok"] for c in runner.checks}
        self.assertTrue(all(checks.values()), checks)
        self.assertEqual(set(checks), {
            "fill_target_clean", "fault_action_ok", "operation_observed",
            "worker_alive_during_fill", "baseline_intact_during_fill",
            "fill_cleaned", "fill_file_absent", "disk_space_released",
            "baseline_intact", "recovery_write"})
        self.assertEqual(runner.state_flags, {})
        self.assertEqual(runner.final_audit, self.initial())
        self.assertEqual(runner.environment_full["server_during_fill"],
                         self.during())
        self.assertEqual(runner.phase, "recover")

    def test_fill_uses_helper_audit_when_no_initial_audit(self):
        runner = self.prepare()
        runner.initial_audit = None
        runner.helper.audit.side_effect = [
            self.initial(), self.during(), self.initial()]
        runner.scenario_fill()
        self.assertEqual(runner.helper.audit.call_count, 3)

    def test_fill_action_error_classification(self):
        for error, status, reason in (
                (chaos_runner.ProbeError(400, "bad"), "blocked",
                 "environment_unsupported"),
                (chaos_runner.ProbeError(409, "full"), "blocked",
                 "environment_unsupported"),
                (chaos_runner.ProbeError(500, "oops"), "failed",
                 "fault_not_reached"),
                (chaos_runner.ProbeError(0, "refused"), "failed",
                 "fault_not_reached")):
            runner = self.prepare()
            runner.helper.action.side_effect = error
            with self.assertRaises(chaos_runner.ScenarioError) as raised:
                runner.scenario_fill()
            self.assertEqual(raised.exception.status, status)
            self.assertEqual(raised.exception.reason, reason)
            self.assertEqual(raised.exception.check, "fault_action_ok")
            self.assertIn("fill action failed", raised.exception.message)
        runner = self.prepare()
        runner.helper.action.return_value = {"ok": False}
        with self.assertRaises(chaos_runner.ScenarioError) as raised:
            runner.scenario_fill()
        self.assertEqual(raised.exception.status, "failed")
        self.assertEqual(raised.exception.reason, "fault_not_reached")
        self.assertFalse(runner.checks[-1]["ok"])

    def test_fill_observation_and_recovery_failures(self):
        # Wrong size during fill and dead worker.
        runner = self.prepare(during=self.during(
            fill=[{"target": "worker_data", "size": 1}],
            processes=[{"name": "worker", "alive": False, "state": "Z"}]))
        runner.scenario_fill()
        checks = {c["name"]: c["ok"] for c in runner.checks}
        self.assertFalse(checks["operation_observed"])
        self.assertFalse(checks["worker_alive_during_fill"])
        # Baseline corrupt during fill.
        runner = self.prepare()
        runner.verify_baseline.side_effect = [(False, "bad"), (True, "")]
        runner.scenario_fill()
        checks = {c["name"]: c["ok"] for c in runner.checks}
        self.assertFalse(checks["baseline_intact_during_fill"])
        # Fill file remains and disk space does not release.
        runner = self.prepare(final=self.initial(
            fill=[{"target": "worker_data", "size": 2 * 1024 * 1024}],
            disk={"worker_data": {"free": 1_000_000_000}}))
        runner.fill_release_timeout = 0
        runner.scenario_fill()
        checks = {c["name"]: c["ok"] for c in runner.checks}
        self.assertFalse(checks["fill_file_absent"])
        self.assertFalse(checks["disk_space_released"])
        self.assertEqual(runner.evidence["fill"]["disk_delta_bytes"],
                         1_000_000_000 - 10_000_000_000)
        # Non-integer disk values skip the release check.
        runner = self.prepare(final=self.initial(
            disk={"worker_data": {"free": None}}))
        runner.scenario_fill()
        self.assertNotIn("disk_space_released",
                         {c["name"] for c in runner.checks})
        self.assertIsNone(runner.evidence["fill"]["disk_delta_bytes"])

    def test_fill_waits_for_delayed_disk_release(self):
        runner = self.prepare(final=self.initial(
            disk={"worker_data": {"free": 9_000_000_000}}))
        runner.helper.audit.side_effect = [
            self.during(),
            self.initial(disk={"worker_data": {"free": 9_000_000_000}}),
            self.initial(),
        ]
        runner.fill_release_timeout = 1
        with mock.patch.object(chaos_runner.time, "sleep") as sleep:
            runner.scenario_fill()
        sleep.assert_called_once_with(0.2)
        self.assertEqual(runner.helper.audit.call_count, 3)
        checks = {c["name"]: c["ok"] for c in runner.checks}
        self.assertTrue(checks["disk_space_released"], checks)
        self.assertEqual(runner.evidence["fill"]["disk_after_clean_free"],
                         10_000_000_000)
        self.assertEqual(runner.evidence["fill"]["disk_delta_bytes"], 0)

    def test_fill_clean_errors_keep_flag(self):
        runner = self.prepare()
        runner.helper.action.side_effect = [
            {"ok": True, "bytes": 1}, chaos_runner.ProbeError(500, "boom")]
        with self.assertRaises(chaos_runner.ScenarioError) as raised:
            runner.scenario_fill()
        self.assertEqual(raised.exception.status, "failed")
        self.assertEqual(raised.exception.reason, "cleanup_failed")
        self.assertEqual(raised.exception.check, "fill_cleaned")
        self.assertEqual(runner.state_flags.get("fill_target"), "worker_data")
        runner = self.prepare()
        runner.helper.action.side_effect = [
            {"ok": True, "bytes": 1}, {"ok": False, "removed": []}]
        runner.scenario_fill()
        checks = {c["name"]: c["ok"] for c in runner.checks}
        self.assertFalse(checks["fill_cleaned"])
        self.assertEqual(runner.state_flags.get("fill_target"), "worker_data")


class RunnerFuseTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.work = self.root / "work"
        for name in ("meta", "journal", "data", "logs"):
            (self.work / name).mkdir(parents=True)
        self.manifest_path = write_json(self.root / "manifest.json",
                                        manifest_data(self.work))
        self.runner = chaos_runner.ScenarioRunner({"RUNS_DIR": str(self.root / "runs")})
        self.runner.log = lambda *args, **kwargs: None
        self.runner.deadline = 10 ** 9
        self.runner.manifest, self.runner.ports = manifest_mod.load(
            str(self.manifest_path))
        self.runner.ports = manifest_mod.derive_ports(self.runner.manifest) \
            if hasattr(manifest_mod, "derive_ports") else self.runner.ports
        self.runner.topology = {"role": "client", "master_host": "192.0.2.10",
                                "worker_host": "192.0.2.10",
                                "client_host": "192.0.2.11"}
        self.runner.scenario = {
            "id": "fuse-kill-restart",
            "fault": {"kind": "fuse", "component": "fuse",
                      "operation": "kill", "signal": "SIGKILL"}}
        self.cluster = {"processes": [{"name": "fuse", "pid": 10, "pgid": 10}]}

    def test_validation_and_cluster_errors(self):
        runner = self.runner
        saved = json.loads(json.dumps(runner.scenario))
        for fault in ({"component": "master", "operation": "kill"},
                      {"component": "fuse", "operation": "restart"}):
            runner.scenario["fault"] = dict(fault, kind="fuse")
            with self.assertRaises(chaos_runner.ScenarioError) as raised:
                runner.scenario_fuse()
            self.assertEqual(raised.exception.status, "blocked")
            self.assertIn("unsupported fuse fault definition", raised.exception.message)
        runner.scenario = saved
        with mock.patch.object(lifecycle, "read_cluster", return_value=None):
            with self.assertRaises(chaos_runner.ScenarioError) as raised:
                runner.scenario_fuse()
        self.assertEqual(raised.exception.status, "blocked")
        self.assertIn("cluster.json is absent", raised.exception.message)
        for cluster in ({"processes": []},
                        {"processes": [{"name": "master", "pid": 10}]},
                        {"processes": None}):
            with mock.patch.object(lifecycle, "read_cluster", return_value=cluster):
                with self.assertRaises(chaos_runner.ScenarioError) as raised:
                    runner.scenario_fuse()
            self.assertIn("fuse process is not recorded", raised.exception.message)
        for proc in ({"name": "fuse", "pid": "x"},
                     {"name": "fuse", "pid": True, "pgid": 2},
                     {"name": "fuse", "pid": 1, "pgid": 2},
                     {"name": "fuse", "pid": 2, "pgid": 1},
                     {"name": "fuse", "pid": -5, "pgid": 2},
                     {"name": "fuse", "pid": 2, "pgid": -5}):
            with mock.patch.object(lifecycle, "read_cluster",
                                   return_value={"processes": [proc]}):
                with self.assertRaises(chaos_runner.ScenarioError) as raised:
                    runner.scenario_fuse()
            self.assertEqual(raised.exception.status, "blocked")
            self.assertIn("fuse pid is not safe to signal", raised.exception.message)

    def test_comm_mismatch_blocks(self):
        runner = self.runner
        with mock.patch.object(lifecycle, "read_cluster", return_value=self.cluster), \
                mock.patch.object(chaos_runner, "proc_comm", return_value="other"):
            with self.assertRaises(chaos_runner.ScenarioError) as raised:
                runner.scenario_fuse()
        self.assertEqual(raised.exception.status, "blocked")
        self.assertEqual(raised.exception.check, "fuse_process_identified")
        self.assertFalse(runner.checks[-1]["ok"])
        self.assertIn("comm=other", runner.checks[-1]["detail"])

    def test_success(self):
        runner = self.runner
        restarted = {"old_pid": 10, "process": {"pid": 20}}
        with mock.patch.object(lifecycle, "read_cluster", return_value=self.cluster), \
                mock.patch.object(chaos_runner, "proc_comm", return_value="curvine-fuse"), \
                mock.patch.object(chaos_runner.os, "killpg") as killpg, \
                mock.patch.object(chaos_runner, "proc_state", return_value=""), \
                mock.patch.object(lifecycle, "restart_fuse",
                                  return_value=restarted) as restart:
            runner.wait_baseline_recovered = mock.Mock(return_value=(True, "ok"))
            runner.verify_recovery_write = mock.Mock(return_value=(True, "size=32768"))
            runner.scenario_fuse()
        killpg.assert_called_once_with(10, signal.SIGKILL)
        args, kwargs = restart.call_args
        self.assertEqual(args, (runner.manifest, runner.ports))
        self.assertEqual(kwargs["topology"], runner.topology)
        self.assertTrue(callable(kwargs["log"]))
        self.assertEqual(runner.evidence["restarts"],
                         [{"component": "fuse", "old_pid": 10, "new_pid": 20}])
        self.assertEqual(runner.evidence["injection"],
                         {"action": "kill", "target": "fuse", "old_pid": 10,
                          "state": "gone"})
        self.assertEqual(runner.evidence["operation_observed"], "process_dead")
        checks = {c["name"]: c["ok"] for c in runner.checks}
        self.assertTrue(all(checks.values()))
        self.assertEqual(set(checks), {"fuse_process_identified",
                                       "fault_action_ok", "operation_observed",
                                       "component_restarted", "baseline_intact",
                                       "recovery_write"})
        self.assertNotIn("fuse_killed", runner.state_flags)
        events = [e["event"] for e in runner.timeline]
        self.assertIn("inject_fuse_kill", events)
        self.assertIn("fuse_restart_done", events)

    def test_killpg_error(self):
        runner = self.runner
        with mock.patch.object(lifecycle, "read_cluster", return_value=self.cluster), \
                mock.patch.object(chaos_runner, "proc_comm", return_value="curvine-fuse"), \
                mock.patch.object(chaos_runner.os, "killpg",
                                  side_effect=PermissionError("denied")):
            with self.assertRaises(chaos_runner.ScenarioError) as raised:
                runner.scenario_fuse()
        self.assertEqual(raised.exception.status, "failed")
        self.assertEqual(raised.exception.reason, "fault_not_reached")
        self.assertEqual(raised.exception.check, "fault_action_ok")
        self.assertIn("denied", raised.exception.message)
        self.assertNotIn("fuse_killed", runner.state_flags)

    def test_process_dead_timeout_and_same_pid(self):
        runner = self.runner
        restarted = {"old_pid": 10, "process": {"pid": 10}}
        with mock.patch.object(lifecycle, "read_cluster", return_value=self.cluster), \
                mock.patch.object(chaos_runner, "proc_comm", return_value="curvine-fuse"), \
                mock.patch.object(chaos_runner.os, "killpg"), \
                mock.patch.object(chaos_runner, "proc_state", return_value="S"), \
                mock.patch.object(lifecycle, "restart_fuse",
                                  return_value=restarted):
            runner.wait_baseline_recovered = mock.Mock(return_value=(True, "ok"))
            runner.verify_recovery_write = mock.Mock(return_value=(True, "size=32768"))
            clock = FakeClock()
            with mock.patch("lanes.chaos_runner.time.monotonic", clock.monotonic), \
                    mock.patch("lanes.chaos_runner.time.sleep", clock.sleep):
                runner.scenario_fuse()
        self.assertEqual(runner.evidence["operation_observed"], "timeout")
        self.assertEqual(runner.evidence["injection"]["state"], "S")
        checks = {c["name"]: c["ok"] for c in runner.checks}
        self.assertFalse(checks["operation_observed"])
        self.assertFalse(checks["component_restarted"])
        self.assertNotIn("fuse_killed", runner.state_flags)

    def test_restart_failure(self):
        runner = self.runner
        failure = lifecycle.DeployFailure("mount", "recovery_failed", "boom")
        with mock.patch.object(lifecycle, "read_cluster", return_value=self.cluster), \
                mock.patch.object(chaos_runner, "proc_comm", return_value="curvine-fuse"), \
                mock.patch.object(chaos_runner.os, "killpg"), \
                mock.patch.object(chaos_runner, "proc_state", return_value=""), \
                mock.patch.object(lifecycle, "restart_fuse", side_effect=failure):
            with self.assertRaises(chaos_runner.ScenarioError) as raised:
                runner.scenario_fuse()
        self.assertEqual(raised.exception.status, "failed")
        self.assertEqual(raised.exception.reason, "recovery_failed")
        self.assertEqual(raised.exception.check, "component_restarted")
        self.assertIn("mount/recovery_failed: boom", raised.exception.message)
        self.assertTrue(runner.state_flags.get("fuse_killed"))


class RunnerStatusEnvCleanupTest(unittest.TestCase):
    def make_runner(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        runner = chaos_runner.ScenarioRunner({"RUNS_DIR": str(root / "runs")})
        runner.log = lambda *args, **kwargs: None
        runner.deadline = 10 ** 9
        runner.helper = mock.Mock()
        runner.scenario_root = None
        return runner, root

    def test_finalize_status_cleanup_failure_priority(self):
        runner, _ = self.make_runner()
        runner.cleanup_failures = ["remove_scenario_files"]
        runner.finalize_status()
        self.assertEqual((runner.status, runner.reason), ("failed", "cleanup_failed"))
        for status, expected in (("passed", ("failed", "cleanup_failed")),
                                 (None, ("failed", "cleanup_failed")),
                                 ("failed", ("failed", None)),
                                 ("blocked", ("blocked", None))):
            runner, _ = self.make_runner()
            runner.cleanup_failures = ["x"]
            runner.status = status
            runner.reason = None
            runner.finalize_status()
            self.assertEqual((runner.status, runner.reason), expected)

    def test_finalize_status_passed_and_preserved(self):
        runner, _ = self.make_runner()
        runner.checks = [{"name": "a", "ok": True}]
        runner.finalize_status()
        self.assertEqual((runner.status, runner.reason), ("passed", None))
        runner, _ = self.make_runner()
        runner.status = "failed"
        runner.reason = "custom_existing"
        runner.checks = [{"name": "a", "ok": False}]
        runner.finalize_status()
        self.assertEqual((runner.status, runner.reason),
                         ("failed", "custom_existing"))
        for status in ("invalid", "blocked", "aborted"):
            runner, _ = self.make_runner()
            runner.status = status
            runner.reason = None
            runner.checks = [{"name": "a", "ok": False}]
            runner.finalize_status()
            self.assertEqual((runner.status, runner.reason), (status, None))
        runner, _ = self.make_runner()
        runner.checks = [{"name": "a", "ok": True}]
        runner.status = "aborted"
        runner.reason = "scenario_aborted"
        runner.finalize_status()
        self.assertEqual((runner.status, runner.reason),
                         ("aborted", "scenario_aborted"))

    def test_finalize_status_priority_mapping(self):
        cases = [
            (["fault_hit"], "fault_not_reached"),
            (["fault_point_registered"], "environment_unsupported"),
            (["fault_action_supported"], "environment_unsupported"),
            (["no_preexisting_rule"], "environment_unsupported"),
            (["rule_configured"], "environment_unsupported"),
            (["mount_present"], "environment_unsupported"),
            (["baseline_prepare"], "environment_unsupported"),
            (["steady_state_write"], "environment_unsupported"),
            (["steady_state_baseline"], "environment_unsupported"),
            (["component_initial_alive"], "environment_unsupported"),
            (["server_cluster_ready"], "environment_unsupported"),
            (["fuse_process_identified"], "environment_unsupported"),
            (["operation_observed"], "fault_not_reached"),
            (["crash_marker"], "fault_not_reached"),
            (["process_dead"], "fault_not_reached"),
            (["fault_action_ok"], "fault_not_reached"),
            (["trigger_rejected"], "oracle_safety_violation"),
            (["trigger_succeeded"], "oracle_safety_violation"),
            (["target_state_present"], "oracle_safety_violation"),
            (["target_state_absent"], "oracle_safety_violation"),
            (["baseline_intact"], "oracle_safety_violation"),
            (["baseline_intact_during_fill"], "oracle_safety_violation"),
            (["worker_alive_during_fill"], "oracle_safety_violation"),
            (["fill_target_clean"], "environment_unsupported"),
            (["target_state_expected"], "environment_unsupported"),
            (["component_restarted"], "recovery_failed"),
            (["process_resumed"], "recovery_failed"),
            (["component_alive_after_recovery"], "recovery_failed"),
            (["endpoint_reachable_after_recovery"], "recovery_failed"),
            (["recovery_write"], "recovery_failed"),
            (["rule_removed"], "cleanup_failed"),
            (["fill_cleaned"], "cleanup_failed"),
            (["fill_file_absent"], "cleanup_failed"),
            (["disk_space_released"], "cleanup_failed"),
            (["external_interference"], "external_interference"),
            (["control_helper_ready"], "environment_unsupported"),
            (["unknown_check"], "oracle_safety_violation"),
        ]
        for names, reason in cases:
            runner, _ = self.make_runner()
            runner.checks = [{"name": name, "ok": False} for name in names]
            runner.finalize_status()
            self.assertEqual((runner.status, runner.reason), ("failed", reason), names)
        runner, _ = self.make_runner()
        runner.checks = [{"name": "trigger_rejected", "ok": False},
                         {"name": "fault_hit", "ok": False}]
        runner.finalize_status()
        self.assertEqual(runner.reason, "fault_not_reached")
        runner, _ = self.make_runner()
        runner.checks = [{"name": "fault_hit", "ok": True},
                         {"name": "trigger_rejected", "ok": False}]
        runner.finalize_status()
        self.assertEqual(runner.reason, "oracle_safety_violation")

    def env_audit(self, **overrides):
        data = {
            "boot_id": "boot-1",
            "hostname": "server-1",
            "loadavg": [0.5, 0.4, 0.3],
            "cpu_count": 4,
            "meminfo_kb": {"MemTotal": 1000000, "MemAvailable": 500000},
            "disk": {"work": {"free": 5 * 1024 ** 3}},
            "processes": [{"name": "master", "alive": True, "state": "S"}],
            "cluster_state": "ready",
            "fill": [],
            "crash_markers": {"master": [], "worker": []},
        }
        data.update(overrides)
        return data

    def client_env(self, **overrides):
        data = {"loadavg": [0.2, 0.1, 0.1], "cpu_count": 4,
                "meminfo_kb": {"MemTotal": 1000000, "MemAvailable": 500000}}
        data.update(overrides)
        return data

    def test_observe_environment_clean_and_fetch(self):
        runner, _ = self.make_runner()
        runner.observe_environment()
        self.assertNotIn("environment_summary", runner.__dict__)
        runner.initial_audit = self.env_audit()
        runner.environment_full = {"server_initial": runner.initial_audit}
        runner.helper.last_skew_ms = 100
        runner.helper.audit.return_value = self.env_audit()
        with mock.patch.object(chaos_runner, "client_snapshot",
                               return_value=self.client_env()):
            runner.observe_environment()
        runner.helper.audit.assert_called_with(timeout=5)
        self.assertEqual(runner.final_audit, self.env_audit())
        self.assertEqual(runner.environment_full["server_final"], self.env_audit())
        self.assertEqual(runner.environment_full["client_final"], self.client_env())
        summary = runner.environment_summary
        self.assertEqual(summary, {
            "server_clock_skew_ms": 100,
            "server_boot_id_changed": False,
            "server_hostname_changed": False,
            "server_load1": 0.5,
            "server_cpu_count": 4,
            "server_mem_available_kb": 500000,
            "server_work_disk_free": 5 * 1024 ** 3,
            "interference_count": 0,
        })
        self.assertEqual(runner.interference, [])
        self.assertEqual(runner.checks, [])
        self.assertIsNone(runner.status)

    def test_observe_environment_audit_unavailable(self):
        runner, _ = self.make_runner()
        runner.initial_audit = self.env_audit()
        runner.environment_full = {}
        runner.helper.audit.side_effect = chaos_runner.ProbeError(0, "refused")
        runner.observe_environment()
        self.assertEqual(runner.interference, [{
            "kind": "audit_unavailable_final", "severity": "warning",
            "detail": "refused"}])
        self.assertFalse(hasattr(runner, "environment_summary"))
        self.assertNotIn("interference_count", runner.environment_full)

    def test_observe_environment_warnings(self):
        runner, _ = self.make_runner()
        initial = self.env_audit()
        runner.initial_audit = initial
        runner.final_audit = self.env_audit(
            hostname="server-2", boot_id="boot-2",
            loadavg=[9.0, 0.1, 0.1], cpu_count=2,
            meminfo_kb={"MemTotal": 1000000, "MemAvailable": 50000},
            disk={"work": {"free": 100}})
        runner.environment_full = {}
        runner.helper.last_skew_ms = 6000
        with mock.patch.object(chaos_runner, "client_snapshot",
                               return_value=self.client_env(
                                   loadavg=[10.0, 0.1, 0.1],
                                   cpu_count=2,
                                   meminfo_kb={"MemTotal": 100, "MemAvailable": 5})):
            runner.observe_environment()
        kinds = [(i["kind"], i["severity"]) for i in runner.interference]
        self.assertEqual(kinds, [
            ("server_boot_id_changed", "critical"),
            ("server_hostname_changed", "warning"),
            ("server_clock_skew", "warning"),
            ("server_load_high", "warning"),
            ("server_memory_low", "warning"),
            ("server_disk_low", "warning"),
            ("client_load_high", "warning"),
            ("client_memory_low", "warning"),
        ])
        self.assertEqual(runner.environment_summary["interference_count"], 8)
        self.assertEqual((runner.status, runner.reason),
                         ("invalid", "external_interference"))
        self.assertEqual(runner.checks[-1]["name"], "external_interference")
        self.assertFalse(runner.checks[-1]["ok"])
        self.assertIn("server_boot_id_changed", runner.checks[-1]["detail"])

    def test_observe_environment_warnings_only_keep_status(self):
        runner, _ = self.make_runner()
        runner.initial_audit = self.env_audit()
        runner.final_audit = self.env_audit(loadavg=[9.0, 0, 0], cpu_count=2)
        runner.environment_full = {}
        runner.helper.last_skew_ms = None
        runner.status = "passed"
        with mock.patch.object(chaos_runner, "client_snapshot",
                               return_value=self.client_env()):
            runner.observe_environment()
        self.assertEqual((runner.status, runner.reason), ("passed", None))
        self.assertEqual(runner.checks[-1]["name"], "external_interference")
        self.assertTrue(runner.checks[-1]["ok"])
        self.assertIn("warnings=1", runner.checks[-1]["detail"])
        self.assertEqual(runner.interference[0]["kind"], "server_load_high")

    def test_observe_environment_critical_does_not_override_failed(self):
        runner, _ = self.make_runner()
        runner.initial_audit = self.env_audit()
        runner.final_audit = self.env_audit(boot_id="boot-2")
        runner.environment_full = {}
        runner.helper.last_skew_ms = -40000
        runner.status = "failed"
        runner.reason = "oracle_safety_violation"
        with mock.patch.object(chaos_runner, "client_snapshot",
                               return_value=self.client_env()):
            runner.observe_environment()
        self.assertEqual((runner.status, runner.reason),
                         ("failed", "oracle_safety_violation"))
        kinds = [(i["kind"], i["severity"]) for i in runner.interference]
        self.assertEqual(kinds, [("server_boot_id_changed", "critical"),
                                 ("server_clock_skew", "critical")])
        self.assertEqual(runner.checks[-1]["name"], "external_interference")
        self.assertTrue(runner.checks[-1]["ok"])

    def test_observe_environment_thresholds_and_existing_interference(self):
        runner, _ = self.make_runner()
        runner.initial_audit = self.env_audit()
        runner.final_audit = self.env_audit(
            loadavg=[8.0, 0, 0], cpu_count=4,
            meminfo_kb={"MemTotal": 1000000, "MemAvailable": 100000},
            disk={"work": {"free": 1024 ** 3}})
        runner.environment_full = {}
        runner.helper.last_skew_ms = 5000
        runner.interference = [{"kind": "preexisting", "severity": "warning",
                                "detail": "x"}]
        with mock.patch.object(chaos_runner, "client_snapshot",
                               return_value=self.client_env(
                                   loadavg=[8.0, 0, 0], cpu_count=4,
                                   meminfo_kb={"MemTotal": 1000, "MemAvailable": 100})):
            runner.observe_environment()
        self.assertEqual([i["kind"] for i in runner.interference], ["preexisting"])
        self.assertEqual(runner.environment_summary["interference_count"], 1)
        self.assertIsNone(runner.status)

    def test_cleanup_actions_success_and_failures(self):
        runner, root = self.make_runner()
        scenario_root = root / "mount"
        (scenario_root / "sub").mkdir(parents=True)
        (scenario_root / "sub" / "f").write_text("x")
        runner.scenario_root = str(scenario_root)
        runner.state_flags = {"paused_component": "master",
                              "killed_component": "worker",
                              "fill_target": "meta",
                              "fuse_killed": True,
                              "rule_installed": True,
                              "rule_id": "rid",
                              "rule_endpoint": "master_web"}
        client = mock.Mock()
        client.status.return_value = {"rules": []}
        runner.fault_clients = {"master_web": client}
        runner.helper.action.return_value = {"ok": True}
        runner._restart_component = mock.Mock(return_value={"ok": True})
        with mock.patch.object(lifecycle, "restart_fuse",
                               return_value={"process": {"pid": 5}}) as restart_fuse:
            runner.cleanup()
        steps = [s["step"] for s in runner.cleanup_steps]
        self.assertEqual(steps, ["resume_process", "restart_killed_process",
                                 "clean_fill", "restart_fuse",
                                 "clear_fault_rules", "remove_scenario_files"])
        self.assertTrue(all(s["ok"] for s in runner.cleanup_steps))
        self.assertEqual(runner.cleanup_failures, [])
        self.assertEqual(runner.state_flags, {})
        self.assertFalse(scenario_root.exists())
        self.assertEqual(runner.cleanup_steps[-1]["detail"], "removed")
        client.remove.assert_called_with("rid", timeout=10)
        runner.helper.action.assert_any_call(
            {"action": "resume", "target": "master"}, timeout=10)
        runner.helper.action.assert_any_call(
            {"action": "clean_fill", "target": "meta"}, timeout=20)
        restart_fuse.assert_called_once()

    def test_cleanup_failures_keep_state(self):
        runner, root = self.make_runner()
        runner.scenario_root = str(root / "absent")
        runner.state_flags = {"paused_component": "master",
                              "killed_component": "worker",
                              "fill_target": "meta",
                              "fuse_killed": True,
                              "rule_installed": True,
                              "rule_id": "rid",
                              "rule_endpoint": "master_web"}
        client = mock.Mock()
        client.remove.side_effect = chaos_runner.ProbeError(0, "gone")
        client.status.return_value = {"rules": [{"id": "rid"}]}
        runner.fault_clients = {"master_web": client}
        runner.helper.action.side_effect = current = [
            chaos_runner.ProbeError(0, "no helper"),
            {"ok": False},
            chaos_runner.ProbeError(500, "cleanup boom")]
        runner._restart_component = mock.Mock(
            side_effect=chaos_runner.ScenarioError("failed", "recovery_failed", "bad"))
        failure = lifecycle.DeployFailure("mount", "recovery_failed", "denied")
        with mock.patch.object(lifecycle, "restart_fuse", side_effect=failure):
            runner.cleanup()
        steps = {s["step"]: s for s in runner.cleanup_steps}
        self.assertFalse(steps["resume_process"]["ok"])
        self.assertEqual(steps["resume_process"]["detail"], "no helper")
        self.assertFalse(steps["restart_killed_process"]["ok"])
        self.assertEqual(steps["restart_killed_process"]["detail"], "bad")
        self.assertFalse(steps["clean_fill"]["ok"])
        self.assertTrue(steps["clean_fill"]["detail"] in ("no helper", "meta"))
        self.assertFalse(steps["restart_fuse"]["ok"])
        self.assertIn("mount/recovery_failed: denied", steps["restart_fuse"]["detail"])
        self.assertFalse(steps["clear_fault_rules"]["ok"])
        self.assertIn("remove: gone", steps["clear_fault_rules"]["detail"])
        self.assertIn("remaining=rid", steps["clear_fault_rules"]["detail"])
        self.assertTrue(steps["remove_scenario_files"]["ok"])
        self.assertEqual(steps["remove_scenario_files"]["detail"], "absent")
        self.assertEqual(runner.cleanup_failures, [
            "resume_process", "restart_killed_process", "clean_fill",
            "restart_fuse", "clear_fault_rules"])
        self.assertEqual(runner.state_flags["paused_component"], "master")
        self.assertEqual(runner.state_flags["killed_component"], "worker")
        self.assertEqual(runner.state_flags["fill_target"], "meta")
        self.assertTrue(runner.state_flags["fuse_killed"])
        self.assertEqual(runner.state_flags["rule_id"], "rid")

    def test_cleanup_clear_fallback_and_rule_edge_cases(self):
        runner, root = self.make_runner()
        runner.state_flags = {"rule_installed": True, "rule_id": "rid",
                              "rule_endpoint": "master_web"}
        client = mock.Mock()
        client.remove.return_value = {"removed": False}
        client.status.side_effect = [{"rules": [{"id": "rid"}]}, {"rules": []}]
        runner.fault_clients = {"master_web": client}
        runner.cleanup()
        step = runner.cleanup_steps[0]
        self.assertEqual(step["step"], "clear_fault_rules")
        self.assertTrue(step["ok"])
        client.clear.assert_called_with(timeout=10)
        self.assertEqual(runner.state_flags, {})

        runner, _ = self.make_runner()
        runner.state_flags = {"rule_installed": True, "rule_id": "rid",
                              "rule_endpoint": "master_web"}
        client = mock.Mock()
        client.remove.return_value = {"removed": False}
        client.status.side_effect = [{"rules": [{"id": "rid"}]},
                                     {"rules": [{"id": "rid"}]}]
        client.clear.side_effect = chaos_runner.ProbeError(500, "nope")
        runner.fault_clients = {"master_web": client}
        runner.cleanup()
        step = runner.cleanup_steps[0]
        self.assertFalse(step["ok"])
        self.assertIn("clear: nope", step["detail"])
        self.assertIn("remaining=rid", step["detail"])
        self.assertEqual(runner.state_flags["rule_id"], "rid")

        runner, _ = self.make_runner()
        runner.state_flags = {"rule_installed": True, "rule_id": "rid",
                              "rule_endpoint": "other"}
        runner.fault_clients = {"master_web": mock.Mock()}
        runner.cleanup()
        step = runner.cleanup_steps[0]
        self.assertFalse(step["ok"])
        self.assertIn("no fault endpoint recorded", step["detail"])

        runner, _ = self.make_runner()
        runner.state_flags = {"rule_installed": True,
                              "rule_endpoint": "master_web"}
        client = mock.Mock()
        client.status.return_value = {"rules": []}
        runner.fault_clients = {"master_web": client}
        runner.cleanup()
        step = runner.cleanup_steps[0]
        self.assertTrue(step["ok"])
        self.assertEqual(step["detail"], "no rules remain")
        client.remove.assert_not_called()
        self.assertEqual(runner.state_flags, {})

    def test_cleanup_exception_and_remove_errors(self):
        runner, root = self.make_runner()
        runner.scenario_root = str(root / "somewhere")
        runner.remove_tree = mock.Mock(return_value="permission denied")
        runner.state_flags = {"paused_component": "master"}
        runner.helper.action.side_effect = RuntimeError("unexpected")
        runner.cleanup()
        steps = {s["step"]: s for s in runner.cleanup_steps}
        self.assertFalse(steps["resume_process"]["ok"])
        self.assertTrue(steps["resume_process"]["detail"].startswith("RuntimeError:"))
        self.assertFalse(steps["remove_scenario_files"]["ok"])
        self.assertEqual(steps["remove_scenario_files"]["detail"], "permission denied")
        runner, root = self.make_runner()
        runner.scenario_root = str(root / "somewhere")
        runner.remove_tree = mock.Mock(
            return_value="Traceback ... No such file or directory")
        runner.cleanup()
        self.assertTrue(runner.cleanup_steps[0]["ok"])
        self.assertEqual(runner.cleanup_steps[0]["detail"], "absent")
        runner, _ = self.make_runner()
        runner.state_flags = {"fuse_killed": True}
        with mock.patch.object(lifecycle, "restart_fuse",
                               return_value={"process": {}}):
            runner.cleanup()
        self.assertFalse(runner.cleanup_steps[0]["ok"])
        self.assertTrue(runner.state_flags["fuse_killed"])

    def test_write_fragment_normal_and_cleanup(self):
        runner, root = self.make_runner()
        runner.output_dir = str(root / "runs" / "chaos")
        runner.env["CHAOS_SCENARIO_ID"] = "chaos:test"
        runner.scenario = {"id": "test", "title": "Title", "category": "cat",
                           "fault_class": "fc"}
        runner.checks = [{"name": "a", "ok": True}]
        runner.evidence = {"x": 1}
        runner.timeline = [{"event": "e"}]
        runner.cleanup_steps = [{"step": "s", "ok": True, "detail": ""}]
        runner.token = TOKEN
        runner.environment_full = {"server": True}
        runner.interference = []
        runner.status = "passed"
        runner.reason = None
        self.assertEqual(runner.write_fragment(), 0)
        fragment = json.loads((root / "runs" / "chaos" / "scenario.json").read_text())
        self.assertEqual(fragment["schema_version"], 1)
        self.assertEqual(fragment["id"], "test")
        self.assertEqual(fragment["job_id"], "chaos:test")
        self.assertEqual(fragment["title"], "Title")
        self.assertEqual(fragment["category"], "cat")
        self.assertEqual(fragment["fault_class"], "fc")
        self.assertEqual(fragment["status"], "passed")
        self.assertIsNone(fragment["reason"])
        self.assertEqual(fragment["seed"], runner.seed)
        self.assertEqual(fragment["checks"], runner.checks)
        self.assertEqual(fragment["cleanup"],
                         {"ok": True, "failures": [], "steps": runner.cleanup_steps})
        self.assertEqual(fragment["evidence"], {"x": 1})
        self.assertEqual(fragment["environment"], {"interference_count": 0})
        self.assertEqual(fragment["interference"], [])
        self.assertEqual(fragment["timeline"][-1]["event"], "scenario_finished")
        self.assertEqual(runner.phase, "finished")
        env = json.loads((root / "runs" / "chaos" / "environment.json").read_text())
        self.assertEqual(env, {"server": True})
        for path in (root / "runs" / "chaos").iterdir():
            self.assertNotIn(TOKEN, path.read_text())
            self.assertFalse(path.name.endswith(".tmp"))

    def test_write_fragment_status_reason_normalization(self):
        cases = [
            ({"status": "passed", "reason": "stale"},
             {"status": "passed", "reason": None}),
            ({"status": "passed", "cleanup_failures": ["x"]},
             {"status": "failed", "reason": "cleanup_failed"}),
            ({"status": "invalid", "reason": None, "cleanup_failures": ["x"]},
             {"status": "invalid", "reason": "cleanup_failed"}),
            ({"status": "blocked", "reason": "environment_unsupported",
              "cleanup_failures": ["x"]},
             {"status": "blocked", "reason": "environment_unsupported"}),
            ({"status": "failed", "reason": None}, {"status": "failed",
                                                    "reason": "harness_error"}),
            ({"status": "failed", "reason": "bogus"}, {"status": "failed",
                                                       "reason": "harness_error"}),
            ({"status": "weird", "reason": "fault_not_reached"},
             {"status": "invalid", "reason": "harness_error"}),
            ({"status": None}, {"status": "passed", "reason": None}),
        ]
        for initial, expected in cases:
            runner, root = self.make_runner()
            runner.output_dir = str(root / "out")
            runner.scenario = None
            runner.env["CHAOS_SCENARIO"] = "fallback-id"
            runner.status = initial.get("status")
            runner.reason = initial.get("reason")
            runner.cleanup_failures = initial.get("cleanup_failures", [])
            runner.write_fragment()
            fragment = json.loads((root / "out" / "scenario.json").read_text())
            self.assertEqual({"status": fragment["status"], "reason": fragment["reason"]},
                             expected, initial)
            self.assertEqual(fragment["id"], "fallback-id")
            self.assertIsNone(fragment["title"])
            self.assertEqual(fragment["cleanup"]["ok"],
                             not initial.get("cleanup_failures"))

    def test_write_fragment_environment_summary(self):
        runner, root = self.make_runner()
        runner.output_dir = str(root / "out")
        runner.scenario = {"id": "x"}
        runner.status = "passed"
        runner.environment_summary = {"server_load1": 1.0, "interference_count": 2}
        runner.interference = [{"kind": "a", "severity": "warning", "detail": "x"},
                               {"kind": "b", "severity": "warning", "detail": "y"}]
        runner.write_fragment()
        fragment = json.loads((root / "out" / "scenario.json").read_text())
        self.assertEqual(fragment["environment"],
                         {"server_load1": 1.0, "interference_count": 2})
        self.assertEqual(len(fragment["interference"]), 2)


class RunnerRunTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.runs = self.root / "runs"

    def make_runner(self, scenario=None):
        env = {
            "RUNS_DIR": str(self.runs),
            "CHAOS_SCENARIO": "master-rpc-error",
            "CHAOS_SCENARIO_ID": "chaos:master-rpc-error",
        }
        runner = chaos_runner.ScenarioRunner(env)
        runner.log = lambda *args, **kwargs: None
        runner.deadline = 10 ** 9
        runner.scenario = scenario or {
            "id": "master-rpc-error", "title": "Title", "category": "metadata",
            "fault_class": "code_failpoint", "fault": {"kind": "failpoint"}}
        runner.load_inputs = mock.Mock()
        runner.setup_baseline = mock.Mock()
        runner.scenario_fault_failpoint = mock.Mock()
        return runner

    def fragment(self):
        return json.loads((self.runs / "chaos" / "scenario.json").read_text())

    def test_run_success_end_to_end(self):
        runner = self.make_runner()
        with contextlib.redirect_stdout(io.StringIO()) as out:
            rc = runner.run()
        self.assertEqual(rc, 0)
        runner.load_inputs.assert_called_once()
        runner.setup_baseline.assert_called_once()
        runner.scenario_fault_failpoint.assert_called_once()
        self.assertEqual((runner.status, runner.reason), ("passed", None))
        fragment = self.fragment()
        self.assertEqual(fragment["status"], "passed")
        self.assertEqual(fragment["id"], "master-rpc-error")
        self.assertEqual(fragment["job_id"], "chaos:master-rpc-error")
        self.assertEqual(fragment["checks"], [])
        self.assertTrue(fragment["cleanup"]["ok"])
        self.assertEqual(fragment["environment"], {"interference_count": 0})
        self.assertEqual(fragment["timeline"][-1]["event"], "scenario_finished")
        env = json.loads((self.runs / "chaos" / "environment.json").read_text())
        self.assertEqual(env, {})
        self.assertEqual(out.getvalue(), "")

    def test_run_dispatches_each_fault_kind(self):
        mapping = {
            "failpoint": "scenario_fault_failpoint",
            "process": "_scenario_process",
            "fill": "scenario_fill",
            "fuse": "scenario_fuse",
        }
        for kind, method in mapping.items():
            runner = self.make_runner({
                "id": "x", "fault": {"kind": kind}})
            mock_method = mock.Mock()
            setattr(runner, method, mock_method)
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(runner.run(), 0)
            mock_method.assert_called_once_with()
            self.assertEqual(runner.status, "passed")

    def test_run_scenario_error_with_check(self):
        runner = self.make_runner()
        runner.scenario_fault_failpoint.side_effect = chaos_runner.ScenarioError(
            "blocked", "environment_unsupported", "no FUSE", "mount_present")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(runner.run(), 0)
        self.assertEqual((runner.status, runner.reason),
                         ("blocked", "environment_unsupported"))
        self.assertEqual(runner.checks, [{
            "name": "mount_present", "ok": False, "phase": "init",
            "detail": "no FUSE"}])
        events = [e["event"] for e in runner.timeline]
        self.assertIn("scenario_error", events)
        self.assertEqual(runner.timeline[-1]["event"], "scenario_finished")
        fragment = self.fragment()
        self.assertEqual((fragment["status"], fragment["reason"]),
                         ("blocked", "environment_unsupported"))
        self.assertEqual(fragment["checks"], runner.checks)

    def test_run_scenario_error_does_not_duplicate_failed_check(self):
        runner = self.make_runner()
        runner.checks.append({"name": "mount_present", "ok": False,
                              "phase": "preflight", "detail": "old"})
        runner.scenario_fault_failpoint.side_effect = chaos_runner.ScenarioError(
            "blocked", "environment_unsupported", "no FUSE", "mount_present")
        with contextlib.redirect_stdout(io.StringIO()):
            runner.run()
        self.assertEqual(len(runner.checks), 1)
        self.assertEqual(runner.checks[0]["detail"], "old")

    def test_run_scenario_error_preserves_existing_status(self):
        runner = self.make_runner()
        runner.status = "failed"
        runner.reason = "fault_not_reached"
        runner.scenario_fault_failpoint.side_effect = chaos_runner.ScenarioError(
            "blocked", "environment_unsupported", "late")
        with contextlib.redirect_stdout(io.StringIO()):
            runner.run()
        self.assertEqual((runner.status, runner.reason),
                         ("failed", "fault_not_reached"))
        self.assertEqual(runner.timeline[-2]["event"], "scenario_error")

    def test_run_harness_exception(self):
        runner = self.make_runner()
        runner.log = mock.Mock()
        runner.scenario_fault_failpoint.side_effect = RuntimeError("boom")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(runner.run(), 0)
        self.assertEqual((runner.status, runner.reason),
                         ("invalid", "harness_error"))
        events = [e["event"] for e in runner.timeline]
        self.assertIn("harness_exception", events)
        event = [e for e in runner.timeline if e["event"] == "harness_exception"][0]
        self.assertEqual(event["detail"], "RuntimeError: boom")
        self.assertTrue(any("Traceback" in str(call.args[0])
                            for call in runner.log.call_args_list))
        fragment = self.fragment()
        self.assertEqual((fragment["status"], fragment["reason"]),
                         ("invalid", "harness_error"))

    def test_run_cleanup_failures_and_exception(self):
        runner = self.make_runner()
        runner.cleanup = mock.Mock(
            side_effect=lambda: runner.cleanup_failures.append("remove"))
        with contextlib.redirect_stdout(io.StringIO()):
            runner.run()
        self.assertEqual((runner.status, runner.reason),
                         ("failed", "cleanup_failed"))
        fragment = self.fragment()
        self.assertEqual((fragment["status"], fragment["reason"]),
                         ("failed", "cleanup_failed"))
        self.assertEqual(fragment["cleanup"],
                         {"ok": False, "failures": ["remove"], "steps": []})

        runner = self.make_runner()
        runner.cleanup = mock.Mock(side_effect=RuntimeError("cleanup exploded"))
        with contextlib.redirect_stdout(io.StringIO()):
            runner.run()
        self.assertEqual((runner.status, runner.reason),
                         ("failed", "cleanup_failed"))
        self.assertEqual(runner.cleanup_failures, ["cleanup_harness"])
        events = [e["event"] for e in runner.timeline]
        self.assertIn("cleanup_harness_error", events)
        event = [e for e in runner.timeline
                 if e["event"] == "cleanup_harness_error"][0]
        self.assertEqual(event["detail"], "RuntimeError: cleanup exploded")
        self.assertEqual(self.fragment()["cleanup"]["failures"],
                         ["cleanup_harness"])

    def test_run_deadline_aborted_and_unsupported_kind(self):
        runner = self.make_runner()
        runner.ensure_time = mock.Mock(side_effect=[
            None, chaos_runner.ScenarioError("aborted", "scenario_aborted",
                                             "scenario deadline exceeded")])
        runner.scenario_fault_failpoint.side_effect = lambda: runner.ensure_time()
        with contextlib.redirect_stdout(io.StringIO()):
            runner.run()
        self.assertEqual((runner.status, runner.reason),
                         ("aborted", "scenario_aborted"))
        self.assertEqual(self.fragment()["status"], "aborted")
        self.assertEqual(self.fragment()["reason"], "scenario_aborted")

        runner = self.make_runner({"id": "x", "fault": {"kind": "bogus"}})
        with contextlib.redirect_stdout(io.StringIO()):
            runner.run()
        self.assertEqual((runner.status, runner.reason),
                         ("blocked", "environment_unsupported"))
        events = [e for e in runner.timeline if e["event"] == "scenario_error"]
        self.assertIn("unsupported fault kind 'bogus'", events[0]["detail"])
        self.assertEqual(self.fragment()["reason"], "environment_unsupported")

    def test_run_observe_environment_exception_is_warning(self):
        runner = self.make_runner()
        runner.initial_audit = {"boot_id": "boot"}
        runner.observe_environment = mock.Mock(side_effect=RuntimeError("obs boom"))
        with contextlib.redirect_stdout(io.StringIO()):
            runner.run()
        self.assertEqual((runner.status, runner.reason), ("passed", None))
        self.assertEqual(runner.interference, [{
            "kind": "observability_error", "severity": "warning",
            "detail": "RuntimeError: obs boom"}])
        fragment = self.fragment()
        self.assertEqual(fragment["status"], "passed")
        self.assertEqual(fragment["environment"], {"interference_count": 1})
        self.assertEqual(fragment["interference"], runner.interference)

    def test_run_load_inputs_failure_writes_fallback_scenario(self):
        runner = self.make_runner()
        runner.load_inputs.side_effect = chaos_runner.ScenarioError(
            "blocked", "environment_unsupported", "bad manifest")
        runner.scenario = None
        with contextlib.redirect_stdout(io.StringIO()):
            runner.run()
        runner.setup_baseline.assert_not_called()
        self.assertEqual((runner.status, runner.reason),
                         ("blocked", "environment_unsupported"))
        fragment = self.fragment()
        self.assertEqual(fragment["id"], "master-rpc-error")
        self.assertEqual(fragment["job_id"], "chaos:master-rpc-error")
        self.assertIsNone(fragment["title"])
        self.assertEqual(fragment["status"], "blocked")
        self.assertEqual(fragment["timeline"][-2]["event"], "scenario_error")

    def test_main_delegates_to_runner(self):
        fake = mock.Mock()
        fake.run.return_value = 5
        with mock.patch.object(chaos_runner, "ScenarioRunner", return_value=fake) as cls:
            self.assertEqual(chaos_runner.main(), 5)
        cls.assert_called_once_with()
        fake.run.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
