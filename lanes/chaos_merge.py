#!/usr/bin/env python3
"""Attach one chaos scenario fragment to the container lane's run.json.

The chaos block is report-only in phase 1: a scenario whose oracle fails is
recorded as failed evidence but does not turn the lane red. Invalid, blocked
or aborted scenarios are harness/environment failures and do fail the lane.
"""

import argparse
import json
import os
import re
import sys

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

STATUSES = ("passed", "failed", "invalid", "blocked", "aborted")
REASONS = (
    "fault_not_reached", "oracle_safety_violation", "oracle_liveness_timeout",
    "recovery_failed", "environment_unsupported", "external_interference",
    "harness_error", "cleanup_failed", "scenario_aborted",
)
HARNESS_STATUSES = ("invalid", "blocked", "aborted")
SLUG_RE = re.compile(r"^[a-z][a-z0-9_-]{1,63}$")
CHECK_RE = re.compile(r"^[a-z][a-z0-9_]{1,63}$")
CHAOS_FILES = (
    "scenario.json",
    "environment.json",
    "manifest.json",
    "deploy.log",
    "teardown.log",
    "chaos.log",
)
EVIDENCE_RE = re.compile(r"^[a-z_]+(=[a-z0-9_.-]{1,48})?$")


def _text(value, limit, regex=None):
    if not isinstance(value, str):
        return None
    cleaned = " ".join(value.split())
    if not cleaned or len(cleaned) > limit:
        return None
    if any(ord(ch) < 32 for ch in cleaned):
        return None
    if regex is not None and not regex.match(cleaned):
        return None
    return cleaned


def _int(value, minimum=0):
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        return None
    return value


def _inside(path, directory):
    try:
        return os.path.commonpath([os.path.abspath(path), directory]) == directory
    except ValueError:
        return False


def _relative(path, run_dir):
    relative = os.path.relpath(os.path.abspath(path), run_dir)
    if relative == os.pardir or relative.startswith(os.pardir + os.sep):
        return None
    return relative.replace(os.sep, "/")


def _fault_hit_evidence(evidence):
    tokens = []
    rule = evidence.get("rule")
    if isinstance(rule, dict):
        executions = _int(rule.get("executions"))
        if executions:
            tokens.append("rule_executions=%d" % executions)
    crash = evidence.get("crash")
    if isinstance(crash, dict) and crash.get("marker_matched") is True:
        tokens.append("crash_marker")
    observed = _text(evidence.get("operation_observed"), 48, re.compile(r"^[a-z_]+$"))
    if observed and observed not in ("timeout", "unknown"):
        tokens.append("operation_observed=%s" % observed)
    fill = evidence.get("fill")
    if isinstance(fill, dict) and fill.get("present") is True:
        tokens.append("fill_present")
    return tokens


