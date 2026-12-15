#!/usr/bin/env python3
"""Render a sanitized full-chain public report from an aggregate document.

The input is produced by tools/full_chain.py aggregate. It contains only
profile-level outcomes; private run directories, hosts, commits and image
digests are never copied. A NO-GO report is still a successful render.

Exit status is 0 when a valid report is produced, 2 for invalid input or a
policy violation.
"""

import argparse
import datetime
import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import render_public_report as container_report  # noqa: E402

SLUG = "full-chain"
EVENT_TYPE = "curvine-full-chain-report"
MAX_BYTES = 50000
MAX_CASES = 50
SAFE_WORD_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.:#/+%-]{0,199}$")
CJK_RE = container_report.CJK_RE
FORBIDDEN = container_report.FORBIDDEN
H1_RE = re.compile(r"^# ", re.M)
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

DEFAULT_BASELINE = Path(__file__).resolve().parent.parent / "config" / "full-chain-perf-baseline.json"


def _read_json(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _parse_time(value):
    text = str(value or "").strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.timezone.utc)
    return parsed.astimezone(datetime.timezone.utc)


def _report_date(aggregate):
    for key in ("started_at", "finished_at"):
        parsed = _parse_time(aggregate.get(key))
        if parsed:
            return parsed.strftime("%Y-%m-%d")
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")


def _cell(value):
    return container_report._cell(value)


def _table(header, rows):
    return container_report._table(header, rows)


def _duration(value):
    return container_report._duration(value)


def _int(value, default=0):
    return container_report._int(value, default)


def _safe_text(value, fallback="not published"):
    text = "" if value is None else str(value)
    text = text.replace("|", "/").replace("\n", " ").replace("\r", " ")
    if not text:
        return fallback
    for pattern, _label in FORBIDDEN:
        if pattern.search(text):
            return fallback
    if CJK_RE.search(text) or "`" in text or "<" in text:
        return fallback
    return text[:240]


def _status(value, mapping, default):
    return mapping.get(str(value or "").lower(), default)


def _profile_label(profile):
    return str(profile.get("profile") or "unknown")


def _profile_result(profile):
    status = str(profile.get("status") or "not_run").lower()
    if status == "passed":
        return "PASS"
    if status == "not_run":
        return "NOT_RUN"
    if status == "skipped":
        return "SKIPPED"
    return "FAIL"


def _preflight(profile):
    value = str(profile.get("preflight") or "not_recorded").lower()
    return {"passed": "PASS", "failed": "FAIL"}.get(value, "NOT_RECORDED")


def _cleanup(profile):
    value = str(profile.get("cleanup") or "not_recorded").lower()
    return {"passed": "PASS", "failed": "FAIL"}.get(value, "NOT_RECORDED")


def _failed_profiles(aggregate):
    failed = []
    for profile in aggregate.get("profiles") or []:
        if _profile_result(profile) not in ("PASS",):
            failed.append(profile)
    return failed


def _all_cases(aggregate):
    cases = []
    for profile in aggregate.get("profiles") or []:
        for case in profile.get("cases") or []:
            if not isinstance(case, dict):
                continue
            if str(case.get("status") or "").upper() not in ("FAIL", "FAILED"):
                continue
            cases.append({
                "case": _safe_text(case.get("case"), "unnamed case"),
                "suite": _safe_text(case.get("suite"), "-"),
                "status": "FAIL",
                "error": _safe_text(case.get("error"), "-"),
                "group": _safe_text(case.get("group"), "unattributed"),
                "profile": _profile_label(profile),
            })
    return cases


def _grouped_cases(cases):
    grouped = {}
    for case in cases:
        key = case["group"] or "unattributed"
        grouped.setdefault(key, []).append(case)
    return grouped


# The row verdict lives in one place so both report kinds degrade a row the same
# way; the writers only publish measured values.
_row_status = container_report._perf_status


