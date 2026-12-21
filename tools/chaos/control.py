#!/usr/bin/env python3
"""Authenticated fault-injection control helper for a split chaos job.

The helper runs inside the server container next to the Curvine master and
worker. It exposes a small HTTP API over the server host's network and accepts
only explicitly allow-listed actions. Every action is appended to a JSONL audit
log. The bearer token is read from the manifest's 0600 token file and is never
written to argv or logs.
"""

import argparse
import hmac
import json
import os
import shutil
import signal
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from cvdeploy import lifecycle, manifest as manifest_mod
from cvdeploy.contract import normalize_topology
from cvdeploy.manifest import ManifestError

MAX_BODY = 64 * 1024
MAX_FILL_MB = 2048
RESERVED_FREE_BYTES = 256 * 1024 * 1024
SIGNALS = {
    "SIGTERM": signal.SIGTERM,
    "TERM": signal.SIGTERM,
    "SIGKILL": signal.SIGKILL,
    "KILL": signal.SIGKILL,
    "SIGSTOP": signal.SIGSTOP,
    "STOP": signal.SIGSTOP,
    "SIGCONT": signal.SIGCONT,
    "CONT": signal.SIGCONT,
}


class ActionError(Exception):
    def __init__(self, status, message):
        self.status = status
        self.message = message
        super().__init__(message)


def now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _read_meminfo():
    values = {}
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as handle:
            for line in handle:
                key, _, rest = line.partition(":")
                if key in ("MemTotal", "MemAvailable", "SwapTotal", "SwapFree"):
                    values[key] = int(rest.split()[0])
    except (OSError, ValueError, IndexError):
        pass
    return values


def _read_uptime():
    try:
        with open("/proc/uptime", "r", encoding="utf-8") as handle:
            return float(handle.read().split()[0])
    except (OSError, ValueError, IndexError):
        return None


def _read_loadavg():
    try:
        with open("/proc/loadavg", "r", encoding="utf-8") as handle:
            parts = handle.read().split()
        return [float(part) for part in parts[:3]]
    except (OSError, ValueError, IndexError):
        return None


def _boot_id():
    try:
        with open("/proc/sys/kernel/random/boot_id", "r", encoding="utf-8") as handle:
            return handle.read().strip()
    except OSError:
        return None


def _disk(path):
    try:
        usage = shutil.disk_usage(path)
        return {"path": path, "total": usage.total, "used": usage.used, "free": usage.free}
    except OSError:
        return None


def _proc_state(pid):
    try:
        with open("/proc/%d/stat" % pid, "r", encoding="utf-8") as handle:
            data = handle.read()
        return data.rsplit(")", 1)[1].split()[0]
    except (OSError, IndexError):
        return ""


def _proc_comm(pid):
    try:
        with open("/proc/%d/comm" % pid, "r", encoding="utf-8") as handle:
            return handle.read().strip()
    except OSError:
        return ""


