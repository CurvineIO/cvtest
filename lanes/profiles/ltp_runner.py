#!/usr/bin/env python3
"""Run the manifest LTP suites and write the ltp profile fragment.

Each suite runs through cvtest, but the profile decides pass/skip/fail from the
runltp log so TCONF entries are reported as skipped instead of failed.
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from cvdeploy import evidence  # noqa: E402

MISSING_GROUP = "g-ltp-missing-suite-definition"


def _write(path, data):
    tmp = str(path) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2)
        handle.write("\n")
    os.replace(tmp, path)


def _manifest_suites(manifest_path):
    with open(manifest_path, "r", encoding="utf-8") as handle:
        manifest = json.load(handle)
    for profile in manifest.get("profiles") or []:
        if profile.get("id") == "ltp":
            return list(profile.get("suites") or [])
    raise SystemExit("manifest has no ltp profile")


def _suite_available(name, cvtest_root, ltp_root):
    curated = Path(cvtest_root) / "suites" / "ltp" / "runtest" / name
    installed = Path(ltp_root) / "runtest" / name
    return curated.is_file() or installed.is_file()


def _parse_log(log_path, return_code):
    # LTP stat codes: 0 passes, 32 (TCONF) skips, everything else fails.
    return evidence.parse_ltp_cases(str(log_path), return_code, "suite")


def _suite_status(failed, skipped, return_code):
    # runltp exits non-zero when TCONF cases are present, so a skip-only suite
    # is still a pass; an infrastructure failure leaves no parsed cases.
    return "passed" if failed == 0 and (return_code == 0 or skipped > 0) else "failed"


def _report_errors(json_path, cases):
    """Count tags where runltp's log and cvtest's result.json disagree."""
    try:
        payload = json.loads(Path(json_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0
    if not isinstance(payload, dict):
        return 0
    reported = {
        str(case.get("name")): str(case.get("status") or "").upper()
        for case in payload.get("test_cases") or []
        if isinstance(case, dict) and case.get("name")
    }
    return sum(
        1 for name in set(reported) | set(cases)
        if reported.get(name) != cases.get(name, ("",))[0]
    )


def run_suite(name, args, out_dir):
    curated = _suite_available(name, args.cvtest, args.ltp)
    if not curated:
        missing = [{
            "case": name,
            "suite": "ltp:%s" % name,
            "status": "FAIL",
            "error": "missing suite definition",
            "group": MISSING_GROUP,
        }]
        return {
            "tool": "ltp",
            "suite": "ltp:%s" % name,
            "status": "failed",
            "counts": {"total": 0, "passed": 0, "failed": 0, "skipped": 0},
            "failed_cases": missing,
            "duration_ms": 0,
            "json_path": None,
            "log_path": None,
        }, missing

    json_path = out_dir / ("ltp-%s.json" % name)
    log_path = out_dir / ("ltp-%s.log" % name)
    cmd = [
        sys.executable, str(Path(args.cvtest) / "cvtest"), "run",
        "--suite", "ltp:%s" % name,
        "--mount", args.mount,
        "--ltp", args.ltp,
        "--json", str(json_path),
        "--log", str(log_path),
    ]
    started = time.monotonic()
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    duration_ms = int((time.monotonic() - started) * 1000)
    sys.stdout.write(proc.stdout or "")
    sys.stdout.flush()

    cases = _parse_log(log_path, proc.returncode)
    passed = sum(1 for status, _ in cases.values() if status == "PASSED")
    skipped = sum(1 for status, _ in cases.values() if status == "SKIPPED")
    failed = sum(1 for status, _ in cases.values() if status == "FAILED")
    # runltp exits non-zero when TCONF cases are present, so a skip-only suite
    # is still a pass; an infrastructure failure leaves no parsed cases.
    status = _suite_status(failed, skipped, proc.returncode)
    group = ("g-ltp-" + evidence.slug(name))[:62].rstrip("-._")
    excluded = evidence.ltp_exclusions(args.cvtest)
    failed_cases = []
    for case, (case_status, detail) in sorted(cases.items()):
        if case_status != "FAILED":
            continue
        failed_cases.append({
            "case": case,
            "suite": "ltp:%s" % name,
            "status": "FAIL",
            "error": evidence.key_error(detail),
            "group": group,
        })
    suite = {
        "tool": "ltp",
        "suite": "ltp:%s" % name,
        "status": status,
        "counts": {
            "total": passed + failed + skipped,
            "passed": passed,
            "failed": failed,
            "skipped": skipped,
            "real_failed": sum(1 for case in failed_cases if case["case"] not in excluded),
            "report_errors": _report_errors(json_path, cases),
            "source_failed": failed,
        },
        "failed_cases": failed_cases,
        "duration_ms": duration_ms,
        "json_path": str(json_path),
        "log_path": str(log_path),
    }
    return suite, failed_cases


def _groups(cases):
    groups = {}
    for case in cases:
        group_id = case.get("group")
        if not group_id:
            continue
        entry = groups.get(group_id)
        if entry is None:
            harness = group_id == MISSING_GROUP
            entry = {
                "id": group_id,
                "suite": case.get("suite", "ltp"),
                "profiles": ["ltp"],
                "class": "harness_failure" if harness else "unknown_failure",
                "layer": "harness" if harness else "product",
                "confidence": "high" if harness else "low",
                "hypothesis": (
                    "curated LTP suite definition is missing" if harness else ""
                ),
                "recommendation": (
                    "restore the runtest file for this suite" if harness
                    else "rerun the suite and inspect the failing cases in its run log"
                ),
                "unique_failures": 0,
                "cases": [],
            }
            groups[group_id] = entry
        entry["cases"].append(case["case"])
        entry["unique_failures"] = len(entry["cases"])
    for entry in groups.values():
        suite = entry.pop("suite", "ltp")
        if not entry["hypothesis"]:
            entry["hypothesis"] = evidence.safe_text(
                "%s reports %d failing cases" % (suite, entry["unique_failures"])
            )
    return list(groups.values())


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mount", required=True)
    parser.add_argument("--ltp", default="/opt/ltp")
    parser.add_argument("--cvtest", default=os.environ.get("CVTEST_ROOT", "/cvtest"))
    parser.add_argument("--manifest", default=None)
    parser.add_argument("--out", required=True)
    parser.add_argument("--suites", default=None,
                        help="comma-separated profile suite names; defaults to the manifest")
    args = parser.parse_args(argv)

    if args.suites:
        suites = [item.strip() for item in args.suites.split(",") if item.strip()]
    else:
        manifest = args.manifest or os.path.join(args.cvtest, "manifests", "full-chain-profiles.json")
        suites = [item.split(":", 1)[-1] for item in _manifest_suites(manifest)]

    out_dir = Path(args.out).parent
    out_dir.mkdir(parents=True, exist_ok=True)
    fragment = {
        "profile": "ltp",
        "suites": [],
        "cases": [],
        "groups": [],
        "suites_expected": ["ltp:%s" % name for name in suites],
        "cleanup": "not_recorded",
    }
    exit_code = 0
    for suite_name in suites:
        suite, failures = run_suite(suite_name, args, out_dir)
        fragment["suites"].append(suite)
        fragment["cases"].extend(failures)
        if suite["status"] == "failed":
            exit_code = 1

    fragment["groups"] = _groups(fragment["cases"])

    if not shutil.which("runltp") and not Path(args.ltp, "runltp").is_file():
        fragment["preflight"] = "failed"
        exit_code = 1

    _write(args.out, fragment)
    print("[ltp] wrote %s (%d suites, %d failed cases)"
          % (args.out, len(fragment["suites"]), len(fragment["cases"])))
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
