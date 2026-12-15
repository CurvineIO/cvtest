#!/usr/bin/env python3
"""Convert a fuse-test.sh JSON result into the fuse profile fragment."""

import argparse
import json
import os
import sys

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from cvdeploy.evidence import key_error, safe_text  # noqa: E402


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


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--exit-code", type=int, default=0)
    parser.add_argument("--concurrent-rc", type=int, default=None)
    parser.add_argument("--concurrent-log", default=None)
    args = parser.parse_args(argv)

    data = _read(args.json)
    summary = data.get("summary") or {}
    tests = data.get("tests") or []
    passed = int(summary.get("passed") or 0)
    failed = int(summary.get("failed") or 0)
    skipped = sum(1 for test in tests if str(test.get("status")) == "SKIP")
    total = int(summary.get("total_tests") or (passed + failed + skipped))

    fragment = {
        "profile": "fuse",
        "suites": [{
            "tool": "fuse",
            "suite": "fuse",
            "status": "failed" if failed or args.exit_code else "passed",
            "counts": {
                "total": total,
                "passed": passed,
                "failed": failed,
                "skipped": skipped,
            },
            "json_path": args.json,
            "log_path": None,
        }],
        "cases": [],
        "groups": [],
        "cleanup": "not_recorded",
    }
    for test in tests:
        if str(test.get("status")) != "FAIL":
            continue
        fragment["cases"].append({
            "case": str(test.get("name") or "fuse test"),
            "suite": "fuse",
            "status": "FAIL",
            "error": key_error(test.get("error") or ""),
            "group": "",
        })

    if args.concurrent_rc is not None:
        failed_concurrent = args.concurrent_rc != 0
        fragment["suites"].append({
            "tool": "concurrent-io",
            "suite": "concurrent-io",
            "status": "failed" if failed_concurrent else "passed",
            "counts": {
                "total": 1,
                "passed": 0 if failed_concurrent else 1,
                "failed": 1 if failed_concurrent else 0,
                "skipped": 0,
            },
            "json_path": None,
            "log_path": args.concurrent_log,
        })
        if failed_concurrent:
            fragment["cases"].append({
                "case": "concurrent-io",
                "suite": "concurrent-io",
                "status": "FAIL",
                "error": safe_text("concurrent I/O regression exited %d" % args.concurrent_rc),
                "group": "",
            })
    _write(args.out, fragment)
    print("[fuse] %d passed, %d failed, %d skipped" % (passed, failed, skipped))
    return 1 if (failed or args.exit_code or (args.concurrent_rc or 0)) else 0


if __name__ == "__main__":
    sys.exit(main())
