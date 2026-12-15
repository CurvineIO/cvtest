#!/usr/bin/env python3
"""Fault-injection interface for an agent-driven chaos instance.

This tool does not define scenarios. It exposes the primitives an agent needs
to decide *when* and *what* to inject against a cluster that cvdeploy already
started, and records every injection as JSON so the timeline is auditable.

The instance is identified by cvdeploy's cluster.json; injection only touches
the processes recorded there (never pid 1) and files under an explicit path.

Usage (inside the chaos container, or wherever the cluster runs):
    python3 tools/chaos/inject.py --state /runs/<id>/cluster.json list-kinds
    python3 tools/chaos/inject.py --state cluster.json --json kill --target master
    python3 tools/chaos/inject.py --state cluster.json --json pause --target worker
    python3 tools/chaos/inject.py --state cluster.json --json resume --target worker
    python3 tools/chaos/inject.py --state cluster.json --json fill --path /data --size-mb 512
    python3 tools/chaos/inject.py --state cluster.json --json clean-fill --path /data
    python3 tools/chaos/inject.py --state cluster.json --json drop --ports 8995,8996
    python3 tools/chaos/inject.py --state cluster.json --json restore --ports 8995,8996
    python3 tools/chaos/inject.py --state cluster.json --json skew --offset-seconds 60
    python3 tools/chaos/inject.py --state cluster.json --json unskew --offset-seconds 60
    python3 tools/chaos/inject.py --state cluster.json --json status --mount /mnt/curvine-main

Every command prints one JSON object (with --json, the only stable contract)
and appends to chaos-events.jsonl next to cluster.json.
"""

import argparse
import json
import os
import signal
import subprocess
import sys
import time

FILL_NAME = ".chaos-fill"
KINDS = [
    {"kind": "kill", "params": ["target", "signal?"],
     "description": "send SIGTERM (default) or SIGKILL to a service process group"},
    {"kind": "pause", "params": ["target"],
     "description": "SIGSTOP a service process group (keep the pid, freeze it)"},
    {"kind": "resume", "params": ["target"],
     "description": "SIGCONT a paused service process group"},
    {"kind": "fill", "params": ["path", "size-mb"],
     "description": "write a bounded fill file under an existing directory"},
    {"kind": "clean-fill", "params": ["path"],
     "description": "remove the fill file a previous injection created"},
    {"kind": "drop", "params": ["ports"],
     "description": "drop outbound TCP to the given ports with iptables"},
    {"kind": "restore", "params": ["ports"],
     "description": "remove the drop rules for the given ports"},
    {"kind": "skew", "params": ["offset-seconds"],
     "description": "shift the instance clock; needs CAP_SYS_TIME"},
    {"kind": "unskew", "params": ["offset-seconds"],
     "description": "shift the clock back by the same offset"},
    {"kind": "status", "params": ["mount?"],
     "description": "report recorded processes, liveness and mount reachability"},
]


class InjectionError(Exception):
    pass