def _perf_rows(perf, baseline):
    metadata = perf.get("metadata") if isinstance(perf.get("metadata"), list) else []
    fio = perf.get("fio") if isinstance(perf.get("fio"), list) else []
    base_meta = {item.get("item"): item for item in (baseline.get("metadata") or []) if isinstance(item, dict)}
    base_fio = {item.get("item"): item for item in (baseline.get("fio") or []) if isinstance(item, dict)}

    meta_rows = []
    for item in metadata:
        if not isinstance(item, dict):
            continue
        name = _safe_text(item.get("item"), "unknown")
        base = base_meta.get(item.get("item"), {})
        value = item.get("value")
        base_value = base.get("value")
        value_delta = "-"
        if isinstance(value, (int, float)) and isinstance(base_value, (int, float)) and base_value:
            value_delta = "%+.1f%%" % ((float(value) / float(base_value) - 1.0) * 100.0)
        p99 = item.get("p99_ms")
        base_p99 = base.get("p99_ms")
        p99_delta = "-"
        if isinstance(p99, (int, float)) and isinstance(base_p99, (int, float)) and base_p99:
            p99_delta = "%+.1f%%" % ((float(p99) / float(base_p99) - 1.0) * 100.0)
        avg = item.get("avg_cost_ms")
        meta_rows.append([
            name,
            "%s %s" % (value if isinstance(value, (int, float)) else "-", item.get("value_unit") or ""),
            avg if isinstance(avg, (int, float)) else "-",
            item.get("p50_ms") if isinstance(item.get("p50_ms"), (int, float)) else "-",
            item.get("p95_ms") if isinstance(item.get("p95_ms"), (int, float)) else "-",
            p99 if isinstance(p99, (int, float)) else "-",
            item.get("max_ms") if isinstance(item.get("max_ms"), (int, float)) else "-",
            _int(item.get("samples")),
            _int(item.get("errors")),
            base_value if isinstance(base_value, (int, float)) else "-",
            value_delta,
            base_p99 if isinstance(base_p99, (int, float)) else "-",
            p99_delta,
            _row_status(value, p99, base),
        ])

    fio_rows = []
    for item in fio:
        if not isinstance(item, dict):
            continue
        name = _safe_text(item.get("item"), "unknown")
        base = base_fio.get(item.get("item"), {})
        speed = item.get("speed_gib_s")
        base_speed = base.get("speed_gib_s")
        speed_delta = "-"
        if isinstance(speed, (int, float)) and isinstance(base_speed, (int, float)) and base_speed:
            speed_delta = "%+.1f%%" % ((float(speed) / float(base_speed) - 1.0) * 100.0)
        p99 = item.get("p99_ms")
        base_p99 = base.get("p99_ms")
        p99_delta = "-"
        if isinstance(p99, (int, float)) and isinstance(base_p99, (int, float)) and base_p99:
            p99_delta = "%+.1f%%" % ((float(p99) / float(base_p99) - 1.0) * 100.0)
        fio_rows.append([
            name,
            speed if isinstance(speed, (int, float)) else "-",
            item.get("iops") if isinstance(item.get("iops"), (int, float)) else "-",
            item.get("avg_cost_ms") if isinstance(item.get("avg_cost_ms"), (int, float)) else "-",
            item.get("p50_ms") if isinstance(item.get("p50_ms"), (int, float)) else "-",
            item.get("p95_ms") if isinstance(item.get("p95_ms"), (int, float)) else "-",
            p99 if isinstance(p99, (int, float)) else "-",
            item.get("max_ms") if isinstance(item.get("max_ms"), (int, float)) else "-",
            _int(item.get("samples")),
            _int(item.get("errors")),
            base_speed if isinstance(base_speed, (int, float)) else "-",
            speed_delta,
            base_p99 if isinstance(base_p99, (int, float)) else "-",
            p99_delta,
            _row_status(speed, p99, base),
        ])
    return meta_rows, fio_rows