def _block(fragment, chaos_dir, run_dir):
    if not isinstance(fragment, dict):
        raise ValueError("chaos fragment is not an object")
    scenario = _text(fragment.get("id"), 64, SLUG_RE)
    if scenario is None:
        raise ValueError("chaos fragment has an invalid scenario id")
    status = fragment.get("status")
    if status not in STATUSES:
        raise ValueError("chaos status is not one of %s" % ", ".join(STATUSES))
    reason = fragment.get("reason")
    if reason is not None:
        if not isinstance(reason, str) or reason not in REASONS:
            raise ValueError("chaos reason is not a known chaos reason")
    if status == "passed" and reason is not None:
        raise ValueError("passed chaos scenario must not carry a reason")
    if status != "passed" and reason is None:
        raise ValueError("non-passed chaos scenario must carry a reason")
    checks = fragment.get("checks")
    if not isinstance(checks, list):
        raise ValueError("chaos fragment checks must be a list")
    failed_names = []
    for item in checks[:200]:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        if isinstance(name, str) and CHECK_RE.match(name) and item.get("ok") is False:
            if name not in failed_names:
                failed_names.append(name)
    failed_total = sum(1 for item in checks
                       if isinstance(item, dict) and item.get("ok") is False)
    cleanup = fragment.get("cleanup")
    cleanup_ok = bool(isinstance(cleanup, dict) and cleanup.get("ok") is True)
    evidence = fragment.get("evidence")
    if not isinstance(evidence, dict):
        evidence = {}
    hit_tokens = _fault_hit_evidence(evidence)
    interference = []
    for item in fragment.get("interference") or []:
        if not isinstance(item, dict):
            continue
        kind = _text(item.get("kind"), 64, SLUG_RE)
        severity = item.get("severity")
        if kind and severity in ("warning", "critical"):
            interference.append({"kind": kind, "severity": severity})
        if len(interference) >= 10:
            break
    block = {
        "gate_mode": "report_only",
        "scenario": scenario,
        "status": status,
        "seed": _int(fragment.get("seed")) or 0,
        "duration_ms": _int(fragment.get("duration_ms")) or 0,
        "checks": {
            "total": len(checks),
            "failed": failed_total,
            "failed_names": failed_names[:40],
        },
        "fault_hit": bool(hit_tokens),
        "fault_hit_evidence": hit_tokens[:8],
        "cleanup_ok": cleanup_ok,
        "interference": interference,
    }
    title = _text(fragment.get("title"), 120)
    if title:
        block["title"] = title
    for key in ("category", "fault_class"):
        value = _text(fragment.get(key), 64, SLUG_RE)
        if value:
            block[key] = value
    if reason is not None:
        block["reason"] = reason
    artifacts = []
    for name in CHAOS_FILES:
        source = os.path.join(chaos_dir, name)
        if os.path.isfile(source) and not os.path.islink(source):
            relative = _relative(source, run_dir)
            if relative and relative not in artifacts:
                artifacts.append(relative)
    return block, artifacts


def _write(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2)
        handle.write("\n")
    os.replace(tmp, path)


def merge(fragment_json, run_json, chaos_dir):
    chaos_dir = os.path.abspath(chaos_dir)
    run_dir = os.path.dirname(os.path.abspath(run_json))
    if not _inside(chaos_dir, run_dir):
        raise ValueError("chaos directory is outside the run directory")
    fragment_path = os.path.abspath(fragment_json)
    if not _inside(fragment_path, chaos_dir):
        raise ValueError("chaos fragment is outside the chaos directory")
    if os.path.islink(fragment_path) or not os.path.isfile(fragment_path):
        raise ValueError("chaos fragment is not a regular file")
    with open(fragment_path, "r", encoding="utf-8") as handle:
        fragment = json.load(handle)
    block, chaos_artifacts = _block(fragment, chaos_dir, run_dir)
    with open(run_json, "r", encoding="utf-8") as handle:
        run = json.load(handle)
    if not isinstance(run, dict):
        raise ValueError("run.json is not an object")
    run["chaos"] = block
    status = block["status"]
    if run.get("status") in (None, "passed", "aborted"):
        if status in ("passed", "failed"):
            run["status"] = "passed"
            run["failure_attribution"] = None
        else:
            reason = block.get("reason") or "harness_error"
            if status == "aborted" and reason == "harness_error":
                reason = "scenario_aborted"
            run["status"] = "failed"
            run["failure_attribution"] = {
                "phase": "suite",
                "reason": reason,
                "message": "chaos scenario %s was %s" % (block["scenario"], status),
            }
    artifacts = run.get("artifacts")
    artifacts = list(artifacts) if isinstance(artifacts, list) else []
    for relative in chaos_artifacts:
        if relative not in artifacts:
            artifacts.append(relative)
    if artifacts:
        run["artifacts"] = artifacts
    _write(run_json, run)
    return block


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fragment", required=True)
    parser.add_argument("--run-json", required=True)
    parser.add_argument("--chaos-dir", required=True)
    args = parser.parse_args(argv)
    try:
        block = merge(args.fragment, args.run_json, args.chaos_dir)
    except (OSError, ValueError) as exc:
        print("chaos merge: %s" % exc, file=sys.stderr)
        return 1
    print("chaos merge: scenario=%s status=%s fault_hit=%s cleanup_ok=%s"
          % (block["scenario"], block["status"], block["fault_hit"],
             block["cleanup_ok"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
