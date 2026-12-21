#!/usr/bin/env python3
"""Run one chaos scenario inside the client container.

The runner follows a fixed lifecycle: preflight, steady-state baseline, fault
injection, observation, oracle checks, recovery, and cleanup. Every filesystem
operation on the FUSE mount is bounded in a child process so a stalled mount
cannot wedge the runner. The bearer token is read from a 0600 file and is
never written to logs or the result fragment.
"""

import errno
import hashlib
import http.client
import json
import os
import re
import signal
import stat
import subprocess
import sys
import time
import traceback

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from cvdeploy import lifecycle, manifest as manifest_mod
from cvdeploy.contract import normalize_topology

REASONS = (
    "fault_not_reached", "oracle_safety_violation", "oracle_liveness_timeout",
    "recovery_failed", "environment_unsupported", "external_interference",
    "harness_error", "cleanup_failed", "scenario_aborted",
)
ALLOWED_STATUSES = ("passed", "failed", "invalid", "blocked", "aborted")
BASELINE_FILES = (
    ("small.bin", 1, 4096),
    ("medium.bin", 2, 16384),
    ("large.bin", 3, 65536),
)
RECOVERY_FILE = ("recovery.bin", 7, 32768)
SCENARIO_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")


def now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def payload(seed, size):
    block = hashlib.sha256(str(seed).encode()).digest()
    return (block * ((size + len(block) - 1) // len(block)))[:size]


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(65536)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def proc_state(pid):
    try:
        with open("/proc/%d/stat" % pid, "r", encoding="utf-8") as handle:
            return handle.read().rsplit(")", 1)[1].split()[0]
    except (OSError, IndexError):
        return ""


def proc_comm(pid):
    try:
        with open("/proc/%d/comm" % pid, "r", encoding="utf-8") as handle:
            return handle.read().strip()
    except OSError:
        return ""


def client_snapshot():
    data = {"time": time.time(), "hostname": os.uname().nodename}
    try:
        with open("/proc/sys/kernel/random/boot_id", "r", encoding="utf-8") as handle:
            data["boot_id"] = handle.read().strip()
    except OSError:
        pass
    try:
        with open("/proc/loadavg", "r", encoding="utf-8") as handle:
            data["loadavg"] = [float(part) for part in handle.read().split()[:3]]
    except (OSError, ValueError, IndexError):
        pass
    mem = {}
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as handle:
            for line in handle:
                key, _, rest = line.partition(":")
                if key in ("MemTotal", "MemAvailable"):
                    mem[key] = int(rest.split()[0])
    except (OSError, ValueError, IndexError):
        pass
    data["meminfo_kb"] = mem
    data["cpu_count"] = os.cpu_count()
    return data


class ProbeError(Exception):
    def __init__(self, status, message):
        self.status = status
        self.message = message
        super().__init__(message)


class ScenarioError(Exception):
    def __init__(self, status, reason, message, check=None):
        self.status = status
        self.reason = reason
        self.message = message
        self.check = check
        super().__init__(message)


def http_json(host, port, method, path, token, body=None, timeout=10):
    encoded = None
    headers = {"Authorization": "Bearer %s" % token, "Connection": "close"}
    if body is not None:
        encoded = json.dumps(body, sort_keys=True).encode("utf-8")
        headers["Content-Type"] = "application/json"
    conn = http.client.HTTPConnection(host, int(port), timeout=timeout)
    try:
        conn.request(method, path, body=encoded, headers=headers)
        response = conn.getresponse()
        raw = response.read(1024 * 1024)
        status = response.status
    except (OSError, http.client.HTTPException) as exc:
        raise ProbeError(0, "%s failed: %s" % (path, exc.__class__.__name__))
    finally:
        try:
            conn.close()
        except OSError:
            pass
    try:
        data = json.loads(raw.decode("utf-8")) if raw else {}
    except (UnicodeDecodeError, ValueError):
        data = {"raw": raw[:200].decode("utf-8", "replace")}
    if status >= 400:
        message = ""
        if isinstance(data, dict):
            message = str(data.get("error") or data.get("message") or data.get("raw") or "")
        raise ProbeError(status, "HTTP %d: %s" % (status, message[:240] or "request failed"))
    return data


class HelperClient:
    def __init__(self, host, port, token):
        self.host = host
        self.port = int(port)
        self.token = token
        self.last_skew_ms = None

    def call(self, method, path, body=None, timeout=10):
        before = time.time()
        data = http_json(self.host, self.port, method, path, self.token,
                         body=body, timeout=timeout)
        after = time.time()
        if isinstance(data, dict) and isinstance(data.get("server_time"), (int, float)):
            skew = int(round((data["server_time"] - (before + after) / 2.0) * 1000))
            self.last_skew_ms = skew
        return data

    def audit(self, timeout=10):
        return self.call("GET", "/audit", timeout=timeout)

    def action(self, body, timeout=10):
        return self.call("POST", "/action", body=body, timeout=timeout)


class FaultClient:
    def __init__(self, host, port, token):
        self.host = host
        self.port = int(port)
        self.token = token

    def _call(self, method, path, body=None, timeout=10):
        return http_json(self.host, self.port, method, path, self.token,
                         body=body, timeout=timeout)

    def status(self, timeout=10):
        return self._call("GET", "/api/v1/debug/faults", timeout=timeout)

    def rule(self, rule_id, timeout=10):
        return self._call("GET", "/api/v1/debug/faults/rules/%s" % rule_id,
                          timeout=timeout)

    def configure(self, rule_id, body, timeout=10):
        return self._call("PUT", "/api/v1/debug/faults/rules/%s" % rule_id,
                          body=body, timeout=timeout)

    def remove(self, rule_id, timeout=10):
        return self._call("DELETE", "/api/v1/debug/faults/rules/%s" % rule_id,
                          timeout=timeout)

    def clear(self, timeout=10):
        return self._call("DELETE", "/api/v1/debug/faults/rules", timeout=timeout)


class ScenarioRunner:
    def __init__(self, env=None):
        self.env = dict(os.environ if env is None else env)
        self.started_monotonic = time.monotonic()
        self.started_at = now_iso()
        self.timeout = int(self.env.get("CHAOS_SCENARIO_TIMEOUT", "240"))
        self.deadline = self.started_monotonic + self.timeout
        self.events = []
        self.checks = []
        self.cleanup_steps = []
        self.evidence = {}
        self.timeline = []
        self.phase = "init"
        self.status = None
        self.reason = None
        self.cleanup_failures = []
        self.interference = []
        self.initial_audit = None
        self.final_audit = None
        self.environment_full = {}
        self.helper = None
        self.fault_clients = {}
        self.manifest = None
        self.ports = None
        self.topology = None
        self.instance_id = None
        self.mount_path = None
        self.scenario = None
        self.scenario_path = None
        self.scenario_dir = None
        self.scenario_root = None
        self.state_flags = {}
        self.token = None
        self.seed = int(self.env.get("CHAOS_SCENARIO_SEED", "20261221"))
        self.fill_release_timeout = float(
            self.env.get("CHAOS_FILL_RELEASE_TIMEOUT", "5"))
        runs_dir = self.env.get("RUNS_DIR", "/runs")
        run_id = self.env.get("RUN_ID") or ""
        self.output_dir = (os.path.join(runs_dir, run_id, "chaos") if run_id
                           else os.path.join(runs_dir, "chaos"))

    def log(self, message):
        elapsed = int((time.monotonic() - self.started_monotonic) * 1000)
        print("[chaos +%06dms] %s" % (elapsed, message), flush=True)

    def event(self, name, detail=None, phase=None):
        elapsed = int((time.monotonic() - self.started_monotonic) * 1000)
        entry = {"at": now_iso(), "offset_ms": elapsed, "phase": phase or self.phase,
                 "event": name}
        if detail is not None:
            entry["detail"] = str(detail)[:240]
        self.timeline.append(entry)
        if len(self.timeline) > 300:
            del self.timeline[1:50]
        self.log("%s%s" % (name, (": %s" % detail) if detail else ""))

    def check(self, name, ok, detail=None):
        entry = {"name": name, "ok": bool(ok), "phase": self.phase}
        if detail is not None:
            entry["detail"] = str(detail)[:240]
        self.checks.append(entry)
        self.log("check %s: %s%s" % (name, "ok" if ok else "FAILED",
                                     (" (%s)" % detail) if detail else ""))
        return bool(ok)

    def ensure_time(self):
        if time.monotonic() >= self.deadline:
            raise ScenarioError("aborted", "scenario_aborted", "scenario deadline exceeded")

    def slot_remaining(self):
        return max(1, int(self.deadline - time.monotonic()))

    def load_inputs(self):
        self.phase = "preflight"
        self.event("preflight_start")
        required = ("RUNS_DIR", "RUN_ID", "CHAOS_MANIFEST", "CHAOS_SCENARIO",
                    "CHAOS_SCENARIO_ID", "CHAOS_CONTROL_HOST", "CHAOS_CONTROL_PORT",
                    "CHAOS_MASTER_WEB_PORT", "CHAOS_WORKER_WEB_PORT",
                    "CHAOS_TOKEN_FILE", "TOPOLOGY_ROLE", "TOPOLOGY_MASTER_HOST",
                    "TOPOLOGY_WORKER_HOST", "TOPOLOGY_CLIENT_HOST")
        missing = [key for key in required if not self.env.get(key)]
        if missing:
            raise ScenarioError("invalid", "harness_error",
                                "missing environment: %s" % ",".join(missing))
        if self.env["TOPOLOGY_ROLE"] != "client":
            raise ScenarioError("invalid", "environment_unsupported",
                                "chaos runner requires the client role")
        scenario_id = self.env["CHAOS_SCENARIO"]
        if not SCENARIO_RE.match(scenario_id):
            raise ScenarioError("invalid", "harness_error",
                                "invalid scenario id")
        self.scenario_path = os.path.join(REPO_ROOT, "modules", "chaos", "scenarios",
                                          scenario_id + ".json")
        try:
            with open(self.scenario_path, "r", encoding="utf-8") as handle:
                self.scenario = json.load(handle)
        except (OSError, ValueError) as exc:
            raise ScenarioError("blocked", "environment_unsupported",
                                "cannot load scenario definition: %s" % exc)
        if self.scenario.get("id") != scenario_id:
            raise ScenarioError("blocked", "environment_unsupported",
                                "scenario id mismatch")
        self.scenario_dir = self.output_dir
        os.makedirs(self.scenario_dir, exist_ok=True)
        try:
            self.manifest, self.ports = manifest_mod.load(self.env["CHAOS_MANIFEST"])
        except manifest_mod.ManifestError as exc:
            raise ScenarioError("blocked", "environment_unsupported",
                                "invalid manifest: %s" % "; ".join(exc.errors))
        fault_cfg = self.manifest.get("fault_injection") or {}
        if not isinstance(fault_cfg, dict) or fault_cfg.get("enabled") is not True:
            raise ScenarioError("blocked", "environment_unsupported",
                                "fault_injection is not enabled in manifest")
        if self.manifest.get("build", {}).get("commit") and \
                self.env.get("EXPECTED_COMMIT") and \
                self.manifest["build"]["commit"] != self.env["EXPECTED_COMMIT"]:
            raise ScenarioError("invalid", "harness_error",
                                "manifest commit does not match job commit")
        self.instance_id = self.manifest["instance"]["id"]
        self.mount_path = self.manifest["instance"]["mount_path"]
        try:
            self.topology = normalize_topology(
                role=self.env["TOPOLOGY_ROLE"],
                master_host=self.env["TOPOLOGY_MASTER_HOST"],
                worker_host=self.env["TOPOLOGY_WORKER_HOST"],
                client_host=self.env["TOPOLOGY_CLIENT_HOST"],
            )
        except ValueError as exc:
            raise ScenarioError("blocked", "environment_unsupported",
                                "invalid topology: %s" % exc)
        token_path = self.env["CHAOS_TOKEN_FILE"]
        try:
            token = self._read_token(token_path)
        except (OSError, ValueError) as exc:
            raise ScenarioError("invalid", "harness_error",
                                "cannot read fault token: %s" % exc)
        self.token = token
        control_host = self.env["CHAOS_CONTROL_HOST"]
        self.helper = HelperClient(control_host, self.env["CHAOS_CONTROL_PORT"], token)
        self.fault_clients = {
            "master_web": FaultClient(control_host, self.env["CHAOS_MASTER_WEB_PORT"], token),
            "worker_web": FaultClient(control_host, self.env["CHAOS_WORKER_WEB_PORT"], token),
        }
        self.check("mount_present", os.path.ismount(self.mount_path),
                   "mount=%s" % self.mount_path)
        if not self.checks[-1]["ok"]:
            raise ScenarioError("blocked", "environment_unsupported",
                                "FUSE mount is not present at %s" % self.mount_path,
                                "mount_present")
        try:
            health = self.helper.call("GET", "/health", timeout=5)
        except ProbeError as exc:
            raise ScenarioError("blocked", "environment_unsupported",
                                "chaos control helper is unavailable: %s" % exc.message)
        if not health.get("ok"):
            raise ScenarioError("blocked", "environment_unsupported",
                                "chaos control helper health check failed")
        self.check("control_helper_ready", True)
        self.scenario_root = os.path.join(self.mount_path, "chaos-%s" % self.scenario["id"])
        self.event("preflight_ready", "scenario=%s seed=%d" % (self.scenario["id"], self.seed))

    @staticmethod
    def _read_token(path):
        info = os.lstat(path)
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            raise ValueError("token path is not a regular file")
        if stat.S_IMODE(info.st_mode) & 0o077:
            raise ValueError("token file permissions are too broad")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags)
        try:
            opened = os.fstat(fd)
            if not stat.S_ISREG(opened.st_mode):
                raise ValueError("token path is not a regular file")
            if stat.S_IMODE(opened.st_mode) & 0o077:
                raise ValueError("token file permissions are too broad")
            raw = os.read(fd, 513)
        finally:
            os.close(fd)
        token = raw.decode("utf-8").strip()
        if not token or len(token) > 512 or any(ch.isspace() for ch in token):
            raise ValueError("token file content is invalid")
        return token

    def helper_audit(self, timeout=10):
        try:
            return self.helper.audit(timeout=timeout)
        except ProbeError as exc:
            self.event("audit_failed", exc.message)
            raise ScenarioError("blocked", "environment_unsupported",
                                "server audit failed: %s" % exc.message)

    def audit_target(self, audit, component):
        for proc in audit.get("processes") or []:
            if isinstance(proc, dict) and proc.get("name") == component:
                return proc
        return None

    def fuse_op(self, op, path, seed=1, size=0, timeout=15):
        script = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              "chaos_fuse_op.py")
        argv = [sys.executable, script, "--op", op, "--path", path,
                "--seed", str(seed), "--size", str(size)]
        try:
            proc = subprocess.run(argv, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True,
                                  timeout=max(1, min(timeout, self.slot_remaining())))
        except subprocess.TimeoutExpired:
            return {"ok": False, "op": op, "timeout": True, "error": "timeout"}
        except OSError as exc:
            return {"ok": False, "op": op, "error": str(exc)}
        line = (proc.stdout or "").strip().splitlines()
        try:
            result = json.loads(line[-1]) if line else {}
        except ValueError:
            result = {}
        if not isinstance(result, dict):
            result = {}
        result.setdefault("ok", False)
        if proc.returncode != 0 and not result.get("error"):
            result["error"] = "exit %d" % proc.returncode
        result["op"] = op
        return result

    def remove_tree(self, path, timeout=20):
        script = ("import shutil,sys\n"
                  "shutil.rmtree(sys.argv[1])\n")
        try:
            proc = subprocess.run([sys.executable, "-c", script, path],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  text=True, timeout=max(1, min(timeout, self.slot_remaining())))
        except subprocess.TimeoutExpired:
            return "timeout removing scenario path"
        except OSError as exc:
            return str(exc)
        if proc.returncode != 0:
            return (proc.stderr or "remove failed").strip()[-200:]
        return None

    def setup_baseline(self):
        self.phase = "steady_state"
        self.event("baseline_start")
        proc = self.fuse_op("mkdir", self.scenario_root, timeout=15)
        if not proc.get("ok"):
            raise ScenarioError("blocked", "environment_unsupported",
                                "cannot create scenario root: %s" % proc.get("error"),
                                "baseline_prepare")
        baseline = os.path.join(self.scenario_root, "baseline")
        proc = self.fuse_op("mkdir", baseline, timeout=15)
        if not proc.get("ok"):
            raise ScenarioError("blocked", "environment_unsupported",
                                "cannot create baseline directory: %s" % proc.get("error"),
                                "baseline_prepare")
        for name, seed, size in BASELINE_FILES:
            path = os.path.join(baseline, name)
            proc = self.fuse_op("write", path, seed=seed, size=size, timeout=20)
            if not proc.get("ok"):
                raise ScenarioError("blocked", "environment_unsupported",
                                    "baseline write failed for %s: %s"
                                    % (name, proc.get("error")), "steady_state_write")
        ok, detail = self.verify_baseline()
        if not self.check("steady_state_baseline", ok, detail):
            raise ScenarioError("blocked", "environment_unsupported",
                                "steady-state baseline failed: %s" % detail,
                                "steady_state_baseline")
        self.phase = "evidence"
        try:
            audit = self.helper_audit()
        except ScenarioError:
            raise
        self.initial_audit = audit
        self.environment_full["server_initial"] = audit
        self.environment_full["client_initial"] = client_snapshot()
        self.check("server_cluster_ready", audit.get("cluster_state") == "ready",
                   "state=%s" % audit.get("cluster_state"))
        component = self.scenario.get("fault", {}).get("component")
        if component in ("master", "worker"):
            proc = self.audit_target(audit, component)
            self.check("component_initial_alive",
                       bool(proc and proc.get("alive")),
                       "%s=%s" % (component, proc.get("state") if proc else "missing"))
        self.event("steady_state_ready")

    def verify_baseline(self):
        baseline = os.path.join(self.scenario_root, "baseline")
        errors = []
        for name, seed, size in BASELINE_FILES:
            path = os.path.join(baseline, name)
            result = self.fuse_op("read", path, timeout=15)
            if not result.get("ok"):
                errors.append("%s:%s" % (name, result.get("error") or result.get("timeout")))
                continue
            expected = hashlib.sha256(payload(seed, size)).hexdigest()
            if result.get("sha256") != expected or result.get("size") != size:
                errors.append("%s:corrupt" % name)
        return (not errors), "; ".join(errors)[:200]

    def verify_recovery_write(self):
        path = os.path.join(self.scenario_root, "recovery.bin")
        name, seed, size = RECOVERY_FILE
        result = self.fuse_op("write", path, seed=seed, size=size, timeout=20)
        if not result.get("ok"):
            return False, "write failed: %s" % (result.get("error") or result.get("timeout"))
        expected = hashlib.sha256(payload(seed, size)).hexdigest()
        if result.get("sha256") != expected:
            return False, "write checksum mismatch"
        result = self.fuse_op("read", path, timeout=15)
        if not result.get("ok"):
            return False, "read failed: %s" % (result.get("error") or result.get("timeout"))
        if result.get("sha256") != expected or result.get("size") != size:
            return False, "read checksum mismatch"
        return True, "size=%d" % size

    def wait_baseline_recovered(self, timeout=30):
        deadline = time.monotonic() + min(timeout, self.slot_remaining())
        last = "no attempt"
        while time.monotonic() < deadline:
            ok, last = self.verify_baseline()
            if ok:
                return True, last
            time.sleep(0.5)
        return False, last

    def scenario_fault_failpoint(self):
        fault = self.scenario["fault"]
        expect = self.scenario["expect"]
        endpoint = fault["endpoint"]
        if endpoint not in self.fault_clients:
            raise ScenarioError("blocked", "environment_unsupported",
                                "unsupported fault endpoint %s" % endpoint)
        client = self.fault_clients[endpoint]
        rule_id = fault["rule_id"]
        point = fault["point"]
        action = dict(fault["action"])
        action_type = action.get("type")
        trigger = dict(fault.get("trigger") or {})
        trigger.setdefault("seed", self.seed)
        self.state_flags["rule_endpoint"] = endpoint
        self.state_flags["rule_id"] = rule_id

        self.phase = "preflight"
        try:
            status = client.status(timeout=10)
        except ProbeError as exc:
            raise ScenarioError("blocked", "environment_unsupported",
                                "fault status request failed: %s" % exc.message)
        points = {item.get("name"): item for item in status.get("points") or []
                  if isinstance(item, dict)}
        view = points.get(point)
        if not self.check("fault_point_registered", view is not None, point):
            raise ScenarioError("blocked", "environment_unsupported",
                                "fault point %s is not registered" % point,
                                "fault_point_registered")
        actions = view.get("actions") or []
        if not self.check("fault_action_supported", action_type in actions,
                          "action=%s" % action_type):
            raise ScenarioError("blocked", "environment_unsupported",
                                "fault action %s is not supported at %s"
                                % (action_type, point), "fault_action_supported")
        existing = [rule.get("id") for rule in status.get("rules") or []
                    if isinstance(rule, dict)]
        if self.check("no_preexisting_rule", not existing, ",".join(existing)[:120]):
            pass
        else:
            raise ScenarioError("blocked", "environment_unsupported",
                                "unexpected preexisting fault rules: %s" % ",".join(existing),
                                "no_preexisting_rule")

        self.phase = "inject"
        self.event("rule_configure_start", "rule=%s point=%s" % (rule_id, point))
        body = {
            "description": "cvtest chaos scenario %s" % self.scenario["id"],
            "point": point,
            "trigger": trigger,
            "action": action,
        }
        matcher = fault.get("matcher")
        if isinstance(matcher, dict) and matcher:
            body["matcher"] = matcher
        try:
            configured = client.configure(rule_id, body, timeout=10)
        except ProbeError as exc:
            if exc.status in (400, 404, 409, 422):
                raise ScenarioError("blocked", "environment_unsupported",
                                    "rule configuration rejected: %s" % exc.message,
                                    "rule_configured")
            raise ScenarioError("invalid", "harness_error",
                                "rule configuration failed: %s" % exc.message,
                                "rule_configured")
        if not self.check("rule_configured", configured.get("id") == rule_id,
                          "executions=%s" % configured.get("executions")):
            raise ScenarioError("blocked", "environment_unsupported",
                                "rule configuration response mismatch", "rule_configured")
        self.state_flags["rule_installed"] = True
        self.event("rule_installed", "executions=%s" % configured.get("executions"))

        target = os.path.join(self.scenario_root, "trigger")
        self.phase = "workload"
        self.event("trigger_start", "target_state=%s" % expect.get("target_state"))
        trigger_timeout = min(15, max(5, self.slot_remaining() - 10))
        result = self.fuse_op("mkdir", target, timeout=trigger_timeout)
        latency_ms = result.get("elapsed_ms")
        self.evidence["trigger"] = {
            "op": "mkdir",
            "ok": bool(result.get("ok")),
            "error": result.get("error"),
            "timeout": bool(result.get("timeout")),
            "elapsed_ms": latency_ms,
        }
        self.event("trigger_returned", "ok=%s elapsed_ms=%s error=%s" % (
            result.get("ok"), latency_ms, result.get("error") or result.get("timeout")))

        self.phase = "evidence"
        if action_type == "crash":
            self._crash_evidence(client, rule_id, fault.get("component") or "master")
        else:
            self._poll_rule_execution(client, rule_id)

        if expect.get("trigger") == "failure":
            self.check("trigger_rejected", not result.get("ok"),
                       "error=%s" % (result.get("error") or "none"))
        elif expect.get("trigger") == "success":
            min_latency = int(expect.get("min_latency_ms") or 0)
            ok = bool(result.get("ok"))
            if min_latency:
                ok = ok and isinstance(latency_ms, int) and latency_ms >= min_latency
            self.check("trigger_succeeded", ok,
                       "ok=%s elapsed_ms=%s min=%d" % (result.get("ok"), latency_ms, min_latency))
        elif expect.get("trigger") == "crash":
            self.evidence["trigger"]["crash_expected"] = True

        if action_type != "crash":
            self._remove_rule_and_verify(client, rule_id)
            self.phase = "recover"
            self._check_target_state(expect.get("target_state"))
            ok, detail = self.verify_baseline()
            self.check("baseline_intact", ok, detail)
            ok, detail = self.verify_recovery_write()
            self.check("recovery_write", ok, detail)
            return

        self.phase = "recover"
        self._restart_component(fault.get("component") or "master")
        self._remove_rule_and_verify(client, rule_id)
        ok, detail = self.wait_baseline_recovered(timeout=30)
        self.check("baseline_intact", ok, detail)
        self._check_target_state(expect.get("target_state"))
        ok, detail = self.verify_recovery_write()
        self.check("recovery_write", ok, detail)

    def _remove_rule_and_verify(self, client, rule_id):
        try:
            removed = client.remove(rule_id, timeout=10)
            self.state_flags["rule_installed"] = False
            self.event("rule_remove", "removed=%s" % bool(removed.get("removed")))
        except ProbeError as exc:
            self.event("rule_remove_failed", exc.message)
        try:
            remaining = client.status(timeout=10).get("rules") or []
        except ProbeError as exc:
            self.check("rule_removed", False, "status failed: %s" % exc.message)
            return False
        ids = [rule.get("id") for rule in remaining if isinstance(rule, dict)]
        ok = rule_id not in ids
        self.check("rule_removed", ok, "remaining=%s" % ",".join(ids)[:120])
        if ok:
            self.state_flags.pop("rule_installed", None)
            self.state_flags.pop("rule_id", None)
            self.state_flags.pop("rule_endpoint", None)
        return ok

    def _poll_rule_execution(self, client, rule_id):
        deadline = time.monotonic() + min(5, self.slot_remaining())
        last = None
        while time.monotonic() < deadline:
            try:
                view = client.rule(rule_id, timeout=5)
            except ProbeError as exc:
                self.event("rule_poll_failed", exc.message)
                view = None
            if isinstance(view, dict):
                last = view
                executions = view.get("executions") or 0
                if executions > 0:
                    self.evidence["rule"] = {
                        "evaluations": view.get("evaluations"),
                        "matches": view.get("matches"),
                        "executions": executions,
                    }
                    self.check("fault_hit", True, "executions=%d matches=%s"
                               % (executions, view.get("matches")))
                    return
            time.sleep(0.1)
        if last is not None:
            self.evidence["rule"] = {
                "evaluations": last.get("evaluations"),
                "matches": last.get("matches"),
                "executions": last.get("executions") or 0,
            }
        self.check("fault_hit", False, "rule executions stayed zero")
        if self.reason is None:
            self.reason = "fault_not_reached"
            self.status = "failed"

    def _crash_evidence(self, client, rule_id, component):
        deadline = time.monotonic() + min(12, self.slot_remaining())
        marker = "[curvine-fault] crash action executed for rule %s" % rule_id
        seen_marker = False
        dead = False
        last_audit = None
        while time.monotonic() < deadline:
            try:
                audit = self.helper.audit(timeout=5)
                last_audit = audit
            except ProbeError:
                audit = None
            if audit:
                proc = self.audit_target(audit, component)
                if proc and not proc.get("alive"):
                    dead = True
                markers = audit.get("crash_markers") or {}
                lines = markers.get(component) or []
                if any(marker in line for line in lines):
                    seen_marker = True
                if dead and seen_marker:
                    break
            time.sleep(0.2)
        self.evidence["crash"] = {
            "component": component,
            "marker_matched": seen_marker,
            "process_dead": dead,
            "rule_id": rule_id,
        }
        self.check("crash_marker", seen_marker,
                   "marker for rule %s" % rule_id)
        self.check("process_dead", dead, component)
        if last_audit is not None:
            proc = self.audit_target(last_audit, component)
            self.evidence["process_state"] = proc
        if not dead:
            if self.reason is None:
                self.reason = "fault_not_reached"
                self.status = "failed"
        if not seen_marker:
            if self.reason is None:
                self.reason = "fault_not_reached"
                self.status = "failed"

    def _check_target_state(self, expected):
        if not expected:
            return
        if expected not in ("present", "absent"):
            raise ScenarioError("blocked", "environment_unsupported",
                                "unsupported target state %r" % (expected,),
                                "target_state_expected")
        target = os.path.join(self.scenario_root, "trigger")
        result = self.fuse_op("stat", target, timeout=15)
        present = bool(result.get("ok"))
        timed_out = bool(result.get("timeout"))
        err_no = result.get("errno") if isinstance(result.get("errno"), int) else None
        self.evidence["target"] = {
            "expected": expected,
            "present": present,
            "is_dir": bool(result.get("is_dir")) if present else False,
            "timeout": timed_out,
            "errno": err_no,
            "error": result.get("error"),
        }
        if expected == "present":
            ok = present and bool(result.get("is_dir"))
            detail = "present=%s is_dir=%s" % (present, result.get("is_dir"))
        else:
            ok = (not present) and (not timed_out) and err_no == errno.ENOENT
            detail = "present=%s timeout=%s errno=%s" % (present, timed_out, err_no)
        self.check("target_state_%s" % expected, ok, detail)

    def _restart_component(self, component, timeout=None):
        timeout = timeout or min(210, max(30, self.slot_remaining() - 5))
        self.event("restart_start", component)
        try:
            result = self.helper.action({"action": "restart", "target": component},
                                        timeout=timeout)
        except ProbeError as exc:
            raise ScenarioError("failed", "recovery_failed",
                                "restart %s failed: %s" % (component, exc.message),
                                "component_restarted")
        self.evidence.setdefault("restarts", []).append({
            "component": component,
            "old_pid": result.get("old_pid"),
            "new_pid": (result.get("process") or {}).get("pid"),
        })
        self.check("component_restarted", bool(result.get("ok")),
                   "old_pid=%s new_pid=%s" % (
                       result.get("old_pid"),
                       (result.get("process") or {}).get("pid")))
        self.event("restart_done", component)
        return result

    def _scenario_process(self):
        fault = self.scenario["fault"]
        component = fault["component"]
        operation = fault.get("operation")
        if component not in ("master", "worker") or operation not in ("kill", "pause"):
            raise ScenarioError("blocked", "environment_unsupported",
                                "unsupported process fault")
        self.phase = "inject"
        action = "pause" if operation == "pause" else "kill"
        body = {"action": action, "target": component}
        if action == "kill":
            body["signal"] = fault.get("signal") or "SIGKILL"
        self.event("inject_%s" % action, component)
        try:
            result = self.helper.action(body, timeout=15)
        except ProbeError as exc:
            raise ScenarioError("failed", "fault_not_reached",
                                "injection action failed: %s" % exc.message,
                                "fault_action_ok")
        self.evidence["injection"] = {
            "action": action, "target": component, "signal": result.get("signal"),
            "pid": result.get("pid"), "pgid": result.get("pgid"),
            "state": result.get("state"), "alive": result.get("alive"),
        }
        if not self.check("fault_action_ok", bool(result.get("ok")), action):
            raise ScenarioError("failed", "fault_not_reached",
                                "injection action returned failure", "fault_action_ok")
        self.phase = "workload"
        if operation == "kill":
            observed = self._wait_process_dead(component)
            expected = "process_dead"
            self.state_flags["killed_component"] = component
        else:
            observed = self._wait_process_stopped(component, True)
            expected = "process_stopped"
            self.state_flags["paused_component"] = component
        self.evidence["operation_observed"] = observed
        self.check("operation_observed", observed == expected, observed or "unknown")
        if operation == "kill":
            self.phase = "recover"
            self._restart_component(component)
            self.state_flags.pop("killed_component", None)
        else:
            self.phase = "recover"
            self.event("inject_resume", component)
            try:
                resumed_action = self.helper.action(
                    {"action": "resume", "target": component}, timeout=15)
            except ProbeError as exc:
                raise ScenarioError("failed", "recovery_failed",
                                    "resume failed: %s" % exc.message, "process_resumed")
            if not resumed_action.get("ok"):
                raise ScenarioError("failed", "recovery_failed",
                                    "resume action returned failure", "process_resumed")
            self.state_flags.pop("paused_component", None)
            resumed = self._wait_process_stopped(component, False)
            if not self.check("process_resumed", resumed == "process_running",
                              "%s=%s" % (component, resumed)):
                raise ScenarioError("failed", "recovery_failed",
                                    "process did not leave stopped state",
                                    "process_resumed")
        try:
            audit = self.helper_audit()
        except ScenarioError:
            raise
        self.final_audit = audit
        self.environment_full["server_final"] = audit
        proc = self.audit_target(audit, component)
        self.check("component_alive_after_recovery", bool(proc and proc.get("alive")),
                   "%s=%s" % (component, proc.get("state") if proc else "missing"))
        endpoint = "master_rpc" if component == "master" else "worker_rpc"
        reach = ((audit.get("endpoints") or {}).get(endpoint) or {}).get("reachable")
        self.check("endpoint_reachable_after_recovery", bool(reach), endpoint)
        ok, detail = self.wait_baseline_recovered(timeout=30)
        self.check("baseline_intact", ok, detail)
        ok, detail = self.verify_recovery_write()
        self.check("recovery_write", ok, detail)

    def _wait_process_dead(self, component, timeout=15):
        deadline = time.monotonic() + min(timeout, self.slot_remaining())
        while time.monotonic() < deadline:
            try:
                audit = self.helper.audit(timeout=5)
                proc = self.audit_target(audit, component)
                if proc and not proc.get("alive"):
                    self.evidence["process_state"] = proc
                    return "process_dead"
            except ProbeError:
                pass
            time.sleep(0.2)
        return "timeout"

    def _wait_process_stopped(self, component, stopped, timeout=10):
        deadline = time.monotonic() + min(timeout, self.slot_remaining())
        proc = None
        while time.monotonic() < deadline:
            try:
                audit = self.helper.audit(timeout=5)
                proc = self.audit_target(audit, component)
                state = proc.get("state") if proc else ""
                if stopped and state in ("T", "t"):
                    self.evidence["process_state"] = proc
                    return "process_stopped"
                if not stopped and proc and proc.get("alive") and state not in ("T", "t"):
                    self.evidence["process_state"] = proc
                    return "process_running"
            except ProbeError:
                pass
            time.sleep(0.2)
        self.evidence["process_state"] = proc
        return "timeout"

    def scenario_fill(self):
        fault = self.scenario["fault"]
        target = fault.get("target")
        size_mb = fault.get("size_mb")
        if target not in ("meta", "journal", "worker_data") or \
                not isinstance(size_mb, int) or isinstance(size_mb, bool) or \
                size_mb <= 0 or size_mb > 2048:
            raise ScenarioError("blocked", "environment_unsupported",
                                "unsupported fill fault definition")
        initial = self.initial_audit or self.helper_audit()
        stale = [item for item in initial.get("fill") or []
                 if isinstance(item, dict) and item.get("target") == target]
        if not self.check("fill_target_clean", not stale, "existing=%d" % len(stale)):
            raise ScenarioError("blocked", "environment_unsupported",
                                "stale fill file present on target", "fill_target_clean")
        disk_before = ((initial.get("disk") or {}).get(target) or {}).get("free")
        self.phase = "inject"
        self.event("inject_fill", "%s %dMiB" % (target, size_mb))
        self.state_flags["fill_target"] = target
        try:
            result = self.helper.action(
                {"action": "fill", "target": target, "size_mb": size_mb}, timeout=60)
        except ProbeError as exc:
            raise ScenarioError("blocked" if exc.status in (400, 409) else "failed",
                                "environment_unsupported" if exc.status in (400, 409)
                                else "fault_not_reached",
                                "fill action failed: %s" % exc.message, "fault_action_ok")
        self.evidence["injection"] = {
            "action": "fill", "target": target, "bytes": result.get("bytes"),
            "size_mb": size_mb,
        }
        if not self.check("fault_action_ok", bool(result.get("ok")), "bytes=%s" % result.get("bytes")):
            raise ScenarioError("failed", "fault_not_reached",
                                "fill action returned failure", "fault_action_ok")
        self.phase = "workload"
        audit = self.helper_audit()
        self.environment_full["server_during_fill"] = audit
        fills = [item for item in audit.get("fill") or []
                 if item.get("target") == target]
        present = bool(fills) and fills[0].get("size") == size_mb * 1024 * 1024
        self.evidence["fill"] = {
            "present": present,
            "files": fills,
            "disk_before_free": disk_before,
            "disk_during_free": ((audit.get("disk") or {}).get(target) or {}).get("free"),
        }
        self.check("operation_observed", present, "fill_present" if present else "missing")
        proc = self.audit_target(audit, "worker")
        self.check("worker_alive_during_fill", bool(proc and proc.get("alive")),
                   "state=%s" % (proc.get("state") if proc else "missing"))
        ok, detail = self.verify_baseline()
        self.check("baseline_intact_during_fill", ok, detail)
        self.phase = "recover"
        try:
            cleaned = self.helper.action({"action": "clean_fill", "target": target}, timeout=30)
        except ProbeError as exc:
            raise ScenarioError("failed", "cleanup_failed",
                                "clean fill failed: %s" % exc.message, "fill_cleaned")
        if cleaned.get("ok") is True:
            self.state_flags.pop("fill_target", None)
        self.check("fill_cleaned", bool(cleaned.get("ok")),
                   "removed=%d" % len(cleaned.get("removed") or []))
        audit = self.helper_audit()
        disk_after = ((audit.get("disk") or {}).get(target) or {}).get("free")
        tolerance = 16 * 1024 * 1024
        # XFS can lag behind unlink when returning freed blocks to statvfs.
        release_deadline = time.monotonic() + self.fill_release_timeout
        while (isinstance(disk_before, int) and isinstance(disk_after, int)
               and disk_after < disk_before - tolerance
               and time.monotonic() < release_deadline):
            time.sleep(0.2)
            audit = self.helper_audit()
            disk_after = ((audit.get("disk") or {}).get(target) or {}).get("free")
        self.final_audit = audit
        self.environment_full["server_final"] = audit
        remaining = [item for item in audit.get("fill") or [] if item.get("target") == target]
        self.check("fill_file_absent", not remaining, "remaining=%d" % len(remaining))
        released = None
        if isinstance(disk_before, int) and isinstance(disk_after, int):
            released = disk_after - disk_before
            self.check("disk_space_released",
                       disk_after >= disk_before - tolerance,
                       "delta_bytes=%d tolerance=%d" % (released, tolerance))
        self.evidence["fill"]["disk_after_clean_free"] = disk_after
        self.evidence["fill"]["disk_delta_bytes"] = released
        ok, detail = self.wait_baseline_recovered(timeout=30)
        self.check("baseline_intact", ok, detail)
        ok, detail = self.verify_recovery_write()
        self.check("recovery_write", ok, detail)

    def scenario_fuse(self):
        fault = self.scenario["fault"]
        if fault.get("component") != "fuse" or fault.get("operation") != "kill":
            raise ScenarioError("blocked", "environment_unsupported",
                                "unsupported fuse fault definition")
        paths = lifecycle.instance_paths(self.manifest)
        cluster = lifecycle.read_cluster(paths)
        if cluster is None:
            raise ScenarioError("blocked", "environment_unsupported",
                                "client cluster.json is absent")
        fuse_proc = None
        for proc in cluster.get("processes") or []:
            if proc.get("name") == "fuse":
                fuse_proc = proc
                break
        if not fuse_proc:
            raise ScenarioError("blocked", "environment_unsupported",
                                "fuse process is not recorded")
        pid = fuse_proc.get("pid")
        pgid = fuse_proc.get("pgid") or pid
        if not isinstance(pid, int) or not isinstance(pgid, int) or pid <= 1 or pgid <= 1:
            raise ScenarioError("blocked", "environment_unsupported",
                                "fuse pid is not safe to signal")
        comm = proc_comm(pid)
        if not self.check("fuse_process_identified", comm == "curvine-fuse",
                          "pid=%d comm=%s" % (pid, comm)):
            raise ScenarioError("blocked", "environment_unsupported",
                                "fuse process identity mismatch", "fuse_process_identified")
        self.phase = "inject"
        self.event("inject_fuse_kill", "pid=%d pgid=%d" % (pid, pgid))
        try:
            os.killpg(pgid, signal.SIGKILL)
        except OSError as exc:
            raise ScenarioError("failed", "fault_not_reached",
                                "cannot signal fuse process group: %s" % exc,
                                "fault_action_ok")
        self.state_flags["fuse_killed"] = True
        self.check("fault_action_ok", True, "SIGKILL pid=%d" % pid)
        self.phase = "workload"
        deadline = time.monotonic() + min(15, self.slot_remaining())
        dead = False
        while time.monotonic() < deadline:
            state = proc_state(pid)
            if not state or state == "Z":
                dead = True
                break
            time.sleep(0.1)
        obs = "process_dead" if dead else "timeout"
        self.evidence["injection"] = {"action": "kill", "target": "fuse", "old_pid": pid,
                                      "state": proc_state(pid) or "gone"}
        self.evidence["operation_observed"] = obs
        self.check("operation_observed", dead, obs)
        self.phase = "recover"
        self.event("fuse_restart_start")
        try:
            result = lifecycle.restart_fuse(
                self.manifest, self.ports, topology=self.topology,
                log=lambda line: self.event("lifecycle", line))
        except lifecycle.DeployFailure as exc:
            raise ScenarioError("failed", "recovery_failed",
                                "fuse restart failed: %s/%s: %s"
                                % (exc.phase, exc.reason, exc.message),
                                "component_restarted")
        self.state_flags.pop("fuse_killed", None)
        new_proc = result.get("process") or {}
        self.evidence["restarts"] = [{"component": "fuse",
                                      "old_pid": result.get("old_pid"),
                                      "new_pid": new_proc.get("pid")}]
        self.check("component_restarted",
                   bool(new_proc.get("pid")) and new_proc.get("pid") != pid,
                   "old_pid=%s new_pid=%s" % (result.get("old_pid"), new_proc.get("pid")))
        self.event("fuse_restart_done")
        ok, detail = self.wait_baseline_recovered(timeout=30)
        self.check("baseline_intact", ok, detail)
        ok, detail = self.verify_recovery_write()
        self.check("recovery_write", ok, detail)

    def finalize_status(self):
        if self.cleanup_failures and self.status in (None, "passed"):
            self.status = "failed"
            self.reason = "cleanup_failed"
            return
        failed = [item for item in self.checks if not item["ok"]]
        if not failed:
            if self.status is None:
                self.status = "passed"
                self.reason = None
            return
        if self.status in ("invalid", "blocked", "aborted"):
            return
        if self.status == "failed" and self.reason:
            return
        priorities = (
            ("fault_hit", "fault_not_reached"),
            ("fault_point_registered", "environment_unsupported"),
            ("fault_action_supported", "environment_unsupported"),
            ("no_preexisting_rule", "environment_unsupported"),
            ("rule_configured", "environment_unsupported"),
            ("mount_present", "environment_unsupported"),
            ("baseline_prepare", "environment_unsupported"),
            ("steady_state_write", "environment_unsupported"),
            ("steady_state_baseline", "environment_unsupported"),
            ("component_initial_alive", "environment_unsupported"),
            ("server_cluster_ready", "environment_unsupported"),
            ("fuse_process_identified", "environment_unsupported"),
            ("operation_observed", "fault_not_reached"),
            ("crash_marker", "fault_not_reached"),
            ("process_dead", "fault_not_reached"),
            ("fault_action_ok", "fault_not_reached"),
            ("trigger_rejected", "oracle_safety_violation"),
            ("trigger_succeeded", "oracle_safety_violation"),
            ("target_state_present", "oracle_safety_violation"),
            ("target_state_absent", "oracle_safety_violation"),
            ("baseline_intact", "oracle_safety_violation"),
            ("baseline_intact_during_fill", "oracle_safety_violation"),
            ("worker_alive_during_fill", "oracle_safety_violation"),
            ("fill_target_clean", "environment_unsupported"),
            ("target_state_expected", "environment_unsupported"),
            ("component_restarted", "recovery_failed"),
            ("process_resumed", "recovery_failed"),
            ("component_alive_after_recovery", "recovery_failed"),
            ("endpoint_reachable_after_recovery", "recovery_failed"),
            ("recovery_write", "recovery_failed"),
            ("rule_removed", "cleanup_failed"),
            ("fill_cleaned", "cleanup_failed"),
            ("fill_file_absent", "cleanup_failed"),
            ("disk_space_released", "cleanup_failed"),
            ("external_interference", "external_interference"),
            ("control_helper_ready", "environment_unsupported"),
        )
        names = {item["name"] for item in failed}
        for name, reason in priorities:
            if name in names:
                self.status = "failed"
                self.reason = reason
                return
        self.status = "failed"
        self.reason = "oracle_safety_violation"

    def observe_environment(self):
        if self.initial_audit is None:
            return
        try:
            final = self.final_audit
            if final is None:
                final = self.helper.audit(timeout=5)
                self.final_audit = final
                self.environment_full["server_final"] = final
        except ProbeError as exc:
            self.interference.append({
                "kind": "audit_unavailable_final", "severity": "warning",
                "detail": exc.message,
            })
            return
        self.environment_full["client_final"] = client_snapshot()
        initial = self.initial_audit
        skew = self.helper.last_skew_ms
        env = {
            "server_clock_skew_ms": skew,
            "server_boot_id_changed": initial.get("boot_id") != final.get("boot_id"),
            "server_hostname_changed": initial.get("hostname") != final.get("hostname"),
            "server_load1": (final.get("loadavg") or [None])[0],
            "server_cpu_count": final.get("cpu_count"),
            "server_mem_available_kb": (final.get("meminfo_kb") or {}).get("MemAvailable"),
            "server_work_disk_free": ((final.get("disk") or {}).get("work") or {}).get("free"),
            "interference_count": len(self.interference),
        }
        if env["server_boot_id_changed"]:
            self.interference.append({"kind": "server_boot_id_changed", "severity": "critical",
                                      "detail": "server boot_id changed during scenario"})
        if env["server_hostname_changed"]:
            self.interference.append({"kind": "server_hostname_changed", "severity": "warning",
                                      "detail": "server hostname changed during scenario"})
        if isinstance(skew, int):
            limit = 5000
            if abs(skew) > limit:
                severity = "critical" if abs(skew) > 30000 else "warning"
                self.interference.append({
                    "kind": "server_clock_skew", "severity": severity,
                    "detail": "observed server clock skew %d ms" % skew,
                })
        load1 = env["server_load1"]
        cpus = env["server_cpu_count"] or 1
        if isinstance(load1, (int, float)) and load1 > max(4.0, cpus * 2.0):
            self.interference.append({"kind": "server_load_high", "severity": "warning",
                                      "detail": "load1=%.2f cpu=%s" % (load1, cpus)})
        mem = final.get("meminfo_kb") or {}
        total = mem.get("MemTotal")
        avail = mem.get("MemAvailable")
        if isinstance(total, int) and isinstance(avail, int) and total > 0 and avail < total * 0.1:
            self.interference.append({"kind": "server_memory_low", "severity": "warning",
                                      "detail": "MemAvailable=%d MemTotal=%d" % (avail, total)})
        work_free = env["server_work_disk_free"]
        if isinstance(work_free, int) and work_free < 1024 * 1024 * 1024:
            self.interference.append({"kind": "server_disk_low", "severity": "warning",
                                      "detail": "work disk free=%d" % work_free})
        client = self.environment_full.get("client_final") or {}
        cload = (client.get("loadavg") or [None])[0]
        ccpus = client.get("cpu_count") or 1
        if isinstance(cload, (int, float)) and cload > max(4.0, ccpus * 2.0):
            self.interference.append({"kind": "client_load_high", "severity": "warning",
                                      "detail": "load1=%.2f cpu=%s" % (cload, ccpus)})
        cmem = client.get("meminfo_kb") or {}
        if isinstance(cmem.get("MemTotal"), int) and cmem.get("MemTotal") > 0:
            if isinstance(cmem.get("MemAvailable"), int) and \
                    cmem["MemAvailable"] < cmem["MemTotal"] * 0.1:
                self.interference.append({"kind": "client_memory_low", "severity": "warning",
                                          "detail": "MemAvailable=%d MemTotal=%d"
                                          % (cmem["MemAvailable"], cmem["MemTotal"])})
        env["interference_count"] = len(self.interference)
        self.environment_summary = env
        critical = [item for item in self.interference if item["severity"] == "critical"]
        if critical and self.status in (None, "passed"):
            self.status = "invalid"
            self.reason = "external_interference"
            self.check("external_interference", False,
                       "; ".join(item["kind"] for item in critical))
        elif self.interference:
            self.check("external_interference", True,
                       "warnings=%d" % len(self.interference))

    def cleanup(self):
        self.phase = "cleanup"
        steps = self.cleanup_steps

        def step(name, fn):
            try:
                ok, detail = fn()
            except Exception as exc:  # cleanup must never mask the scenario report
                ok, detail = False, "%s: %s" % (exc.__class__.__name__, str(exc)[:160])
            steps.append({"step": name, "ok": bool(ok), "detail": detail})
            self.event("cleanup_" + name, "ok=%s %s" % (ok, detail or ""))
            if not ok:
                self.cleanup_failures.append(name)
            return bool(ok)

        if self.state_flags.get("paused_component"):
            component = self.state_flags["paused_component"]

            def resume():
                try:
                    result = self.helper.action({"action": "resume", "target": component},
                                                timeout=10)
                    ok = bool(result.get("ok"))
                except ProbeError as exc:
                    return False, exc.message
                if ok:
                    self.state_flags.pop("paused_component", None)
                return ok, component
            step("resume_process", resume)

        if self.state_flags.get("killed_component"):
            component = self.state_flags["killed_component"]

            def restart_killed():
                try:
                    result = self._restart_component(component)
                    ok = bool(result.get("ok"))
                except ScenarioError as exc:
                    return False, exc.message
                if ok:
                    self.state_flags.pop("killed_component", None)
                return ok, component
            step("restart_killed_process", restart_killed)

        if self.state_flags.get("fill_target"):
            target = self.state_flags["fill_target"]

            def clean_fill():
                try:
                    result = self.helper.action(
                        {"action": "clean_fill", "target": target}, timeout=20)
                    ok = bool(result.get("ok"))
                except ProbeError as exc:
                    return False, exc.message
                if ok:
                    self.state_flags.pop("fill_target", None)
                return ok, target
            step("clean_fill", clean_fill)

        if self.state_flags.get("fuse_killed"):
            def restart_fuse():
                try:
                    result = lifecycle.restart_fuse(
                        self.manifest, self.ports, topology=self.topology,
                        log=lambda line: self.event("cleanup_lifecycle", line))
                except lifecycle.DeployFailure as exc:
                    return False, "%s/%s: %s" % (exc.phase, exc.reason, exc.message)
                pid = (result.get("process") or {}).get("pid")
                if pid:
                    self.state_flags.pop("fuse_killed", None)
                return bool(pid), "fuse"
            step("restart_fuse", restart_fuse)

        if self.state_flags.get("rule_installed") or self.state_flags.get("rule_id"):
            endpoint = self.state_flags.get("rule_endpoint")
            rule_id = self.state_flags.get("rule_id")
            client = self.fault_clients.get(endpoint)

            def clear_rules():
                if client is None:
                    return False, "no fault endpoint recorded"
                errors = []
                if rule_id:
                    try:
                        client.remove(rule_id, timeout=10)
                    except ProbeError as exc:
                        errors.append("remove: %s" % exc.message)
                try:
                    status = client.status(timeout=10)
                    ids = [rule.get("id") for rule in status.get("rules") or []
                           if isinstance(rule, dict)]
                    if rule_id and rule_id in ids:
                        try:
                            client.clear(timeout=10)
                            status = client.status(timeout=10)
                            ids = [rule.get("id") for rule in status.get("rules") or []
                                   if isinstance(rule, dict)]
                        except ProbeError as exc:
                            errors.append("clear: %s" % exc.message)
                    if ids:
                        errors.append("remaining=%s" % ",".join(str(i) for i in ids))
                except ProbeError as exc:
                    errors.append("status: %s" % exc.message)
                if not errors:
                    self.state_flags.pop("rule_installed", None)
                    self.state_flags.pop("rule_id", None)
                    self.state_flags.pop("rule_endpoint", None)
                return (not errors), "; ".join(errors) or "no rules remain"
            step("clear_fault_rules", clear_rules)

        if self.scenario_root:
            root = self.scenario_root

            def remove_root():
                remaining = self.remove_tree(root, timeout=20)
                if remaining:
                    if "No such file or directory" in remaining:
                        return True, "absent"
                    return False, remaining
                return True, "removed"
            step("remove_scenario_files", remove_root)

    def write_fragment(self):
        self.phase = "finished"
        os.makedirs(self.output_dir, exist_ok=True)
        duration_ms = int((time.monotonic() - self.started_monotonic) * 1000)
        status = self.status or "passed"
        if self.cleanup_failures:
            if status == "passed":
                status = "failed"
                self.reason = "cleanup_failed"
            elif status in ("invalid", "blocked", "aborted") and self.reason is None:
                self.reason = "cleanup_failed"
        if status == "passed":
            self.reason = None
        elif self.reason is None:
            self.reason = "harness_error"
        if self.reason is not None and self.reason not in REASONS:
            self.reason = "harness_error"
        if status not in ALLOWED_STATUSES:
            status = "invalid"
            self.reason = "harness_error"
        self.event("scenario_finished", "status=%s reason=%s" % (status, self.reason or "-"))
        fragment = {
            "schema_version": 1,
            "id": self.scenario["id"] if self.scenario else self.env.get("CHAOS_SCENARIO"),
            "job_id": self.env.get("CHAOS_SCENARIO_ID"),
            "title": self.scenario.get("title") if self.scenario else None,
            "category": self.scenario.get("category") if self.scenario else None,
            "fault_class": self.scenario.get("fault_class") if self.scenario else None,
            "status": status,
            "reason": self.reason,
            "seed": self.seed,
            "started_at": self.started_at,
            "finished_at": now_iso(),
            "duration_ms": duration_ms,
            "checks": self.checks,
            "cleanup": {"ok": not self.cleanup_failures,
                        "failures": self.cleanup_failures,
                        "steps": self.cleanup_steps},
            "evidence": self.evidence,
            "environment": getattr(self, "environment_summary", {
                "interference_count": len(self.interference)}),
            "interference": self.interference,
            "timeline": self.timeline,
        }
        path = os.path.join(self.output_dir, "scenario.json")
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(fragment, handle, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(tmp, path)
        env_path = os.path.join(self.output_dir, "environment.json")
        with open(env_path + ".tmp", "w", encoding="utf-8") as handle:
            json.dump(self.environment_full, handle, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(env_path + ".tmp", env_path)
        return 0

    def run(self):
        try:
            self.load_inputs()
            self.setup_baseline()
            self.ensure_time()
            kind = self.scenario["fault"].get("kind")
            if kind == "failpoint":
                self.scenario_fault_failpoint()
            elif kind == "process":
                self._scenario_process()
            elif kind == "fill":
                self.scenario_fill()
            elif kind == "fuse":
                self.scenario_fuse()
            else:
                raise ScenarioError("blocked", "environment_unsupported",
                                    "unsupported fault kind %r" % (kind,))
            self.ensure_time()
        except ScenarioError as exc:
            if self.status is None:
                self.status = exc.status
                self.reason = exc.reason
            if exc.check:
                if not any(item["name"] == exc.check and not item["ok"]
                           for item in self.checks):
                    self.check(exc.check, False, exc.message)
            self.event("scenario_error", "%s/%s: %s" % (exc.status, exc.reason, exc.message))
        except Exception as exc:
            if self.status is None:
                self.status = "invalid"
                self.reason = "harness_error"
            self.event("harness_exception",
                       "%s: %s" % (exc.__class__.__name__, str(exc)[:160]))
            self.log(traceback.format_exc(limit=3))
        finally:
            try:
                self.cleanup()
            except Exception as exc:
                self.cleanup_failures.append("cleanup_harness")
                self.event("cleanup_harness_error", "%s: %s" % (
                    exc.__class__.__name__, str(exc)[:160]))
            self.finalize_status()
            if self.initial_audit is not None:
                try:
                    self.observe_environment()
                except Exception as exc:
                    self.interference.append({
                        "kind": "observability_error", "severity": "warning",
                        "detail": "%s: %s" % (exc.__class__.__name__, str(exc)[:120]),
                    })
            if self.scenario is None:
                self.scenario = {"id": self.env.get("CHAOS_SCENARIO")}
            return self.write_fragment()


def main():
    runner = ScenarioRunner()
    return runner.run()


if __name__ == "__main__":
    sys.exit(main())