def _profile_analysis(profile):
    analysis = profile.get("analysis") if isinstance(profile.get("analysis"), dict) else {}
    attribution = profile.get("attribution") if isinstance(profile.get("attribution"), dict) else {}
    actual = analysis.get("actual")
    if not actual and attribution:
        actual = "Phase %s, reason %s." % (
            _safe_text(attribution.get("phase"), "unknown"),
            _safe_text(attribution.get("reason"), "unknown"),
        )
    if not actual:
        actual = "Profile reported %s." % _safe_text(profile.get("status"), "unknown")
    return {
        "goal": _safe_text(analysis.get("goal"), "Complete the profile test scope."),
        "expected": _safe_text(analysis.get("expected"), "All required cases pass."),
        "actual": _safe_text(actual, "The profile did not pass."),
        "impact": _safe_text(analysis.get("impact"), "Blocks the full-chain quality gate."),
        "class": _safe_text(profile.get("class"), "unknown_failure"),
        "layer": _safe_text(analysis.get("layer"), "test"),
        "confidence": _safe_text(analysis.get("confidence"), "low"),
        "next": _safe_text(analysis.get("next"), "The profile owner completes attribution."),
    }


def render(aggregate, baseline=None):
    if not isinstance(aggregate, dict) or aggregate.get("kind") != "curvine-full-chain":
        raise ValueError("input is not a full-chain aggregate")
    date = _report_date(aggregate)
    if not DATE_RE.match(date):
        raise ValueError("aggregate has no usable date")
    profiles = [p for p in aggregate.get("profiles") or [] if isinstance(p, dict)]
    if not profiles:
        raise ValueError("aggregate has no profiles")
    verdict = "GO" if aggregate.get("verdict") == "GO" else "NO-GO"
    go = verdict == "GO"
    failed = _failed_profiles(aggregate)
    missing = [str(item) for item in aggregate.get("missing_profiles") or []]
    cases = _all_cases(aggregate)
    grouped = _grouped_cases(cases)
    groups = [g for g in aggregate.get("groups") or [] if isinstance(g, dict)]
    attributed = sum(1 for case in cases if case["group"] and case["group"] != "unattributed")
    total_cases = len(cases)
    reported_total = 0
    for profile in profiles:
        for suite in profile.get("suites") or []:
            counts = suite.get("counts") if isinstance(suite.get("counts"), dict) else {}
            reported_total += _int(counts.get("failed"))
    cleanup_ok = sum(1 for p in profiles if _cleanup(p) == "PASS")
    cleanup_failed = sum(1 for p in profiles if _cleanup(p) == "FAIL")
    cleanup_recorded = cleanup_ok + cleanup_failed
    passed_profiles = sum(1 for p in profiles if _profile_result(p) == "PASS")
    failed_count = len(profiles) - passed_profiles

    lines = [
        "---",
        'title: "Curvine full-chain daily test report - %s"' % date,
        'linkTitle: "%s full-chain"' % date,
        "date: %sT00:00:00Z" % date,
        "weight: -%s" % date.replace("-", ""),
        "tags: [full-chain, daily, %s]" % ("go" if go else "no-go"),
        "---",
        "",
        "## Quality conclusion",
        "",
        "### Executive summary",
        "",
    ]

    if go:
        summary = ("Release decision: **GO**. Pipeline **PASS**; ran %d profiles, "
                   "%d passed, %d failed." % (len(profiles), passed_profiles, failed_count))
        lines += ["> [!TIP]", "> " + summary, ""]
    else:
        summary = ("Release decision: **NO-GO**. Pipeline **FAIL**; ran %d profiles, "
                   "%d passed, %d failed." % (len(profiles), passed_profiles, failed_count))
        lines += ["> [!CAUTION]", "> " + summary, ""]
        lines.append("A blocking condition exists. This revision is not releasable.")
        lines.append("")

    full_chain_ok = not aggregate.get("blocking")
    attribution_ok = total_cases == 0 or attributed == total_cases
    gates = [
        ["Full-chain result",
         "All required profiles passed",
         "%d/%d profiles passed" % (passed_profiles, len(profiles)),
         "PASS" if full_chain_ok else "FAIL"],
        ["Failure attribution",
         "Failures classified into root-cause groups",
         "%d/%d cases attributed" % (attributed, total_cases) if total_cases else "0 failures",
         "PASS" if attribution_ok else "FAIL"],
        ["Resource cleanup",
         "No profile cleanup failed",
         "%d passed, %d failed, %d not recorded" % (
             cleanup_ok, cleanup_failed, len(profiles) - cleanup_recorded),
         "PASS" if cleanup_failed == 0 else "FAIL"],
    ]
    lines += ["### Quality gates", ""]
    lines += _table(["Gate", "Criterion", "Actual", "Verdict"], gates)
    lines += ["", "### Conclusion", ""]
    if go:
        lines.append("All required profiles passed. Performance differences remain report only.")
    else:
        if missing:
            lines.append("Required profiles did not report: %s." % ", ".join(
                _safe_text(item, "unknown") for item in missing))
        unattributed = [ _profile_label(p) for p in failed if _profile_result(p) not in ("PASS", "NOT_RUN") ]
        if unattributed:
            lines.append("Unattributed failed profiles: %s." % ", ".join(
                _safe_text(item, "unknown") for item in unattributed))
        gaps = (aggregate.get("coverage") or {}).get("blocking_gaps") or []
        if gaps:
            lines.append("Coverage gaps remain; the profile matrix is not yet complete.")
        lines.append("Route by failure class into product fix, harness fix, or environment work.")
    lines += ["", "## Test results", "", "### Profile summary", ""]
    rows = []
    for profile in profiles:
        rows.append([
            _profile_label(profile),
            _preflight(profile),
            _profile_result(profile),
            _duration(profile.get("duration_ms")),
            _safe_text(profile.get("class"), "unknown"),
            _cleanup(profile),
        ])
    lines += _table(["Profile", "Preflight", "Result", "Duration", "Class", "Cleanup"], rows)
    lines.append("")

    ltp = aggregate.get("ltp") if isinstance(aggregate.get("ltp"), dict) else {}
    if ltp.get("suites"):
        lines += ["### LTP", ""]
        status = str(ltp.get("status") or "not_run").replace("_", " ").upper()
        stats = ltp.get("stats") if isinstance(ltp.get("stats"), dict) else {}
        lines += [
            "- Status: **%s**" % status,
            "- Suites completed: %d" % len(ltp.get("suites") or []),
            "- Stats: %d passed / %d real failed / %d skipped / %d report-consistency errors"
            % (_int(stats.get("passed")), _int(stats.get("failed")),
               _int(stats.get("skipped")), _int(stats.get("report_errors"))),
            "",
        ]
        rows = []
        for suite in ltp.get("suites") or []:
            rows.append([
                _safe_text(suite.get("suite"), "unknown"),
                _safe_text(suite.get("status"), "unknown"),
                _int(suite.get("passed")),
                _int(suite.get("failed")),
                _int(suite.get("skipped")),
                _int(suite.get("report_errors")),
                suite.get("return_code") if isinstance(suite.get("return_code"), int) else "-",
            ])
        lines += _table(
            ["Suite", "Status", "Passed", "Real failed", "Skipped", "Report errors", "Return code"],
            rows,
        )
        lines.append("")

    perf = aggregate.get("performance") if isinstance(aggregate.get("performance"), dict) else {}
    if perf:
        lines += ["### Performance", ""]
        lines += [
            "> [!NOTE]",
            "> Gate policy: **report only, non-blocking** for the full-chain result. "
            "Mark yellow/red vs baseline for human follow-up.",
            "",
            "- Status: **%s**" % _safe_text(perf.get("status"), "unknown").lower(),
            "- Gate mode: **%s**" % _safe_text(perf.get("gate_mode"), "report_only"),
            "",
        ]
        meta_rows, fio_rows = _perf_rows(perf, baseline or {})
        if meta_rows:
            lines += ["#### Metadata performance (this run)", ""]
            lines += _table([
                "ITEM", "VALUE", "AVG COST", "P50 ms", "P95 ms", "P99 ms", "MAX ms",
                "SAMPLES", "ERRORS", "Baseline VALUE", "VALUE delta", "Baseline P99 ms",
                "P99 delta", "Status",
            ], meta_rows)
            lines.append("")
        if fio_rows:
            lines += ["#### FIO read/write (this run)", ""]
            lines += _table([
                "ITEM", "SPEED GiB/s", "IOPS", "AVG COST", "P50 ms", "P95 ms", "P99 ms",
                "MAX ms", "SAMPLES", "ERRORS", "Baseline SPEED GiB/s", "SPEED delta",
                "Baseline P99 ms", "P99 delta", "Status",
            ], fio_rows)
            lines.append("")

    if not go:
        lines += ["## Failures and attribution", "", "### Failure analysis", ""]
        for profile in failed:
            analysis = _profile_analysis(profile)
            lines += ["#### " + _profile_label(profile), ""]
            lines += [
                "- Goal: %s" % analysis["goal"],
                "- Expected: %s" % analysis["expected"],
                "- Actual: %s" % analysis["actual"],
                "- Impact: %s" % analysis["impact"],
                "- Class: **%s**" % analysis["class"],
                "- Failure layer: **%s**" % analysis["layer"],
                "- Root-cause confidence: %s" % analysis["confidence"],
                "- Cleanup: **%s**" % _cleanup(profile).lower(),
                "- Next step: %s" % analysis["next"],
                "",
            ]
        lines += ["### Failed case summary", ""]
        if cases:
            rows = [[c["case"], c["suite"], c["status"], c["error"], c["group"]]
                    for c in cases[:MAX_CASES]]
            lines += _table(
                ["Case", "Suite / Package", "Status", "Key error", "Root group"], rows)
        else:
            lines.append("No individual failed cases were published.")
        lines += ["", "### Failed case reconciliation", ""]
        rec_rows = []
        for profile in failed:
            reported = 0
            for suite in profile.get("suites") or []:
                counts = suite.get("counts") if isinstance(suite.get("counts"), dict) else {}
                reported += _int(counts.get("failed"))
            source = len(profile.get("cases") or [])
            rec_rows.append([
                _profile_label(profile), reported, source,
                "%+d" % (source - reported), "Counts match" if source == reported else "Review required",
            ])
        lines += _table(
            ["Profile", "Reported failures", "Source failures", "Delta", "Notes"], rec_rows)
        lines += ["", "### Common root-cause groups", ""]
        coverage = "Attribution coverage: **%d/%d (%.1f%%)**." % (
            attributed, total_cases, (100.0 * attributed / total_cases) if total_cases else 100.0
        )
        lines += [coverage, ""]
        if groups:
            for group in groups:
                lines += ["#### " + _safe_text(group.get("id"), "g-unknown"), ""]
                lines += [
                    "- Profiles: %s" % _safe_text(", ".join(group.get("profiles") or []), "-"),
                    "- Hypothesis: %s" % _safe_text(group.get("hypothesis"), "not recorded"),
                    "- Recommendation: %s" % _safe_text(group.get("recommendation"), "not recorded"),
                    "- Unique logical failures: %d" % _int(group.get("unique_failures")),
                    "- Model class: **%s**; confidence: **%s**; Issue: **%s**" % (
                        _safe_text(group.get("class"), "unknown_failure"),
                        _safe_text(group.get("confidence"), "low"),
                        _safe_text(group.get("issue"), "needs_human")),
                    "- Verification: %s" % _safe_text(group.get("verification"), "not recorded"),
                ]
                for case in group.get("cases") or []:
                    lines.append("- %s" % _safe_text(case, "unnamed case"))
                lines.append("")
        elif cases:
            lines.append("No root-cause groups were published; every failed case remains unattributed.")
            lines.append("")
        else:
            lines.append("No failed cases.")
            lines.append("")
        lines += ["### All failed cases", ""]
        if cases:
            rows = [[c["case"], c["suite"], c["status"], c["error"], c["group"]]
                    for c in cases[:MAX_CASES]]
            lines += _table(
                ["Case", "Suite / Package", "Status", "Key error", "Root group"], rows)
        else:
            lines.append("No individual failed cases were published.")
        lines.append("")

    lines += ["## Follow-up", "", "### Defects and fixes", ""]
    if go:
        lines.append("No blocking defects were found in this run.")
    else:
        lines.append("Open a defect for each blocking profile or root-cause group, then rerun.")
    lines += ["", "### Risks", ""]
    if go:
        lines.append("Performance remains report only until a frozen baseline is adopted.")
    else:
        lines.append("A green subset does not override a full-chain NO-GO.")
        if missing:
            lines.append("Missing required profiles: %s." % ", ".join(
                _safe_text(item, "unknown") for item in missing))
    lines += ["", "### Next actions", ""]
    actions = []
    if go:
        actions.append(["P1", "test-owner", "Keep the full-chain matrix running", "Next window is green"])
    else:
        for profile in failed:
            actions.append([
                "P0",
                _safe_text((profile.get("analysis") or {}).get("owner_role"), "profile-owner"),
                "Attribute, fix and rerun the %s profile" % _profile_label(profile),
                "Profile passes",
            ])
        actions.append(["P0", "test-owner", "Rerun the full chain and update the report",
                        "All required profiles pass"])
    lines += _table(["Priority", "Role", "Action", "Done when"], actions)
    lines += ["", "## Publication note", "",
              "This public report contains only sanitized test outcomes. Private execution evidence remains internal.",
              ""]

    text = "\n".join(lines)
    meta = {
        "date": date,
        "slug": SLUG,
        "filename": "%s-%s.md" % (date, SLUG),
        "verdict": verdict,
        "bytes": len(text.encode("utf-8")),
    }
    return text, meta