class Controller:
    def __init__(self, manifest_path, port, log_path, topology, events_path=None):
        if not isinstance(port, int) or isinstance(port, bool) or not 1024 <= port <= 65535:
            raise ActionError(400, "port must be in 1024..65535")
        try:
            self.manifest, self.ports = manifest_mod.load(manifest_path)
        except ManifestError as exc:
            raise ActionError(400, "invalid manifest: %s" % "; ".join(exc.errors))
        try:
            self.topology = normalize_topology(
                role=topology.get("role"),
                master_host=topology.get("master_host"),
                worker_host=topology.get("worker_host"),
                client_host=topology.get("client_host"),
            )
        except ValueError as exc:
            raise ActionError(400, str(exc))
        if self.topology["role"] != "server":
            raise ActionError(400, "chaos control requires the server role")
        fault = self.manifest.get("fault_injection") or {}
        if not isinstance(fault, dict) or fault.get("enabled") is not True:
            raise ActionError(400, "manifest fault_injection is not enabled")
        configured = fault.get("control_port")
        if configured is not None and configured != port:
            raise ActionError(400, "port does not match manifest control_port")
        try:
            self.token = lifecycle._fault_token(self.manifest)
        except ValueError as exc:
            raise ActionError(400, str(exc))
        if not self.token:
            raise ActionError(400, "fault token is missing")
        self.port = port
        self.log_path = log_path
        self.events_path = events_path or os.path.join(
            os.path.dirname(os.path.abspath(log_path)), "chaos-events.jsonl"
        )
        self.paths = lifecycle.instance_paths(self.manifest)
        self.work_dir = os.path.realpath(self.manifest["instance"]["work_dir"])
        self._lock = threading.Lock()

    def log(self, message):
        line = "%s %s\n" % (now_iso(), message)
        try:
            directory = os.path.dirname(os.path.abspath(self.log_path))
            if directory:
                os.makedirs(directory, exist_ok=True)
            with open(self.log_path, "a", encoding="utf-8") as handle:
                handle.write(line)
        except OSError:
            pass

    def event(self, event):
        entry = dict(event)
        entry.setdefault("at", now_iso())
        line = json.dumps(entry, sort_keys=True) + "\n"
        try:
            directory = os.path.dirname(os.path.abspath(self.events_path))
            if directory:
                os.makedirs(directory, exist_ok=True)
            with self._lock:
                with open(self.events_path, "a", encoding="utf-8") as handle:
                    handle.write(line)
        except OSError:
            pass

    # -- observation ----------------------------------------------------

    def cluster(self):
        cluster = lifecycle.read_cluster(self.paths)
        if cluster is None:
            raise ActionError(409, "cluster.json is absent")
        return cluster

    def crash_markers(self):
        markers = {}
        logs = self.paths["logs"]
        for service in ("master", "worker"):
            path = os.path.join(logs, "%s.out" % service)
            found = []
            try:
                with open(path, "rb") as handle:
                    handle.seek(0, os.SEEK_END)
                    size = handle.tell()
                    handle.seek(max(0, size - 262144))
                    tail = handle.read().decode("utf-8", "replace")
                for line in tail.splitlines():
                    if "[curvine-fault] crash action executed for rule " in line:
                        found.append(line.strip()[:240])
            except OSError:
                pass
            markers[service] = found[-5:]
        return markers

    def audit(self):
        cluster = lifecycle.read_cluster(self.paths)
        processes = []
        if cluster is not None:
            for proc in cluster.get("processes", []):
                pid = proc.get("pid")
                state = _proc_state(pid) if isinstance(pid, int) else ""
                processes.append({
                    "name": proc.get("name"),
                    "pid": pid,
                    "pgid": proc.get("pgid"),
                    "state": state,
                    "alive": bool(state) and state != "Z",
                    "comm": _proc_comm(pid) if isinstance(pid, int) else "",
                })
        endpoints = {}
        hosts = {
            "master": self.topology["master_host"],
            "worker": self.topology["worker_host"],
        }
        for name in ("master_rpc", "worker_rpc", "master_web"):
            port = self.ports[name]
            host = hosts["master"] if name.startswith("master") else hosts["worker"]
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(0.5)
            try:
                sock.connect((host, port))
                reachable = True
            except OSError:
                reachable = False
            finally:
                sock.close()
            endpoints[name] = {"host": host, "port": port, "reachable": reachable}
        dirs = self.manifest["dirs"]
        disk_paths = {
            "work": dirs["meta"],
            "meta": dirs["meta"],
            "journal": dirs["journal"],
            "worker_data": dirs["worker_data"][0],
            "logs": dirs["logs"],
        }
        return {
            "ok": True,
            "server_time": time.time(),
            "server_time_iso": now_iso(),
            "hostname": socket.gethostname(),
            "boot_id": _boot_id(),
            "uptime_seconds": _read_uptime(),
            "loadavg": _read_loadavg(),
            "meminfo_kb": _read_meminfo(),
            "cpu_count": os.cpu_count(),
            "disk": {name: _disk(path) for name, path in disk_paths.items()},
            "cluster_state": cluster.get("state") if cluster else None,
            "processes": processes,
            "endpoints": endpoints,
            "fill": self.fill_files(),
            "crash_markers": self.crash_markers(),
        }

    # -- target actions -------------------------------------------------

    def target_process(self, target):
        if target not in ("master", "worker"):
            raise ActionError(400, "target must be master or worker")
        cluster = self.cluster()
        for proc in cluster.get("processes", []):
            if proc.get("name") == target:
                pid = proc.get("pid")
                pgid = proc.get("pgid") or pid
                if not isinstance(pid, int) or not isinstance(pgid, int):
                    raise ActionError(409, "target %s has no recorded pid" % target)
                if pid <= 1 or pgid <= 1:
                    raise ActionError(409, "refusing to signal pid %s" % pid)
                normalized = dict(proc)
                normalized["pid"] = pid
                normalized["pgid"] = pgid
                return normalized
        raise ActionError(409, "target %s is not recorded" % target)

    def signal_target(self, target, signal_name):
        proc = self.target_process(target)
        if signal_name not in SIGNALS:
            raise ActionError(400, "unsupported signal %r" % signal_name)
        sig = SIGNALS[signal_name]
        try:
            os.killpg(proc["pgid"], sig)
        except ProcessLookupError:
            raise ActionError(409, "%s process group is already gone" % target)
        except PermissionError as exc:
            raise ActionError(409, "cannot signal %s: %s" % (target, exc))
        time.sleep(0.2)
        pid = proc["pid"]
        state = _proc_state(pid)
        return {
            "ok": True,
            "target": target,
            "pid": pid,
            "pgid": proc["pgid"],
            "signal": signal.Signals(sig).name,
            "state": state,
            "alive": bool(state) and state != "Z",
        }

    def restart(self, target, extra_env):
        if target not in ("master", "worker"):
            raise ActionError(400, "target must be master or worker")
        if extra_env is None:
            extra_env = {}
        if not isinstance(extra_env, dict):
            raise ActionError(400, "env must be an object")
        if len(extra_env) > 8:
            raise ActionError(400, "env has too many keys")
        for key, value in extra_env.items():
            if key not in lifecycle.RESTART_ENV_KEYS:
                raise ActionError(400, "unsupported env key %s" % key)
            if not isinstance(value, (str, int)) or isinstance(value, bool):
                raise ActionError(400, "env value for %s must be a string or integer" % key)
        try:
            result = lifecycle.restart_service(
                self.manifest, self.ports, target,
                topology=self.topology, extra_env=extra_env,
                log=lifecycle._Log(self.log_path),
            )
        except lifecycle.DeployFailure as exc:
            raise ActionError(409, "%s/%s: %s" % (exc.phase, exc.reason, exc.message))
        return {
            "ok": True,
            "target": target,
            "old_pid": result["old_pid"],
            "process": result["process"],
            "env_keys": sorted(extra_env),
        }

    # -- bounded disk fill ----------------------------------------------

    def _dataset_dir(self, target):
        if target not in ("meta", "journal", "worker_data"):
            raise ActionError(400, "fill target must be meta, journal or worker_data")
        path = self.manifest["dirs"].get(target)
        if isinstance(path, list):
            path = path[0]
        if not isinstance(path, str):
            raise ActionError(409, "fill target %s has no directory" % target)
        real = os.path.realpath(path)
        if real == self.work_dir or not real.startswith(self.work_dir + os.sep):
            raise ActionError(409, "fill target %s is outside the instance work_dir" % target)
        if not os.path.isdir(real):
            raise ActionError(409, "fill target directory is missing")
        return real

    def _fill_path(self, target):
        return os.path.join(self._dataset_dir(target), "chaos-fill-%s.bin" % target)

    def fill_files(self):
        found = []
        for target in ("meta", "journal", "worker_data"):
            try:
                path = self._fill_path(target)
            except ActionError:
                continue
            if os.path.isfile(path) and not os.path.islink(path):
                try:
                    found.append({"target": target, "path": path, "size": os.path.getsize(path)})
                except OSError:
                    pass
        return found

    def fill(self, target, size_mb):
        if not isinstance(size_mb, int) or isinstance(size_mb, bool):
            raise ActionError(400, "size_mb must be an integer")
        if size_mb < 1 or size_mb > MAX_FILL_MB:
            raise ActionError(400, "size_mb must be in 1..%d" % MAX_FILL_MB)
        directory = self._dataset_dir(target)
        path = os.path.join(directory, "chaos-fill-%s.bin" % target)
        if os.path.islink(path):
            raise ActionError(409, "fill target is a symlink")
        size = size_mb * 1024 * 1024
        usage = shutil.disk_usage(directory)
        if usage.free < size + RESERVED_FREE_BYTES:
            raise ActionError(
                409,
                "insufficient free space on %s: need %d bytes, free %d"
                % (target, size + RESERVED_FREE_BYTES, usage.free),
            )
        chunk = b"\0" * (1024 * 1024)
        written = 0
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(path, flags, 0o600)
            try:
                for _ in range(size_mb):
                    offset = 0
                    while offset < len(chunk):
                        offset += os.write(fd, chunk[offset:])
                    written += len(chunk)
                os.fsync(fd)
            finally:
                os.close(fd)
        except OSError as exc:
            raise ActionError(409, "cannot fill %s: %s" % (target, exc))
        return {"ok": True, "target": target, "path": path, "bytes": written}

    def clean_fill(self, target):
        targets = ("meta", "journal", "worker_data") if target is None else (target,)
        if target is not None and target not in ("meta", "journal", "worker_data"):
            raise ActionError(400, "fill target must be meta, journal or worker_data")
        removed = []
        for item in targets:
            path = self._fill_path(item)
            try:
                if os.path.islink(path):
                    raise ActionError(409, "fill path is a symlink")
                os.unlink(path)
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise ActionError(409, "cannot remove fill file: %s" % exc)
            removed.append({"target": item, "path": path})
        return {"ok": True, "removed": removed}

    # -- dispatch -------------------------------------------------------

    def handle_action(self, body):
        if not isinstance(body, dict):
            raise ActionError(400, "request body must be an object")
        action = body.get("action")
        if action == "status" or action == "audit":
            result = self.audit()
        elif action in ("kill", "signal"):
            signal_name = body.get("signal") or ("SIGKILL" if action == "kill" else "SIGTERM")
            if not isinstance(signal_name, str):
                raise ActionError(400, "signal must be a string")
            result = self.signal_target(body.get("target"), signal_name)
        elif action == "pause":
            result = self.signal_target(body.get("target"), "SIGSTOP")
        elif action == "resume":
            result = self.signal_target(body.get("target"), "SIGCONT")
        elif action == "restart":
            result = self.restart(body.get("target"), body.get("env"))
        elif action == "fill":
            result = self.fill(body.get("target"), body.get("size_mb"))
        elif action == "clean_fill":
            result = self.clean_fill(body.get("target"))
        else:
            raise ActionError(400, "unsupported action %r" % (action,))
        self.event({"action": action, "ok": True, "result": result})
        return result


