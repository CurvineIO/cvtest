#!/usr/bin/env python3
"""Run one full-chain profile and write a normalized profile.json fragment.

The profile script owns the test command. This wrapper owns the failure
semantics: a non-zero exit always fails the profile, while a profile script may
add suites, cases, performance data and root-cause groups on success.
"""

import argparse
import datetime
import json
import os
import subprocess
import sys
import time
from pathlib import Path

PROFILE_STATUSES = {"passed", "failed", "skipped", "not_run"}


def _now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _read(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write(path, data):
    tmp = str(path) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2)
        handle.write("\n")
    os.replace(tmp, path)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", required=True)
    parser.add_argument("--script", default=None)
    parser.add_argument("--repo", default=os.environ.get("REPO_ROOT", "/workspace"))
    parser.add_argument("--cvtest", default=os.environ.get("CVTEST_ROOT", "/cvtest"))
    parser.add_argument("--out-dir", default=None)
    parser.add_argument("--report-only", action="store_true")
    args = parser.parse_args(argv)

    repo = Path(args.repo)
    out_dir = Path(args.out_dir or (repo / "full-chain" / args.profile))
    out_dir.mkdir(parents=True, exist_ok=True)
    script = Path(args.script or (Path(args.cvtest) / "lanes" / "profiles" / ("%s.sh" % args.profile)))
    if not script.is_file():
        print("profile runner: missing script %s" % script, file=sys.stderr)
        return 2

    # The container runs as root over a checkout owned by the host user; git
    # 2.35+ rejects that as dubious ownership before the manifest can read HEAD.
    subprocess.run(
        ["git", "config", "--global", "--add", "safe.directory", str(repo)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
    )

    env = dict(os.environ)
    env.update({
        "PROFILE": args.profile,
        "PROFILE_DIR": str(out_dir),
        "PROFILE_REPORT_ONLY": "1" if args.report_only else "0",
        "REPO_ROOT": str(repo),
        "CVTEST_ROOT": str(args.cvtest),
    })
    if args.report_only:
        env.setdefault("REPORT_ONLY", "1")

    started = _now()
    started_monotonic = time.monotonic()
    log_path = out_dir / "run.log"
    with open(log_path, "w", encoding="utf-8") as log:
        proc = subprocess.run(
            ["bash", str(script)],
            cwd=str(repo), env=env, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True,
        )
        log.write(proc.stdout or "")
        if proc.stdout:
            sys.stdout.write(proc.stdout)
    finished = _now()
    duration_ms = int((time.monotonic() - started_monotonic) * 1000)

    fragment_path = out_dir / "profile.json"
    fragment = _read(fragment_path)
    fragment.setdefault("profile", args.profile)
    fragment.setdefault("started_at", started)
    fragment.setdefault("finished_at", finished)
    fragment.setdefault("suites", [])
    fragment.setdefault("cases", [])
    fragment.setdefault("groups", [])
    fragment.setdefault("preflight", "passed")
    fragment.setdefault("cleanup", "not_recorded")
    fragment.setdefault("exit_code", proc.returncode)
    fragment.setdefault("duration_ms", duration_ms)

    if proc.returncode == 0:
        fragment.setdefault("status", "passed")
        fragment.setdefault("class", "passed")
        if fragment["status"] not in PROFILE_STATUSES:
            fragment["status"] = "failed"
    else:
        fragment["status"] = "failed"
        fragment["class"] = "harness_failure" if proc.returncode in (126, 127) else "unknown_failure"
        fragment["exit_code"] = proc.returncode
        fragment.setdefault("attribution", {
            "phase": "suite",
            "reason": "test_harness_failed" if proc.returncode in (126, 127) else "test_failures",
            "message": "profile script exited %d" % proc.returncode,
        })
    _write(fragment_path, fragment)
    print("profile %s: %s (%s)" % (args.profile, fragment["status"], fragment_path))
    return 0 if fragment["status"] in ("passed", "skipped") else 1


if __name__ == "__main__":
    sys.exit(main())
