#!/usr/bin/env python3
"""Run curvine-fuse real-mount handoff assertions through `cvtest run`.

The heavy lifting lives in the curvine checkout's
build/tests/scripts/fuse_reload_handoff_test.py. This module resolves the
deployed binary and client config (patched by cvdeploy), invokes the script
with an explicit JSON output path, and normalizes its payload into the cvtest
suite schema:

    {
      "tool": "fuse", "suite": "fuse:reload",
      "status": "completed|completed_with_failures|timed_out|error",
      "return_code": n, "log_file": "...", "duration_ms": n,
      "passed_count": n, "failed_count": n, "skipped_count": n,
      "total_count": n, "success_rate": f,
      "counts": {"total": n, "passed": n, "failed": n, "skipped": n},
      "test_cases": [{"name": "T-HR-01-09", "status": "PASSED|FAILED"}]
    }

`success_rate` is a percentage (0..100), matching LTP and xfstests.
Precondition failures (missing script/binary/config, unsupported suite) exit
2 with an error payload, mirroring the xfstests runner's usage/env contract.
"""

import argparse
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

TOOL = "fuse"
DEFAULT_SUITE = "fuse:reload"
SUITE_SCRIPTS = {"fuse:reload": "fuse_reload_handoff_test.py"}
SCRIPT_REL = Path("tests") / "scripts"
DEFAULT_DIST = Path("/workspace/build/dist")


class FuseError(Exception):
    pass


def _duration_ms(started):
    return int((time.monotonic() - started) * 1000)


def _script_candidates(name):
    return [
        DEFAULT_DIST / SCRIPT_REL / name,
        Path("/workspace") / "build" / SCRIPT_REL / name,
        Path.cwd() / "build" / "dist" / SCRIPT_REL / name,
        Path.cwd() / "build" / SCRIPT_REL / name,
    ]


def _resolve_script(suite, explicit=None):
    name = SUITE_SCRIPTS.get(suite)
    if not name:
        raise FuseError(
            "unsupported fuse suite %r (supported: %s)"
            % (suite, ", ".join(sorted(SUITE_SCRIPTS)))
        )
    override = explicit or os.environ.get("CURVINE_FUSE_HANDOFF_SCRIPT")
    if override:
        path = Path(override).expanduser()
        if path.is_file():
            return path.resolve()
        raise FuseError("handoff script not found: %s" % override)
    for candidate in _script_candidates(name):
        if candidate.is_file():
            return candidate.resolve()
    raise FuseError(
        "handoff script %s not found; pass --script or deploy "
        "build/tests/scripts via build/dist" % name
    )


def _resolve_binary(explicit=None):
    override = explicit or os.environ.get("CURVINE_FUSE_BIN")
    if override:
        path = Path(override).expanduser()
        if path.is_file() and os.access(str(path), os.X_OK):
            return path.resolve()
        raise FuseError("curvine-fuse binary is not executable: %s" % override)
    candidates = [
        DEFAULT_DIST / "lib" / "curvine-fuse",
        Path.cwd() / "build" / "dist" / "lib" / "curvine-fuse",
    ]
    for candidate in candidates:
        if candidate.is_file() and os.access(str(candidate), os.X_OK):
            return candidate.resolve()
    raise FuseError(
        "curvine-fuse binary not found; pass --binary, set CURVINE_FUSE_BIN, "
        "or provide /workspace/build/dist/lib/curvine-fuse"
    )


def _resolve_master(args):
    if args.master_addrs:
        value = args.master_addrs.strip()
        if not value:
            raise FuseError("--master-addrs must not be empty")
        return "--master-addrs", value
    env_master = os.environ.get("CURVINE_FUSE_TEST_MASTER")
    if env_master and env_master.strip():
        return "--master-addrs", env_master.strip()
    conf = args.conf or os.environ.get("CURVINE_FUSE_TEST_CONF")
    if conf:
        path = Path(conf).expanduser()
        if not path.is_file():
            raise FuseError("master config not found: %s" % conf)
        return "--master-conf", str(path.resolve())
    candidates = [
        DEFAULT_DIST / "conf" / "curvine-cluster.toml",
        Path.cwd() / "build" / "dist" / "conf" / "curvine-cluster.toml",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return "--master-conf", str(candidate.resolve())
    raise FuseError(
        "no master source: pass --master-addrs/--conf, set "
        "CURVINE_FUSE_TEST_MASTER, or provide the deployed client config"
    )


def _normalize_cases(raw):
    cases = []
    if not isinstance(raw, list):
        return cases
    for item in raw:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        if not isinstance(name, str) or not name:
            continue
        status = str(item.get("status", "FAILED")).upper()
        if status not in ("PASSED", "FAILED", "SKIPPED"):
            status = "FAILED"
        cases.append({"name": name, "status": status})
    return cases


def _read_json(path):
    try:
        with open(str(path), "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def build_payload(suite, cases, return_code, log_path=None, duration_ms=0,
                  timed_out=False, error=None, extra=None):
    """Shape normalized cases into the cvtest per-suite JSON payload."""
    ordered = list(cases)
    passed = sum(1 for item in ordered if item["status"] == "PASSED")
    failed = sum(1 for item in ordered if item["status"] == "FAILED")
    skipped = sum(1 for item in ordered if item["status"] == "SKIPPED")
    total = passed + failed + skipped
    if error:
        status = "error"
    elif timed_out:
        status = "timed_out"
    elif failed:
        status = "completed_with_failures"
    else:
        status = "completed"
    payload = {
        "tool": TOOL,
        "suite": suite,
        "status": status,
        "return_code": return_code,
        "log_file": str(log_path) if log_path else None,
        "duration_ms": duration_ms,
        "passed_count": passed,
        "failed_count": failed,
        "skipped_count": skipped,
        "total_count": total,
        "success_rate": round(passed / total * 100.0, 2) if total else 0.0,
        "counts": {
            "total": total,
            "passed": passed,
            "failed": failed,
            "skipped": skipped,
        },
        "test_cases": ordered,
    }
    if timed_out:
        payload["timed_out"] = True
    if error:
        payload["error"] = error
    if extra:
        for key, value in extra.items():
            if value:
                payload[key] = value
    return payload


def _stop_group(proc, grace=15):
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        proc.wait(timeout=grace)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    proc.wait()


def run_handoff(cmd, timeout=0):
    proc = subprocess.Popen(cmd, start_new_session=True)
    if not timeout:
        return proc.wait(), False
    try:
        return proc.wait(timeout=timeout), False
    except subprocess.TimeoutExpired:
        _stop_group(proc)
        return 124, True


def _write_json(path, payload):
    if not path:
        return
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(".%s.tmp.%d" % (target.name, os.getpid()))
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, target)