def make_handler(controller):
    class Handler(BaseHTTPRequestHandler):
        server_version = "cvtest-chaos"
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            controller.log("http %s %s" % (self.command, self.path.split("?", 1)[0]))

        def _send(self, status, payload):
            data = json.dumps(payload, sort_keys=True).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _authorized(self):
            header = self.headers.get("Authorization") or ""
            if not header.startswith("Bearer "):
                return False
            supplied = header[len("Bearer "):].strip()
            return hmac.compare_digest(supplied, controller.token)

        def _require_auth(self):
            if self._authorized():
                return True
            self._send(401, {"ok": False, "error": "unauthorized"})
            return False

        def do_GET(self):
            if not self._require_auth():
                return
            route = self.path.split("?", 1)[0]
            if route == "/health":
                self._send(200, {"ok": True, "service": "chaos-control", "server_time": time.time()})
                return
            if route in ("/status", "/audit"):
                try:
                    payload = controller.audit()
                    payload["service"] = "chaos-control"
                    self._send(200, payload)
                except ActionError as exc:
                    controller.event({"action": "audit", "ok": False, "error": exc.message})
                    self._send(exc.status, {"ok": False, "error": exc.message})
                except Exception:
                    controller.event({"action": "audit", "ok": False,
                                      "error": "internal error"})
                    self._send(500, {"ok": False, "error": "internal error"})
                return
            self._send(404, {"ok": False, "error": "not found"})

        def do_POST(self):
            if not self._require_auth():
                return
            if self.path.split("?", 1)[0] != "/action":
                self._send(404, {"ok": False, "error": "not found"})
                return
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                length = -1
            if length <= 0 or length > MAX_BODY:
                self._send(400, {"ok": False, "error": "invalid request size"})
                return
            raw = self.rfile.read(length)
            try:
                body = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                self._send(400, {"ok": False, "error": "invalid JSON"})
                return
            try:
                result = controller.handle_action(body)
                self._send(200, result)
            except ActionError as exc:
                controller.event({
                    "action": body.get("action") if isinstance(body, dict) else None,
                    "ok": False,
                    "error": exc.message,
                })
                self._send(exc.status, {"ok": False, "error": exc.message})
            except Exception:
                controller.event({
                    "action": body.get("action") if isinstance(body, dict) else None,
                    "ok": False,
                    "error": "internal error",
                })
                self._send(500, {"ok": False, "error": "internal error"})

    return Handler


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", required=True)
    parser.add_argument("--port", required=True, type=int)
    parser.add_argument("--log", required=True)
    parser.add_argument("--bind", default="0.0.0.0")
    parser.add_argument("--role", required=True, choices=("server", "client"))
    parser.add_argument("--server-host")
    parser.add_argument("--master-host")
    parser.add_argument("--worker-host")
    parser.add_argument("--client-host")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    if not 1024 <= args.port <= 65535:
        print("chaos-control: --port must be in 1024..65535", file=sys.stderr)
        return 2
    topology = {
        "role": args.role,
        "master_host": args.master_host or args.server_host,
        "worker_host": args.worker_host or args.server_host,
        "client_host": args.client_host,
    }
    try:
        controller = Controller(args.manifest, args.port, args.log, topology)
    except (ActionError, ValueError) as exc:
        print("chaos-control: %s" % exc, file=sys.stderr)
        return 2
    server = ThreadingHTTPServer((args.bind, args.port), make_handler(controller))
    server.daemon_threads = True
    controller.log("started port=%d bind=%s" % (args.port, args.bind))
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
