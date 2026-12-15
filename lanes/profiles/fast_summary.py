#!/usr/bin/env python3
"""Convert the main-lane run.json into the fast profile fragment."""

import argparse
import datetime
import json
import os
import sys
from pathlib import Path


def _write(path, data):
    tmp = str(path) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2)
        handle.write("\n")
    os.replace(tmp, path)


def _read(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _duration_ms(started, finished):
    try:
        start = datetime.datetime.strptime(started, "%Y-%m-%dT%H:%M:%SZ")
        end = datetime.datetime.strptime(finished, "%Y-%m-%dT%H:%M:%SZ")
        return max(0, int((end - start).total_seconds() * 1000))
    except (TypeError, ValueError):
        return 0


def _deploy_status(run, name):
    for stage in run.get("deploy") or []:
        if isinstance(stage, dict) and stage.get("name") == name:
            return str(stage.get("status") or "not_recorded")
    return "not_recorded"


def _cases(run, run_dir, include_failures):
    cases = []
    for suite in run.get("suites") or []:
        if not isinstance(suite, dict) or not include_failures:
            continue
        result_path = suite.get("json_path")
        if not result_path:
            continue
        payload = _read(Path(run_dir) / result_path)
        for case in payload.get("test_cases") or []:
            if not isinstance(case, dict):
                continue
            if str(case.get("status") or "").upper() not in ("FAIL", "FAILED"):
                continue
            cases.append({
                "case": str(case.get("name") or "unnamed"),
                "suite": str(suite.get("suite") or ""),
                "status": "FAIL",
                "error": "",
                "group": "",
            })
    return cases


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-json", required=True)
    parser.add_argument("--out", required=True)
    args = parser.parse_args(argv)

    run = _read(args.run_json)
    run_dir = os.path.dirname(os.path.abspath(args.run_json))
    raw_status = str(run.get("status") or "failed")
    passed = raw_status in ("passed", "known_failures")
    status = "passed" if passed else "failed"

    suites = []
    for suite in run.get("suites") or []:
        if not isinstance(suite, dict):
            continue
        suites.append({
            "tool": str(suite.get("tool") or "unknown"),
            "suite": str(suite.get("suite") or "unknown:unknown"),
            "status": str(suite.get("status") or "failed"),
            "counts": suite.get("counts") if isinstance(suite.get("counts"), dict) else {},
            "duration_ms": suite.get("duration_ms") or 0,
            "json_path": suite.get("json_path"),
            "log_path": suite.get("log_path"),
        })

    cleanup = run.get("cleanup") if isinstance(run.get("cleanup"), dict) else {}
    cleanup_ok = (
        cleanup.get("processes_left") == 0
        and cleanup.get("mounts_left") == 0
        and cleanup.get("state_removed") is True
    )
    fragment = {
        "profile": "fast",
        "status": status,
        "class": "passed" if passed else "unknown_failure",
        "preflight": _deploy_status(run, "preflight"),
        "cleanup": "passed" if cleanup_ok else "failed",
        "duration_ms": _duration_ms(run.get("started_at"), run.get("finished_at")),
        "started_at": run.get("started_at"),
        "finished_at": run.get("finished_at"),
        "suites": suites,
        "cases": _cases(run, run_dir, raw_status == "failed"),
        "groups": [],
        "attribution": run.get("failure_attribution"),
    }
    _write(args.out, fragment)
    print("[fast] run status=%s -> profile %s" % (raw_status, status))
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