def now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def load_state(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            state = json.load(handle)
    except (OSError, ValueError) as exc:
        raise InjectionError("cannot read %s: %s" % (path, exc))
    if not isinstance(state.get("processes"), list):
        raise InjectionError("%s has no processes list" % path)
    return state


def event_log(state_path):
    return os.path.join(os.path.dirname(os.path.abspath(state_path)),
                        "chaos-events.jsonl")


def record(state_path, kind, target, params, ok, detail):
    entry = {"at": now_iso(), "kind": kind, "target": target,
             "params": params, "ok": ok, "detail": detail}
    try:
        with open(event_log(state_path), "a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, sort_keys=True) + "\n")
    except OSError as exc:
        detail["event_error"] = str(exc)
    return entry


def service(state, name):
    for proc in state["processes"]:
        if proc.get("name") == name:
            pid = proc.get("pid")
            pgid = proc.get("pgid") or pid
            if not isinstance(pid, int):
                raise InjectionError("service %s has no pid" % name)
            return proc
    known = ", ".join(sorted(p.get("name", "?") for p in state["processes"]))
    raise InjectionError("unknown service %r (known: %s)" % (name, known))


def _signal(proc, sig):
    pid = proc["pid"]
    pgid = proc.get("pgid") or pid
    if pid <= 1 or pgid <= 1:
        raise InjectionError("refusing to signal pid %s" % pid)
    try:
        os.killpg(pgid, sig)
    except ProcessLookupError:
        raise InjectionError("process %s (pid %s) is already gone"
                             % (proc.get("name"), pid))
    except PermissionError as exc:
        raise InjectionError("cannot signal pid %s: %s" % (pid, exc))
    return {"pid": pid, "pgid": pgid, "signal": signal.Signals(sig).name}


def fill(path, size_mb):
    root = os.path.abspath(path)
    if root == "/":
        raise InjectionError("refusing to fill /")
    if not os.path.isdir(root):
        raise InjectionError("%s is not an existing directory" % root)
    if size_mb <= 0 or size_mb > 65536:
        raise InjectionError("--size-mb must be in 1..65536")
    target = os.path.join(root, FILL_NAME)
    chunk = b"\0" * (1024 * 1024)
    written = 0
    try:
        with open(target, "wb") as handle:
            for _ in range(size_mb):
                handle.write(chunk)
                written += len(chunk)
            handle.flush()
            os.fsync(handle.fileno())
    except OSError as exc:
        raise InjectionError("cannot fill %s: %s" % (target, exc))
    return {"file": target, "bytes": written}


def clean_fill(path):
    target = os.path.join(os.path.abspath(path), FILL_NAME)
    try:
        os.unlink(target)
    except FileNotFoundError:
        return {"file": target, "removed": False}
    except OSError as exc:
        raise InjectionError("cannot remove %s: %s" % (target, exc))
    return {"file": target, "removed": True}


def ports(value):
    try:
        result = [int(part) for part in value.split(",") if part.strip()]
    except ValueError:
        raise InjectionError("--ports must be comma-separated integers")
    if not result or any(port <= 0 or port > 65535 for port in result):
        raise InjectionError("--ports must be in 1..65535")
    return result


def _iptables(port, delete):
    return ["iptables", "-%s" % ("D" if delete else "I"), "OUTPUT",
            "-p", "tcp", "--dport", str(port), "-j", "DROP"]


def apply_ports(values, delete):
    """Insert or delete one OUTPUT DROP rule per port; returns the argv used."""
    applied = []
    for port in values:
        cmd = _iptables(port, delete)
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True)
        except OSError as exc:
            raise InjectionError("iptables unavailable: %s" % exc)
        if proc.returncode != 0:
            raise InjectionError("iptables failed for port %d: %s"
                                 % (port, (proc.stderr or proc.stdout).strip()))
        applied.append(cmd)
    return applied


def skew(offset_seconds):
    if offset_seconds == 0 or abs(offset_seconds) > 86400:
        raise InjectionError("--offset-seconds must be non-zero and <= 86400")
    target = time.time() + offset_seconds
    try:
        proc = subprocess.run(["date", "-s", "@%d" % int(target)],
                              capture_output=True, text=True)
    except OSError as exc:
        raise InjectionError("cannot run date: %s" % exc)
    if proc.returncode != 0:
        raise InjectionError("clock change failed (needs CAP_SYS_TIME): %s"
                             % (proc.stderr or proc.stdout).strip())
    return {"offset_seconds": offset_seconds}


def mount_type(path):
    """Read the mount type from mountinfo; never touches the filesystem.

    os.stat() would block forever if the FUSE daemon is paused or wedged,
    which is exactly when the agent needs a status answer.
    """
    try:
        proc = subprocess.run(["findmnt", "-rn", "-M", path, "-o", "FSTYPE"],
                              capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise InjectionError("cannot inspect mount %s: %s" % (path, exc))
    fstype = proc.stdout.strip()
    if proc.returncode != 0 or not fstype:
        return None
    return fstype


def status(state, mount):
    result = []
    for proc in state["processes"]:
        pid = proc.get("pid")
        alive = False
        if isinstance(pid, int):
            try:
                os.kill(pid, 0)
                alive = True
            except (ProcessLookupError, PermissionError):
                alive = False
        result.append({"name": proc.get("name"), "pid": pid, "alive": alive})
    out = {"processes": result, "state": state.get("state")}
    if mount:
        fstype = mount_type(mount)
        out["mount_reachable"] = fstype is not None
        if fstype:
            out["mount_type"] = fstype
    return out


def emit(payload, code=0):
    sys.stdout.write(json.dumps(payload, sort_keys=True) + "\n")
    return code


def build_parser():
    parser = argparse.ArgumentParser(
        description="Agent-driven fault injection against a cvdeploy instance.")
    parser.add_argument("--state", help="cluster.json written by cvdeploy")
    parser.add_argument("--json", action="store_true",
                        help="accepted for compatibility; output is always JSON")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("list-kinds", help="print the injectable kinds as JSON")

    p = sub.add_parser("kill", help="signal a service process group")
    p.add_argument("--target", required=True)
    p.add_argument("--signal", default="TERM", choices=["TERM", "KILL"])

    p = sub.add_parser("pause", help="SIGSTOP a service process group")
    p.add_argument("--target", required=True)

    p = sub.add_parser("resume", help="SIGCONT a service process group")
    p.add_argument("--target", required=True)

    p = sub.add_parser("fill", help="write a bounded fill file")
    p.add_argument("--path", required=True)
    p.add_argument("--size-mb", type=int, required=True)

    p = sub.add_parser("clean-fill", help="remove a previous fill file")
    p.add_argument("--path", required=True)

    p = sub.add_parser("drop", help="drop outbound TCP to the given ports")
    p.add_argument("--ports", required=True)

    p = sub.add_parser("restore", help="remove the drop rules")
    p.add_argument("--ports", required=True)

    p = sub.add_parser("skew", help="shift the instance clock forward")
    p.add_argument("--offset-seconds", type=int, required=True)

    p = sub.add_parser("unskew", help="shift the clock back by the same offset")
    p.add_argument("--offset-seconds", type=int, required=True)

    p = sub.add_parser("status", help="report processes and mount state")
    p.add_argument("--mount", default=None)

    return parser


def run(args):
    if args.cmd == "list-kinds":
        return emit({"ok": True, "kinds": KINDS})
    if not args.state:
        raise InjectionError("--state is required for %s" % args.cmd)
    state = load_state(args.state)
    if args.cmd == "kill":
        proc = service(state, args.target)
        detail = _signal(proc, getattr(signal, "SIG" + args.signal))
        return emit(record(args.state, "kill", args.target,
                           {"signal": args.signal}, True, detail) | {"ok": True})
    if args.cmd == "pause":
        proc = service(state, args.target)
        detail = _signal(proc, signal.SIGSTOP)
        return emit(record(args.state, "pause", args.target, {}, True, detail)
                    | {"ok": True})
    if args.cmd == "resume":
        proc = service(state, args.target)
        detail = _signal(proc, signal.SIGCONT)
        return emit(record(args.state, "resume", args.target, {}, True, detail)
                    | {"ok": True})
    if args.cmd == "fill":
        detail = fill(args.path, args.size_mb)
        return emit(record(args.state, "fill", args.path,
                           {"size_mb": args.size_mb}, True, detail) | {"ok": True})
    if args.cmd == "clean-fill":
        detail = clean_fill(args.path)
        return emit(record(args.state, "clean-fill", args.path, {}, True, detail)
                    | {"ok": True})
    if args.cmd in ("drop", "restore"):
        values = ports(args.ports)
        applied = apply_ports(values, delete=args.cmd == "restore")
        return emit(record(args.state, args.cmd, args.ports,
                           {"ports": values}, True, {"rules": applied})
                    | {"ok": True})
    if args.cmd in ("skew", "unskew"):
        offset = args.offset_seconds if args.cmd == "skew" else -args.offset_seconds
        detail = skew(offset)
        return emit(record(args.state, args.cmd, "clock", {"offset_seconds": offset},
                           True, detail) | {"ok": True})
    if args.cmd == "status":
        return emit({"ok": True, **status(state, args.mount)})
    raise InjectionError("unknown command %s" % args.cmd)


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        return run(args)
    except InjectionError as exc:
        if args.state and os.path.exists(args.state):
            record(args.state, args.cmd, getattr(args, "target", None),
                   {}, False, {"error": str(exc)})
        print(json.dumps({"ok": False, "error": str(exc)}, sort_keys=True),
              file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
