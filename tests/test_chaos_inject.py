import contextlib
import importlib.util
import io
import json
import os
import signal
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


chaos = load("chaos_inject", ROOT / "tools" / "chaos" / "inject.py")


def proc_entry(name, pid, pgid=None):
    return {"name": name, "pid": pid, "pgid": pgid or pid}


def write_state(directory, processes, state="running"):
    path = os.path.join(directory, "cluster.json")
    with open(path, "w", encoding="utf-8") as handle:
        json.dump({"state": state, "processes": processes}, handle)
    return path


def call(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = chaos.main(argv)
    return code, out.getvalue(), err.getvalue()


def events(directory):
    path = os.path.join(directory, "chaos-events.jsonl")
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


@unittest.skipUnless(os.path.isdir("/proc"), "needs /proc")
class ProcessTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def spawn(self):
        child = subprocess.Popen(["/bin/sleep", "30"], start_new_session=True)
        self.addCleanup(self.reap, child)
        return child

    @staticmethod
    def reap(child):
        if child.poll() is None:
            child.kill()
        child.wait()

    @staticmethod
    def state_of(pid):
        with open("/proc/%d/stat" % pid, "r", encoding="utf-8") as handle:
            return handle.read().split(") ", 1)[1].split(" ", 1)[0]

    def test_pause_resume_roundtrip(self):
        child = self.spawn()
        state = write_state(self.dir, [proc_entry("master", child.pid)])
        code, out, _ = call(["--state", state, "pause", "--target", "master"])
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(out)["ok"])
        self.assertEqual(self.state_of(child.pid), "T")

        code, out, _ = call(["--state", state, "resume", "--target", "master"])
        self.assertEqual(code, 0)
        time.sleep(0.05)
        self.assertNotEqual(self.state_of(child.pid), "T")
        self.assertEqual([e["kind"] for e in events(self.dir)], ["pause", "resume"])

    def test_kill_sends_signal_to_group(self):
        child = self.spawn()
        state = write_state(self.dir, [proc_entry("worker", child.pid)])
        code, out, _ = call(["--state", state, "kill", "--target", "worker",
                             "--signal", "KILL"])
        self.assertEqual(code, 0)
        detail = json.loads(out)["detail"]
        self.assertEqual(detail["signal"], "SIGKILL")
        self.assertEqual(child.wait(timeout=5), -signal.SIGKILL)

    def test_refuses_pid_one(self):
        state = write_state(self.dir, [proc_entry("init", 1)])
        code, _, err = call(["--state", state, "kill", "--target", "init"])
        self.assertEqual(code, 2)
        self.assertIn("refusing", err)
        self.assertEqual(events(self.dir)[-1]["ok"], False)

    def test_unknown_service_lists_known(self):
        child = self.spawn()
        state = write_state(self.dir, [proc_entry("master", child.pid)])
        code, _, err = call(["--state", state, "pause", "--target", "worker"])
        self.assertEqual(code, 2)
        self.assertIn("master", err)

    def test_status_reports_liveness(self):
        child = self.spawn()
        dead = self.spawn()
        dead.kill()
        dead.wait()
        state = write_state(self.dir, [proc_entry("master", child.pid),
                                       proc_entry("worker", dead.pid)])
        code, out, _ = call(["--state", state, "status", "--mount", "/"])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        alive = {p["name"]: p["alive"] for p in payload["processes"]}
        self.assertEqual(alive, {"master": True, "worker": False})
        self.assertTrue(payload["mount_reachable"])
        self.assertTrue(payload["mount_type"])

    def test_status_reports_unmounted_path(self):
        state = write_state(self.dir, [proc_entry("master", os.getpid())])
        missing = os.path.join(self.dir, "absent")
        code, out, _ = call(["--state", state, "status", "--mount", missing])
        self.assertEqual(code, 0)
        self.assertFalse(json.loads(out)["mount_reachable"])


class FileTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name
        self.state = write_state(self.dir, [proc_entry("master", os.getpid())])

    def tearDown(self):
        self.tmp.cleanup()

    def test_fill_then_clean(self):
        code, out, _ = call(["--state", self.state, "fill",
                             "--path", self.dir, "--size-mb", "1"])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["detail"]["bytes"], 1024 * 1024)
        self.assertEqual(os.path.getsize(payload["detail"]["file"]), 1024 * 1024)

        code, out, _ = call(["--state", self.state, "clean-fill",
                             "--path", self.dir])
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(out)["detail"]["removed"])
        self.assertFalse(os.path.exists(payload["detail"]["file"]))

    def test_fill_rejects_missing_dir_and_root(self):
        code, _, err = call(["--state", self.state, "fill",
                             "--path", os.path.join(self.dir, "absent"),
                             "--size-mb", "1"])
        self.assertEqual(code, 2)
        self.assertIn("not an existing directory", err)
        code, _, err = call(["--state", self.state, "fill",
                             "--path", "/", "--size-mb", "1"])
        self.assertEqual(code, 2)
        self.assertIn("refusing", err)

    def test_fill_rejects_out_of_range_size(self):
        for size in ("0", "65537"):
            code, _, err = call(["--state", self.state, "fill",
                                 "--path", self.dir, "--size-mb", size])
            self.assertEqual(code, 2)
            self.assertIn("1..65536", err)

    def test_missing_state_is_reported(self):
        code, _, err = call(["--state", os.path.join(self.dir, "nope.json"),
                             "status"])
        self.assertEqual(code, 2)
        self.assertIn("cannot read", err)


class PortsTest(unittest.TestCase):
    def test_parses_and_validates(self):
        self.assertEqual(chaos.ports("8995, 8996"), [8995, 8996])
        for bad in ("", "0", "70000", "a"):
            with self.assertRaises(chaos.InjectionError):
                chaos.ports(bad)

    def test_drop_and_restore_rule_shape(self):
        ok = mock.Mock(returncode=0, stdout="", stderr="")
        with mock.patch.object(chaos.subprocess, "run", return_value=ok) as run:
            chaos.apply_ports([8995], delete=False)
            chaos.apply_ports([8995], delete=True)
        self.assertEqual(run.call_args_list[0].args[0], [
            "iptables", "-I", "OUTPUT", "-p", "tcp", "--dport", "8995",
            "-j", "DROP"])
        self.assertEqual(run.call_args_list[1].args[0], [
            "iptables", "-D", "OUTPUT", "-p", "tcp", "--dport", "8995",
            "-j", "DROP"])

    def test_iptables_failure_surfaces(self):
        bad = mock.Mock(returncode=4, stdout="", stderr="permission denied")
        with mock.patch.object(chaos.subprocess, "run", return_value=bad):
            with self.assertRaises(chaos.InjectionError) as raised:
                chaos.apply_ports([8995], delete=False)
        self.assertIn("permission denied", str(raised.exception))

    def test_iptables_missing_surfaces(self):
        with mock.patch.object(chaos.subprocess, "run",
                               side_effect=FileNotFoundError("iptables")):
            with self.assertRaises(chaos.InjectionError) as raised:
                chaos.apply_ports([8995], delete=False)
        self.assertIn("unavailable", str(raised.exception))


class ClockTest(unittest.TestCase):
    def test_skew_rejects_zero_and_large(self):
        for offset in (0, 86401, -86401):
            with self.assertRaises(chaos.InjectionError):
                chaos.skew(offset)

    def test_skew_invokes_date_with_offset(self):
        ok = mock.Mock(returncode=0, stdout="", stderr="")
        before = time.time()
        with mock.patch.object(chaos.subprocess, "run", return_value=ok) as run:
            chaos.skew(60)
        argv = run.call_args.args[0]
        self.assertEqual(argv[:2], ["date", "-s"])
        target = int(argv[2][1:])
        self.assertGreaterEqual(target, int(before) + 60)
        self.assertLessEqual(target, int(time.time()) + 61)

    def test_skew_capability_failure(self):
        bad = mock.Mock(returncode=1, stdout="", stderr="Operation not permitted")
        with mock.patch.object(chaos.subprocess, "run", return_value=bad):
            with self.assertRaises(chaos.InjectionError) as raised:
                chaos.skew(60)
        self.assertIn("CAP_SYS_TIME", str(raised.exception))


class ListKindsTest(unittest.TestCase):
    def test_lists_every_subcommand(self):
        code, out, _ = call(["list-kinds"])
        self.assertEqual(code, 0)
        kinds = {k["kind"] for k in json.loads(out)["kinds"]}
        parser = chaos.build_parser()
        subcommands = set()
        for action in parser._subparsers._group_actions:
            subcommands |= set(action.choices)
        self.assertEqual(kinds, subcommands - {"list-kinds"})

    def test_documented_json_flag_is_accepted(self):
        code, out, _ = call(["--json", "list-kinds"])
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(out)["ok"])


if __name__ == "__main__":
    unittest.main()
