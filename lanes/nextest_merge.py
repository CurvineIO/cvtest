#!/usr/bin/env python3
"""Classify the nextest source suite and merge it into the run's run.json.

Runs inside the container after cvdeploy has written run.json. The lane is
green only when every failure is listed in the known-failure baseline:
known-only runs get status `known_failures` (exit 0), any new or unclassified
failure gets status `failed` with a `phase=tests` attribution.

Exit status is the suite verdict (0 = passed or known-only, 1 = failed), so the
container shell can use it directly.
"""

import argparse
import html
import json
import os
import re
import sys

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from cvdeploy import evidence  # noqa: E402

SUITE_FAILED = 1
SUITE_PASSED = 0
MAX_FAILED_CASES = 200
MAX_CASE_NAME = 200
JUNIT_CASE_RE = re.compile(r"<testcase\b([^>]*?)(?:/>|>(.*?)</testcase>)", re.S)
JUNIT_ATTR_RE = re.compile(r'\b(name|classname)="([^"]*)"')
JUNIT_FAILURE_RE = re.compile(
    r"<(failure|rerunFailure|error)\b[^>]*>(.*?)</\1>", re.S)


def _load(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _int(value, default=0):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    return max(int(value), 0)


def junit_failures(path):
    """Return ({junit name: raw failure body}, number of failed cases).

    The junit report is the log-side source: a case listed as failed by
    nextest but missing here (or the reverse) is what the reconciliation
    column in the public report shows. A retried case keeps its last body:
    `rerunFailure` is the attempt whose verdict stands.
    """
    try:
        with open(path, "r", encoding="utf-8") as handle:
            text = handle.read()
    except OSError:
        return {}, None
    bodies = {}
    failures = 0
    for attrs, block in JUNIT_CASE_RE.findall(text):
        matches = JUNIT_FAILURE_RE.findall(block or "")
        if not matches:
            continue
        failures += 1
        pairs = dict(JUNIT_ATTR_RE.findall(attrs))
        name = pairs.get("name")
        if name:
            bodies[name] = html.unescape(matches[-1][1])
    return bodies, failures


def _lookup(failures, package, test_file, test_case):
    for key in ("%s::%s::%s" % (package, test_file, test_case),
                "%s::%s" % (package, test_case),
                "%s::%s" % (test_file, test_case),
                test_case):
        if key in failures:
            return failures[key]
    return ""


def _case_evidence(summary, classification, failures, suite_name):
    """Per-case detail and root-cause groups for the public report.

    A case in the curated baseline is a known product failure with a confirmed
    attribution; a new one is deliberately unknown until someone reads the log.
    """
    known = set(classification.get("known_cases") or [])
    new = set(classification.get("new_cases") or [])
    packages = {}
    cases = []
    contexts = {}
    for case in summary.get("test_cases") or []:
        if not isinstance(case, dict):
            continue
        if str(case.get("status") or "").upper() not in ("FAILED", "FAIL"):
            continue
        package = str(case.get("package") or "")
        test_file = str(case.get("test_file") or "")
        test_case = str(case.get("test_case") or case.get("name") or "")
        name = "::".join(part for part in (package, test_file, test_case) if part)
        group = ("g-nextest-" + evidence.slug(package))[:62].rstrip("-._")
        collected = packages.setdefault(group, {"name": package, "cases": [], "new": 0})
        collected["cases"].append(name)
        if name in new or test_case in new:
            collected["new"] += 1
        if len(name) > MAX_CASE_NAME:
            continue
        error, context = evidence.failure_context(
            _lookup(failures, package, test_file, test_case))
        cases.append({
            "case": name,
            "suite": suite_name,
            "status": "FAIL",
            "error": error,
            "group": group,
        })
        if context:
            contexts[name] = {"error": error, "context": context}
    groups = []
    for group_id, collected in packages.items():
        pre_existing = not collected["new"]
        count = len(collected["cases"])
        groups.append({
            "id": group_id,
            "class": "pre_existing_failure" if pre_existing else "unknown_failure",
            "layer": "product",
            "confidence": "high" if pre_existing else "low",
            "hypothesis": evidence.safe_text(
                "%s reports %d failing tests" % (collected["name"] or "nextest", count)),
            "recommendation": evidence.safe_text(
                "rerun %s and check it against the baseline" % (collected["name"] or "nextest")),
            "cases": collected["cases"][:MAX_FAILED_CASES],
        })
    return cases[:MAX_FAILED_CASES], groups, contexts


def classify(summary, classification, test_rc, junit=None, suite_name="nextest"):
    """Return the suite verdict and counters from the nextest evidence."""
    total = _int(summary.get("total_tests"))
    passed = _int(summary.get("passed_tests"))
    failed = _int(summary.get("failed_tests"))
    skipped = _int(summary.get("skipped_tests"))
    have_summary = bool(summary) and (total > 0 or failed > 0 or passed > 0)

    known = _int(classification.get("known"))
    new = _int(classification.get("new"), failed)
    stale = classification.get("stale")
    if not isinstance(stale, int) or isinstance(stale, bool):
        stale = len(classification.get("stale_entries") or [])

    if not have_summary:
        status = "failed"
        reason = "test_harness_failed"
    elif new > 0:
        status = "failed"
        reason = "test_failures"
    elif failed > known + new:
        status = "failed"
        reason = "test_failures"
    elif test_rc != 0 and known == 0:
        status = "failed"
        reason = "test_harness_failed"
    else:
        status = "passed"
        reason = None

    rate = None
    if have_summary:
        raw = summary.get("success_rate")
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            rate = float(raw)
            if rate > 1.0:
                rate = rate / 100.0
        else:
            rate = float(passed) / float(total) if total else 0.0
        rate = min(max(rate, 0.0), 1.0)

    bodies, logged = junit if junit else ({}, None)
    failed_cases, groups, contexts = _case_evidence(
        summary, classification, bodies, suite_name)
    return {
        "status": status,
        "reason": reason,
        "counts": {"total": total, "passed": passed, "failed": failed, "skipped": skipped},
        "success_rate": rate,
        "known": known,
        "new": new,
        "stale": stale,
        "has_summary": have_summary,
        "failed_cases": failed_cases,
        "groups": groups,
        "contexts": contexts,
        "source_failed": logged,
    }


def apply_to_run(run, verdict, suite_name, result_rel, log_rel, duration_ms):
    """Merge the nextest verdict into a run.json object; returns the new status."""
    entry = {
        "tool": "nextest",
        "suite": suite_name,
        "status": verdict["status"],
        "json_path": result_rel,
        "log_path": log_rel,
        "counts": verdict["counts"],
        "success_rate": verdict["success_rate"] if verdict["success_rate"] is not None else 0.0,
        "duration_ms": duration_ms,
        "classification": {
            "known": verdict["known"],
            "new": verdict["new"],
            "stale": verdict["stale"],
        },
    }
    if verdict.get("failed_cases"):
        entry["failed_cases"] = verdict["failed_cases"][:MAX_FAILED_CASES]
    if verdict.get("source_failed") is not None:
        entry["counts"]["source_failed"] = verdict["source_failed"]
    run.setdefault("suites", []).append(entry)
    current = run.get("status")
    # `aborted` is the seed status: the container reached the merge, so its
    # verdict replaces the placeholder. Real failures (deploy_failed, ...)
    # are preserved.
    if current in (None, "passed", "aborted"):
        if verdict["status"] == "passed" and verdict["known"] > 0:
            run["status"] = "known_failures"
            run["failure_attribution"] = None
        elif verdict["status"] == "passed":
            run["status"] = "passed"
            run["failure_attribution"] = None
        else:
            run["status"] = "failed"
            run["failure_attribution"] = {
                "phase": "tests",
                "reason": verdict["reason"] or "test_failures",
                "message": "nextest: %d known, %d new, %d failed of %d"
                % (verdict["known"], verdict["new"],
                   verdict["counts"]["failed"], verdict["counts"]["total"]),
            }
    groups = verdict.get("groups") or []
    if groups:
        declared = list(run.get("failure_groups") or [])
        seen = {group.get("id") for group in declared}
        for group in groups:
            if group.get("id") not in seen:
                declared.append(group)
                seen.add(group.get("id"))
        run["failure_groups"] = declared[:40]
    risks = list(run.get("risks") or [])
    if verdict["known"]:
        risks.append("%d nextest cases remain in the known-failure baseline"
                     % verdict["known"])
    if verdict["new"]:
        risks.append("%d nextest failures are not in the known-failure baseline"
                     % verdict["new"])
    if risks:
        run["risks"] = risks[:8]
    return run["status"]


def merge(nextest_dir, run_json, duration_ms, test_rc, profile):
    suite_dir = nextest_dir
    summary_path = os.path.join(suite_dir, "test_summary.json")
    known_path = os.path.join(suite_dir, "known_failures.json")
    result_path = os.path.join(suite_dir, "result.json")
    log_path = os.path.join(suite_dir, "run.log")

    summary = _load(summary_path)
    classification = _load(known_path)
    suite_name = "nextest:" + profile
    junit_path = os.path.join(suite_dir, "junit.xml")
    junit = junit_failures(junit_path) if os.path.isfile(junit_path) else None
    verdict = classify(summary, classification, test_rc, junit, suite_name)

    result = {
        "status": verdict["status"],
        "counts": verdict["counts"],
        "success_rate": verdict["success_rate"] if verdict["success_rate"] is not None else 0.0,
        "duration_ms": duration_ms,
        "exit_code": test_rc,
        "known_failures": verdict["known"],
        "new_failures": verdict["new"],
        "stale_failures": verdict["stale"],
    }
    _write(result_path, result)
    contexts = verdict.get("contexts") or {}
    if contexts:
        _write(os.path.join(suite_dir, "error_candidates.json"),
               {"suite": suite_name, "cases": contexts})

    if os.path.isfile(run_json):
        run = _load(run_json)
        base = os.path.dirname(os.path.abspath(run_json))
        status = apply_to_run(
            run,
            verdict,
            suite_name,
            os.path.relpath(result_path, base),
            os.path.relpath(log_path, base),
            duration_ms,
        )
        artifacts = run.setdefault("artifacts", [])
        for name in ("result.json", "run.log", "junit.xml", "test_summary.json",
                     "known_failures.json", "error_candidates.json"):
            path = os.path.join(suite_dir, name)
            if not os.path.isfile(path):
                continue
            rel = os.path.relpath(path, base)
            if rel not in artifacts:
                artifacts.append(rel)
        _write(run_json, run)
        print("nextest: status=%s known=%d new=%d" % (status, verdict["known"], verdict["new"]))
    else:
        print("nextest: run.json is missing; leaving suite evidence on disk", file=sys.stderr)
        print("nextest: suite=%s known=%d new=%d" % (verdict["status"], verdict["known"], verdict["new"]))

    return SUITE_PASSED if verdict["status"] == "passed" else SUITE_FAILED


def _write(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2)
        handle.write("\n")
    os.replace(tmp, path)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--nextest-dir", required=True)
    parser.add_argument("--run-json", required=True)
    parser.add_argument("--duration-ms", type=int, required=True)
    parser.add_argument("--test-rc", type=int, required=True)
    parser.add_argument("--profile", required=True)
    args = parser.parse_args(argv)
    return merge(args.nextest_dir, args.run_json, args.duration_ms, args.test_rc, args.profile)


if __name__ == "__main__":
    sys.exit(main())
