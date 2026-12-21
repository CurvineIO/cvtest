#!/usr/bin/env python3
"""Merge lane run directories into one report input.

The container lane writes one run directory per profile. This tool walks the
runs root, reads every run.json and produces a single run-shaped document plus
a profile table, so tools/render_public_report.py can publish one report that
covers every profile of the night, the way the historical full-chain report
did. Nothing but sanitized counts and case names reaches the output.
"""

import argparse
import json
import os
import sys

TOOLS_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, TOOLS_DIR)
import render_public_report as report  # noqa: E402
sys.path.insert(0, os.path.join(os.path.dirname(TOOLS_DIR), "lanes"))
import lane_common  # noqa: E402

STATUS_ORDER = ("passed", "known_failures", "failed", "build_failed",
                "deploy_failed", "aborted")
# not_run ranks lowest on purpose: a profile that skipped the benchmark must not
# hide the verdict of one that measured it.
PERF_STATUS_ORDER = ("not_run", "passed", "degraded", "failed")
CLASS_OF_STATUS = {
    "passed": "passed",
    "known_failures": "known_failures",
    "failed": "failed",
    "build_failed": "build_failed",
    "deploy_failed": "deploy_failed",
    "aborted": "aborted",
}


def _load(path):
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


def _stage(run, name):
    for stage in run.get("deploy") or []:
        if isinstance(stage, dict) and stage.get("name") == name:
            return stage
    return None


def _dir_label(run_dir):
    """The run's own name: a build-failure record sits one level deeper."""
    normalized = os.path.normpath(run_dir)
    base = os.path.basename(normalized)
    if base == "build-failure":
        return os.path.basename(os.path.dirname(normalized)) or base
    return base


def profile_name(run, run_dir):
    chaos = run.get("chaos")
    if isinstance(chaos, dict):
        scenario = chaos.get("scenario")
        if isinstance(scenario, str) and report.SAFE_TOOL_RE.match(scenario):
            return "chaos:%s" % scenario
    suites = [item for item in run.get("suites") or [] if isinstance(item, dict)]
    for entry in suites:
        suite = entry.get("suite")
        if isinstance(suite, str) and suite and entry.get("tool") != "nextest":
            return suite
    for entry in suites:
        suite = entry.get("suite")
        if isinstance(suite, str) and suite:
            return suite
    return _dir_label(run_dir)


def _elapsed_ms(run):
    started = report._parse_time(run.get("started_at"))
    finished = report._parse_time(run.get("finished_at"))
    if started is None or finished is None:
        return 0
    return max(0, int((finished - started).total_seconds() * 1000))


def profile_row(run, run_dir):
    cleanup = run.get("cleanup") or {}
    leftover = int(cleanup.get("processes_left") or 0) + int(cleanup.get("mounts_left") or 0)
    preflight = _stage(run, "preflight")
    if preflight is None:
        preflight_state = "NOT_RECORDED"
    else:
        preflight_state = report.DEPLOY_STATUS.get(preflight.get("status"), "FAIL")
    status = run.get("status")
    failed_suites = sum(
        1 for entry in run.get("suites") or []
        if isinstance(entry, dict)
        and int((entry.get("counts") or {}).get("failed") or 0) > 0)
    duration = 0
    for stage in run.get("deploy") or []:
        if isinstance(stage, dict):
            duration += int(stage.get("duration_ms") or 0)
    for entry in run.get("suites") or []:
        if isinstance(entry, dict):
            duration += int(entry.get("duration_ms") or 0)
    if duration == 0:
        duration = _elapsed_ms(run)
    # The lane keeps a run passed when every failure is known; the report still
    # counts it as not passed, while the class column names the reason.
    passed = status == "passed" and failed_suites == 0
    return {
        "name": profile_name(run, run_dir),
        "preflight": preflight_state,
        "result": "PASS" if passed else "FAIL",
        "duration_ms": duration,
        "class": ("known_failures" if status == "passed" and failed_suites
                  else CLASS_OF_STATUS.get(status, "failed")),
        "cleanup": "PASSED" if leftover == 0 else "FAILED",
    }


def discover(root):
    """Run directories under root, oldest first. Each holds one profile."""
    found = []
    for entry in sorted(os.listdir(root)) if os.path.isdir(root) else []:
        candidate = os.path.join(root, entry)
        if not os.path.isdir(candidate) or entry in ("work", "build-failure"):
            continue
        run_json = lane_common.find_run_json(candidate)
        if run_json:
            found.append((candidate, run_json))
    found.sort(key=lambda item: _load(item[1]).get("started_at") or "")
    return found


def _merge_performance(runs):
    """One performance block for the night, or None when nothing measured."""
    blocks = [run["performance"] for _, run in runs
              if isinstance(run.get("performance"), dict)]
    if not blocks:
        return None
    merged = {"status": "not_run", "metadata": [], "fio": []}
    for block in blocks:
        for table in ("metadata", "fio"):
            for row in block.get(table) or []:
                if isinstance(row, dict) and row.get("item"):
                    merged[table].append(row)
        status = block.get("status")
        if status in PERF_STATUS_ORDER:
            merged["status"] = max((merged["status"], status), key=PERF_STATUS_ORDER.index)
        if block.get("gate_mode") == "blocking":
            merged["gate_mode"] = "blocking"
        context = block.get("context")
        if isinstance(context, dict) and "context" not in merged:
            merged["context"] = context
    return merged