def run_suite(args):
    """Run one fuse suite; return (payload, exit_code)."""
    suite = args.suite or DEFAULT_SUITE
    started = time.monotonic()
    log_path = args.log or None

    def failed(message, return_code=2):
        payload = build_payload(
            suite, [], return_code, log_path, _duration_ms(started),
            error=message)
        _write_json(args.json, payload)
        print("[cvtest] fuse: %s" % message, file=sys.stderr, flush=True)
        return payload, 2

    if args.timeout < 0:
        return failed("--timeout must be >= 0 (0 disables the deadline)")
    try:
        script = _resolve_script(suite, getattr(args, "script", None))
        binary = _resolve_binary(getattr(args, "binary", None))
        master_flag, master_value = _resolve_master(args)
    except FuseError as exc:
        return failed(str(exc))

    if args.json:
        json_path = Path(args.json)
    else:
        json_path = Path(tempfile.mkdtemp(prefix="cvtest-fuse-")) / "result.json"
    cmd = [
        sys.executable, str(script),
        "--suite", suite,
        "--binary", str(binary),
        master_flag, master_value,
        "--json", str(json_path),
    ]
    if args.log:
        cmd += ["--log", str(args.log)]
    print("[cvtest] %s" % " ".join(cmd), flush=True)

    rc, timed_out = run_handoff(cmd, args.timeout)
    duration = _duration_ms(started)
    raw = _read_json(json_path)
    raw_cases = _normalize_cases(raw.get("test_cases")) if raw else []
    extra = {}
    if raw:
        for key in ("binary", "master_addrs"):
            if raw.get(key):
                extra[key] = raw[key]

    if timed_out:
        payload = build_payload(
            suite, raw_cases, 124, log_path, duration,
            timed_out=True, extra=extra)
        exit_code = 1
    elif rc == 0:
        if raw is None:
            payload = build_payload(
                suite, [], rc, log_path, duration,
                error="handoff script produced no result JSON", extra=extra)
            exit_code = 1
        elif raw.get("status") == "error":
            payload = build_payload(
                suite, raw_cases, rc, log_path, duration,
                error=raw.get("error") or "handoff script reported an error",
                extra=extra)
            exit_code = 1
        elif not raw_cases:
            payload = build_payload(
                suite, [], rc, log_path, duration,
                error="handoff script reported no test cases", extra=extra)
            exit_code = 1
        else:
            payload = build_payload(
                suite, raw_cases, rc, log_path, duration, extra=extra)
            exit_code = 1 if payload["status"] != "completed" else 0
    else:
        raw_error = raw.get("error") if raw else None
        raw_status = raw.get("status") if raw else None
        has_failed = any(item["status"] == "FAILED" for item in raw_cases)
        if raw_status == "error" or not has_failed:
            payload = build_payload(
                suite, raw_cases, rc, log_path, duration,
                error=raw_error or (
                    "fuse handoff suite exited %d without failed cases" % rc),
                extra=extra)
        else:
            payload = build_payload(
                suite, raw_cases, rc, log_path, duration, extra=extra)
        exit_code = 1

    _write_json(args.json, payload)
    counts = payload["counts"]
    print("[cvtest] %s: %d passed, %d failed, %d skipped (rc=%d)"
          % (suite, counts["passed"], counts["failed"], counts["skipped"], rc),
          flush=True)
    if args.json:
        print("[cvtest] JSON written to %s" % args.json, flush=True)
    return payload, exit_code


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Run curvine-fuse hot-reload handoff assertions.")
    parser.add_argument("--suite", default=DEFAULT_SUITE,
                        help="cvtest suite id (default %s)" % DEFAULT_SUITE)
    parser.add_argument("--binary", "--fuse-binary", dest="binary",
                        default=None,
                        help="curvine-fuse binary (default CURVINE_FUSE_BIN "
                             "or /workspace/build/dist/lib/curvine-fuse)")
    parser.add_argument("--script", default=None,
                        help="handoff test script override "
                             "(default CURVINE_FUSE_HANDOFF_SCRIPT)")
    parser.add_argument("--master-addrs", default=None,
                        help="comma-separated master endpoints, e.g. 127.0.0.1:8995")
    parser.add_argument("--conf", "--master-conf", dest="conf", default=None,
                        help="curvine-cluster.toml to read [client] master_addrs from")
    parser.add_argument("--json", help="write the payload to this path")
    parser.add_argument("--log", help="suite log path (recorded in the payload)")
    parser.add_argument("--timeout", type=int, default=0,
                        help="kill the handoff script after N seconds "
                             "(0 disables)")
    args = parser.parse_args(argv)
    _, exit_code = run_suite(args)
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
