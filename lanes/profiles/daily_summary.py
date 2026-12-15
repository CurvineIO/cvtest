#!/usr/bin/env python3
"""Convert the regression Portal test_summary.json into the daily fragment."""

import argparse
import json
import os
import sys
from pathlib import Path

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from cvdeploy.evidence import key_error  # noqa: E402


def _write(path, data):
    tmp = str(path) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2)
        handle.write("\n")
    os.replace(tmp, path)


def _latest_summary(results_dir):
    paths = sorted(Path(results_dir).glob("*/test_summary.json"), key=lambda p: p.stat().st_mtime)
    return paths[-1] if paths else None


def _status(value, default="failed"):
    text = str(value or "").lower()
    if text in ("completed", "passed", "pass", "success"):
        return "passed"
    if text in ("skipped", "not_run"):
        return "skipped"
    return default


def _summary_suites(summary):
    suites = []

    unit_status = summary.get("unittest_status")
    if unit_status:
        passed = int(summary.get("passed_tests") or 0)
        failed = int(summary.get("failed_tests") or 0)
        suites.append({
            "tool": "portal",
            "suite": "unittest",
            "status": _status(unit_status),
            "counts": {
                "total": int(summary.get("total_tests") or (passed + failed)),
                "passed": passed,
                "failed": failed,
                "skipped": 0,
            },
        })

    coverage_status = summary.get("coverage_status")
    if coverage_status:
        suites.append({
            "tool": "portal",
            "suite": "coverage",
            "status": _status(coverage_status),
            "counts": {"total": 1, "passed": 1 if _status(coverage_status) == "passed" else 0,
                       "failed": 0 if _status(coverage_status) == "passed" else 1, "skipped": 0},
        })

    for key, name in (("fio_test", "fio-test"), ("fuse_test", "fuse-test"), ("ltp_test", "ltp")):
        block = summary.get(key)
        if not isinstance(block, dict):
            continue
        counts = block.get("summary") if isinstance(block.get("summary"), dict) else {}
        passed = int(counts.get("passed") or 0)
        failed = int(counts.get("failed") or 0)
        suites.append({
            "tool": "portal",
            "suite": name,
            "status": _status(block.get("status")),
            "counts": {
                "total": int(counts.get("total_tests") or (passed + failed)),
                "passed": passed,
                "failed": failed,
                "skipped": 0,
            },
        })
    return suites


def _summary_cases(summary):
    cases = []
    for case in summary.get("test_cases") or []:
        if not isinstance(case, dict):
            continue
        if str(case.get("status") or "").lower() not in ("failed", "fail"):
            continue
        cases.append({
            "case": str(case.get("name") or case.get("test_name") or "unittest"),
            "suite": "unit / %s" % (case.get("package") or "curvine"),
            "status": "FAIL",
            "error": key_error(case.get("error") or case.get("message") or ""),
            "group": "",
        })
    for key, name in (("fio_test", "fio-test"), ("fuse_test", "fuse-test")):
        block = summary.get(key)
        if not isinstance(block, dict):
            continue
        for test in block.get("tests") or []:
            if not isinstance(test, dict) or str(test.get("status")) != "FAIL":
                continue
            cases.append({
                "case": str(test.get("name") or name),
                "suite": name,
                "status": "FAIL",
                "error": key_error(test.get("error") or ""),
                "group": "",
            })
    if summary.get("unittest_error"):
        cases.append({
            "case": "unittest harness",
            "suite": "unittest",
            "status": "FAIL",
            "error": key_error(summary.get("unittest_error")),
            "group": "",
        })
    return cases


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--results", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--exit-code", type=int, default=0)
    args = parser.parse_args(argv)

    fragment = {
        "profile": "daily",
        "suites": [],
        "cases": [],
        "groups": [],
        "cleanup": "not_recorded",
    }
    summary_path = _latest_summary(args.results)
    if summary_path is not None:
        try:
            summary = json.loads(summary_path.read_text())
        except ValueError:
            summary = {}
        fragment["suites"] = _summary_suites(summary)
        fragment["cases"] = _summary_cases(summary)
        fragment["preflight"] = "passed"
        print("[daily] parsed %s" % summary_path)
    else:
        fragment["preflight"] = "failed"
        print("[daily] no test_summary.json under %s" % args.results)

    _write(args.out, fragment)
    if args.exit_code:
        return args.exit_code
    if fragment["preflight"] == "failed":
        return 1
    return 0 if all(s["status"] != "failed" for s in fragment["suites"]) else 1


if __name__ == "__main__":
    sys.exit(main())