def _merge_chaos(runs):
    blocks = []
    for _, run in runs:
        block = run.get("chaos")
        if isinstance(block, dict):
            blocks.append(block)
    return blocks or None


def _merge_failure_groups(runs):
    """One entry per group id; cases and the first non-empty field win."""
    merged = []
    index = {}
    for _, run in runs:
        for entry in run.get("failure_groups") or []:
            if not isinstance(entry, dict):
                continue
            gid = entry.get("id")
            if not isinstance(gid, str) or not gid:
                continue
            target = index.get(gid)
            if target is None:
                target = {"id": gid, "cases": []}
                index[gid] = target
                merged.append(target)
            for key in ("class", "layer", "confidence", "hypothesis",
                        "recommendation", "issue"):
                if target.get(key) is None and entry.get(key) is not None:
                    target[key] = entry[key]
            for case in entry.get("cases") or []:
                if isinstance(case, str) and case not in target["cases"]:
                    target["cases"].append(case)
    return merged


def _merge_risks(runs):
    risks = []
    for _, run in runs:
        for risk in run.get("risks") or []:
            if isinstance(risk, str) and risk and risk not in risks:
                risks.append(risk)
    return risks[:8]


def merge(runs):
    """runs is a list of (run_dir, run_dict) ordered oldest first."""
    if not runs:
        raise ValueError("no run.json found")
    profiles = [profile_row(run, run_dir) for run_dir, run in runs]
    # The same suite can legitimately run twice in one night; the table needs
    # one distinguishable row per run.
    seen = {}
    for row in profiles:
        seen[row["name"]] = seen.get(row["name"], 0) + 1
        if seen[row["name"]] > 1:
            row["name"] = "%s-%d" % (row["name"], seen[row["name"]])
    suites = []
    for run_dir, run in runs:
        for entry in run.get("suites") or []:
            if not isinstance(entry, dict):
                continue
            copied = dict(entry)
            copied["run_dir"] = os.path.abspath(run_dir)
            suites.append(copied)
    worst = "passed"
    for _, run in runs:
        status = run.get("status")
        if status in STATUS_ORDER and STATUS_ORDER.index(status) > STATUS_ORDER.index(worst):
            worst = status
    starts = [run.get("started_at") for _, run in runs if run.get("started_at")]
    ends = [run.get("finished_at") for _, run in runs if run.get("finished_at")]
    processes = sum(int((run.get("cleanup") or {}).get("processes_left") or 0) for _, run in runs)
    mounts = sum(int((run.get("cleanup") or {}).get("mounts_left") or 0) for _, run in runs)
    attribution = next((run["failure_attribution"] for _, run in runs
                        if isinstance(run.get("failure_attribution"), dict)
                        and run["failure_attribution"]), None)
    build = next((run["build"] for _, run in runs if isinstance(run.get("build"), dict)), None)
    merged = {
        "schema_version": max(int(run.get("schema_version") or 1) for _, run in runs),
        "status": worst,
        "started_at": min(starts) if starts else None,
        "finished_at": max(ends) if ends else None,
        "suites": suites,
        "deploy": [],
        "cleanup": {"processes_left": processes, "mounts_left": mounts},
        "profiles": profiles,
    }
    if attribution is not None:
        merged["failure_attribution"] = attribution
    if build is not None:
        merged["build"] = build
    performance = _merge_performance(runs)
    if performance is not None:
        merged["performance"] = performance
    chaos = _merge_chaos(runs)
    if chaos is not None:
        merged["chaos"] = chaos
    groups = _merge_failure_groups(runs)
    if groups:
        merged["failure_groups"] = groups
    risks = _merge_risks(runs)
    if risks:
        merged["risks"] = risks
    expected = []
    for _, run in runs:
        for suite in run.get("suites_expected") or []:
            if isinstance(suite, str) and suite and suite not in expected:
                expected.append(suite)
    if expected:
        merged["suites_expected"] = expected
    return merged


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runs_dir")
    parser.add_argument("--out", required=True)
    args = parser.parse_args(argv)

    located = []
    for run_dir, run_json in discover(args.runs_dir):
        try:
            # Suite paths are relative to the directory holding run.json, which
            # is not always the walked profile directory.
            located.append((os.path.dirname(os.path.abspath(run_json)), _load(run_json)))
        except (OSError, ValueError) as exc:
            print("skipping %s: %s" % (run_json, exc), file=sys.stderr)
    if not located:
        print("no run.json under %s" % args.runs_dir, file=sys.stderr)
        return 1
    aggregate = merge(located)
    directory = os.path.dirname(os.path.abspath(args.out))
    if directory:
        os.makedirs(directory, exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as handle:
        json.dump(aggregate, handle, indent=2)
        handle.write("\n")
    print("aggregated %d profiles into %s" % (len(aggregate["profiles"]), args.out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