def validate_document(text, expected_date=None):
    errors = []
    if len(text.encode("utf-8")) > MAX_BYTES:
        errors.append("report is too large")
    if not text.startswith("---\n"):
        return ["missing front matter"]
    parts = text.split("---", 2)
    if len(parts) != 3:
        return ["malformed front matter"]
    front = parts[1]
    body = parts[2]
    if "`" in text:
        errors.append("backticks in report")
    if CJK_RE.search(text):
        errors.append("CJK text in report")
    if H1_RE.search(body):
        errors.append("H1 in body")
    for pattern, label in FORBIDDEN:
        if pattern.search(text):
            errors.append("forbidden %s in report" % label)
    if "<" in text:
        errors.append("raw angle bracket in report")
    if body.count("> [!TIP]") + body.count("> [!CAUTION]") != 1:
        errors.append("expected exactly one GO/NO-GO alert")
    for heading in ("## Quality conclusion", "## Test results", "## Follow-up"):
        if heading not in body:
            errors.append("missing %s" % heading)
    if "## Publication note" not in body:
        errors.append("missing Publication note")
    if expected_date and not re.search(r"^date: %sT00:00:00Z$" % re.escape(expected_date), front, re.M):
        errors.append("date does not match front matter")
    if not errors:
        for line in body.splitlines():
            if line.startswith("|") and not line.startswith("| "):
                errors.append("malformed table row")
                break
    return errors


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("aggregate", help="full-chain aggregate JSON")
    parser.add_argument("--out", required=True, help="write the Markdown report here")
    parser.add_argument("--meta", help="write report metadata JSON here")
    parser.add_argument("--baseline", default=str(DEFAULT_BASELINE))
    args = parser.parse_args(argv)
    aggregate = _read_json(args.aggregate)
    baseline = _read_json(args.baseline)
    try:
        text, meta = render(aggregate, baseline)
    except ValueError as exc:
        print("full-chain report: %s" % exc, file=sys.stderr)
        return 2
    errors = validate_document(text, meta["date"])
    if errors:
        for error in errors:
            print("full-chain report: %s" % error, file=sys.stderr)
        return 2
    Path(args.out).write_text(text, encoding="utf-8")
    if args.meta:
        Path(args.meta).write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    print("%s (%s, %d bytes)" % (args.out, meta["verdict"], meta["bytes"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
