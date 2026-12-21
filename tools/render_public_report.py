#!/usr/bin/env python3
"""Render a public, sanitized container-lane report from run.json.

The output is the Markdown consumed by CurvineIO/test-reports. It must not
contain run ids, paths, hostnames, commits, image digests, timestamps, URLs,
CJK text, backticks, or a body H1. Only results that the public report policy
allows are projected from the private run directory.

Exit status reports whether a valid report was produced; a NO-GO report is a
successful render. Invalid input or a policy violation exits 2.
"""

import argparse
import datetime
import json
import os
import re
import sys

SLUG = "container-lane"
BASELINE_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "config", "container-perf-baseline.json")
EVENT_TYPE = "curvine-container-report"
MAX_BYTES = 50000
MAX_CASES = 50

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
WEIGHT_RE = re.compile(r"^-?\d{8}$")
SAFE_SUITE_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,31}:[a-z0-9][a-z0-9._-]{0,63}$")
SAFE_TOOL_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,31}$")
SAFE_CASE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,199}$")
SAFE_WORD_RE = re.compile(r"^[a-z][a-z_]{0,63}$")

DEPLOY_PHASES = ("preflight", "build", "artifact", "deploy", "readiness", "suite", "tests", "teardown")
DEPLOY_STATUS = {"passed": "PASS", "failed": "FAIL", "skipped": "SKIPPED"}
SUITE_STATUS = {"passed": "PASS", "failed": "FAIL", "skipped": "SKIPPED"}
# The overview is per module: every LTP suite, for example, folds into one row.
MODULE_LABELS = {"ltp": "LTP", "perf": "Performance", "chaos": "Chaos"}
SAFE_GROUP_RE = re.compile(r"^g-[a-z0-9][a-z0-9._-]{0,60}$")
NEXTEST_KNOWN_RISK_RE = re.compile(r"^\d+ nextest cases remain in the known-failure baseline$")
SAFE_ISSUE_RE = re.compile(r"^[A-Za-z0-9._-]{1,32}$")
# Public text whitelist for the evidence columns. Values are truncated first,
# then validated against this charset and the FORBIDDEN patterns; anything that
# still fails is dropped, never escaped.
SAFE_TEXT_RE = re.compile(r"^[A-Za-z0-9 .,:()_/-]+$")
# A sentence never needs a 7+ character hex blob: that shape is how a commit or a
# partial digest reaches the public report. Requiring at least one letter keeps a
# plain sample count such as 1000000 publishable.
HEX_BLOB_RE = re.compile(r"\b(?=[0-9a-f]{7,}\b)(?=[0-9a-f]*[a-f])[0-9a-f]{7,}\b")
ERROR_MAX = 80
TEXT_MAX = 80
RISK_MAX = 160
GROUP_CLASSES = ("pre_existing_failure", "harness_failure", "unknown_failure", "product_failure")
GROUP_LAYERS = ("build", "product", "config", "environment", "harness")
GROUP_CONFIDENCE = ("low", "medium", "high")

# Performance thresholds match lanes/profiles/perf_runner.py so both ends of the
# chain mark the same row yellow or red.
PERF_FAIL_VALUE = -20.0
PERF_DEGRADED_VALUE = -10.0
PERF_FAIL_P99 = 50.0
PERF_DEGRADED_P99 = 15.0
PERF_ITEM_RE = re.compile(r"^[A-Z][A-Za-z0-9 .-]{1,63}$")
PERF_UNITS = {"ops/s": "ops/s"}
PERF_GATE_MODES = ("report_only", "blocking")
PERF_STATUS = {"passed": "PASS", "degraded": "DEGRADED", "failed": "FAIL",
               "not_run": "NOT_RECORDED"}
CHAOS_STATUS = {"passed": "PASS", "failed": "FAIL", "invalid": "INVALID",
                "blocked": "BLOCKED", "aborted": "ABORTED"}
# The only headers allowed to carry a unit slash, mirroring the old report.
PERF_SLASH_HEADERS = {"Speed GiB/s", "Baseline Speed GiB/s"}

CJK_RE = re.compile(r"[\u3000-\u303f\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uff00-\uffef]")
H1_RE = re.compile(r"^# ", re.M)
FORBIDDEN = (
    # Any rooted segment, not a list of known roots: a mount under a name the
    # lane invents (/nvme1, /curvine) is still a path, and the writers only
    # reject a slash after whitespace.
    (re.compile(r"(?:^|[\s(\[])/(?!/)[A-Za-z0-9._-]+(?:/|\b)"), "absolute path"),
    (re.compile(r"~[/\\]"), "home path"),
    (re.compile(r"file://", re.I), "file URL"),
    (re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b"), "IPv4 address"),
    (re.compile(r"(?<![:A-Za-z0-9])::(?!:)"), "IPv6 address"),
    (re.compile(r"\bsha256:", re.I), "image digest"),
    (re.compile(r"\b[0-9a-f]{40}\b"), "commit hash"),
    (re.compile(r"\b[0-9a-f]{64}\b"), "digest hash"),
    (re.compile(r"\b\d{8}_\d{6}\b"), "run id"),
    (re.compile(r"[a-z][a-z0-9+.-]*://", re.I), "URL"),
    (re.compile(r"<[A-Za-z/!]"), "raw HTML"),
    (re.compile(r"\\\\"), "UNC path"),
)
# Checked against the body only: the front matter's midnight date is expected.
TIMESTAMP_RE = re.compile(
    r"\b\d{4}[-/]\d{2}[-/]\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?\b")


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


def report_date(started_at):
    parsed = _parse_time(started_at)
    if parsed is None:
        return None
    return parsed.strftime("%Y-%m-%d")


def find_run_json(root):
    root = os.path.abspath(root)
    if os.path.isfile(root):
        return root if os.path.basename(root) == "run.json" else None
    direct = os.path.join(root, "run.json")
    if os.path.isfile(direct):
        return direct
    candidates = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [name for name in dirnames if name not in ("work", "logs", "suites")]
        if "run.json" in filenames:
            candidates.append(os.path.join(dirpath, "run.json"))
    if not candidates:
        return None
    return max(candidates, key=os.path.getmtime)


def _inside(base, path):
    base = os.path.realpath(base)
    path = os.path.realpath(path)
    return path == base or path.startswith(base + os.sep)


def _int(value, default=0):
    if isinstance(value, bool) or not isinstance(value, int):
        return default
    return max(value, 0)


def _opt_int(counts, key):
    """Optional non-negative count, or None when it was not measured."""
    value = counts.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _duration(ms):
    if not isinstance(ms, (int, float)) or ms < 0:
        return "-"
    seconds = float(ms) / 1000.0
    if seconds < 60:
        return "%.1fs" % seconds
    minutes, seconds = divmod(seconds, 60)
    if minutes < 60:
        return "%dm%02.0fs" % (minutes, seconds)
    hours, minutes = divmod(minutes, 60)
    return "%dh%02.0fm" % (hours, minutes)


def _plural(count, singular, plural=None):
    return singular if count == 1 else (plural or singular + "s")


def _cell(value):
    text = "-" if value in (None, "") else str(value)
    return text.replace("|", "\\|").replace("\n", " ")


def _table(header, rows):
    lines = ["| " + " | ".join(header) + " |",
             "| " + " | ".join("---" for _ in header) + " |"]
    for row in rows:
        lines.append("| " + " | ".join(_cell(item) for item in row) + " |")
    return lines


def _num(value, digits=2):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "-"
    return str(int(value)) if digits == 0 else ("%.*f" % (digits, value))


def _pct(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "-"
    return "%+.1f%%" % value


def _delta(value, base):
    if isinstance(value, bool) or isinstance(base, bool):
        return None
    if not isinstance(value, (int, float)) or not isinstance(base, (int, float)) or not base:
        return None
    return (float(value) / float(base) - 1.0) * 100.0


def load_baseline(path=None):
    data = _read_json(path or BASELINE_PATH)
    return data if isinstance(data, dict) else {}


def _baseline_index(baseline, table):
    rows = {}
    for item in baseline.get(table) or []:
        if isinstance(item, dict) and isinstance(item.get("item"), str):
            rows[item["item"]] = item
    return rows


def _perf_status(value, p99, base):
    """Row verdict in the legacy vocabulary: pass, degraded, fail, unknown."""
    if not base:
        return "unknown"
    throughput = _delta(value, base.get("value") or base.get("speed_gib_s"))
    if throughput is None:
        return "unknown"
    if throughput <= PERF_FAIL_VALUE:
        status = "fail"
    elif throughput <= PERF_DEGRADED_VALUE:
        status = "degraded"
    else:
        status = "pass"
    p99_shift = _delta(p99, base.get("p99_ms"))
    if p99_shift is None:
        return status
    if p99_shift >= PERF_FAIL_P99:
        return "fail"
    if p99_shift >= PERF_DEGRADED_P99 and status == "pass":
        return "degraded"
    return status


def _perf_rows(perf, baseline, table):
    """Rows for one performance table, with baseline columns computed here."""
    speed = table == "fio"
    indexed = _baseline_index(baseline, table)
    header = (["Item", "Speed GiB/s", "IOPS", "Avg cost", "P50 ms", "P95 ms",
               "P99 ms", "Max ms", "Samples", "Errors", "Baseline Speed GiB/s",
               "Speed delta", "Baseline P99 ms", "P99 delta", "Status"]
              if speed else
              ["Item", "Value", "Unit", "Avg cost", "P50 ms", "P95 ms", "P99 ms",
               "Max ms", "Samples", "Errors", "Baseline value", "Value delta",
               "Baseline P99 ms", "P99 delta", "Status"])
    rows = []
    for entry in perf.get(table) or []:
        if not isinstance(entry, dict):
            continue
        item = entry.get("item")
        if not isinstance(item, str) or not PERF_ITEM_RE.match(item):
            continue
        measured = entry.get("speed_gib_s") if speed else entry.get("value")
        unit = "GiB/s" if speed else PERF_UNITS.get(entry.get("value_unit"), "")
        base = indexed.get(item) or {}
        base_measured = base.get("speed_gib_s") if speed else base.get("value")
        throughput_delta = _delta(measured, base_measured)
        p99 = entry.get("p99_ms")
        rows.append([
            item,
            _num(measured),
            _num(entry.get("iops")) if speed else (unit or "-"),
            _num(entry.get("avg_cost_ms")) + ("" if entry.get("avg_cost_ms") is None else " ms"),
            _num(entry.get("p50_ms")),
            _num(entry.get("p95_ms")),
            _num(p99),
            _num(entry.get("max_ms")),
            _num(entry.get("samples"), 0),
            _num(entry.get("errors"), 0),
            _num(base_measured),
            _pct(throughput_delta),
            _num(base.get("p99_ms")),
            _pct(_delta(p99, base.get("p99_ms"))),
            _perf_status(measured, p99, base),
        ])
    return header, rows


def _perf_verdicts(perf, baseline):
    """Row verdicts across both tables: below threshold, degraded, ungraded."""
    failed = degraded = ungraded = 0
    for table in ("metadata", "fio"):
        for row in _perf_rows(perf, baseline, table)[1]:
            if row[-1] == "fail":
                failed += 1
            elif row[-1] == "degraded":
                degraded += 1
            elif row[-1] == "unknown":
                ungraded += 1
    return failed, degraded, ungraded


def _perf_row_count(perf):
    return sum(len(_perf_rows(perf, {}, table)[1]) for table in ("metadata", "fio"))


def _performance_section(perf, baseline):
    gate_mode = perf.get("gate_mode") if perf.get("gate_mode") in PERF_GATE_MODES else "report_only"
    lines = [
        "### Performance", "",
        "> [!NOTE]",
        "> Gate policy: **%s** for the container lane result. Rows are marked for "
        "human follow-up." % ("report only, non-blocking" if gate_mode == "report_only"
                              else "blocking, a failed row is a NO-GO"),
        "",
        "- Status: **%s**" % PERF_STATUS.get(perf.get("status"), "NOT_RECORDED"),
        "- Gate mode: **%s**" % gate_mode,
    ]
    context = perf.get("context") if isinstance(perf.get("context"), dict) else {}
    conditions = []
    for key in ("threads", "small_file_count", "duration_seconds"):
        value = context.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            conditions.append("%s **%d**" % (key.replace("_", " "), value))
    for key in ("mount", "fs_type"):
        value = context.get(key)
        if isinstance(value, str) and SAFE_TOOL_RE.match(value):
            conditions.append("%s **%s**" % (key.replace("_", " "), value))
    if conditions:
        lines.append("- Conditions: %s" % ", ".join(conditions))
    collected = baseline.get("collected_at")
    if isinstance(collected, str) and DATE_RE.match(collected):
        lines.append("- Baseline: frozen **%s**; compare only when conditions match."
                     % collected)
    else:
        lines.append("- Baseline: none frozen yet; rows carry no verdict.")
    for table in ("metadata", "fio"):
        header, rows = _perf_rows(perf, baseline, table)
        if not rows:
            continue
        lines += ["", "#### %s" % ("FIO read and write" if table == "fio"
                                   else "Metadata operations"), ""]
        lines += _table(header, rows)
    if lines[-1]:
        lines.append("")
    return lines


def _unique(values):
    seen = set()
    items = []
    for value in values:
        if value and value not in seen:
            seen.add(value)
            items.append(value)
    return items


def _safe_cases(values):
    cases = []
    for value in values or []:
        if isinstance(value, str) and SAFE_CASE_RE.match(value):
            cases.append(value)
    return cases


def _safe_text(value, limit):
    """A publishable free-text fragment, or None when it cannot be published."""
    if not isinstance(value, str):
        return None
    text = " ".join(value.split()).strip()
    if len(text) > limit:
        text = text[:limit].rstrip(" ,.;:-")
    if not text or not SAFE_TEXT_RE.match(text):
        return None
    if HEX_BLOB_RE.search(text) or TIMESTAMP_RE.search(text):
        return None
    for pattern, _ in FORBIDDEN:
        if pattern.search(text):
            return None
    return text


def _case_records(entry):
    """Sanitized per-case detail for the failed-case summary."""
    records = []
    seen = set()
    for case in entry.get("failed_cases") or []:
        if not isinstance(case, dict):
            continue
        name = case.get("case")
        if not isinstance(name, str) or not SAFE_CASE_RE.match(name):
            continue
        group = case.get("group")
        group = group if isinstance(group, str) and SAFE_GROUP_RE.match(group) else None
        status = case.get("status")
        if not isinstance(status, str) or not re.match(r"^[A-Z][A-Za-z_]{1,15}$", status):
            status = "FAILED"
        suite = _safe_text(case.get("suite"), 64)
        key = (name, group, suite)
        if key in seen:
            continue
        seen.add(key)
        records.append({
            "case": name,
            "suite": suite,
            "status": status,
            "error": _safe_text(case.get("error"), ERROR_MAX),
            "group": group,
        })
    return records


def _failure_groups(run):
    groups = []
    seen = set()
    for entry in run.get("failure_groups") or []:
        if not isinstance(entry, dict):
            continue
        gid = entry.get("id")
        if not isinstance(gid, str) or not SAFE_GROUP_RE.match(gid) or gid in seen:
            continue
        seen.add(gid)
        issue = entry.get("issue")
        groups.append({
            "id": gid,
            "class": entry.get("class") if entry.get("class") in GROUP_CLASSES else None,
            "layer": entry.get("layer") if entry.get("layer") in GROUP_LAYERS else None,
            "confidence": entry.get("confidence") if entry.get("confidence") in GROUP_CONFIDENCE else None,
            "hypothesis": _safe_text(entry.get("hypothesis"), TEXT_MAX),
            "recommendation": _safe_text(entry.get("recommendation"), TEXT_MAX),
            "issue": issue if isinstance(issue, str) and SAFE_ISSUE_RE.match(issue) else None,
            "cases": _unique(_safe_cases(entry.get("cases"))),
        })
    return groups


def _risks(run):
    risks = []
    for value in run.get("risks") or []:
        text = _safe_text(value, RISK_MAX)
        if text and text not in risks:
            risks.append(text)
    return risks[:8]


def _suite_details(run, run_dir):
    details = []
    for entry in run.get("suites") or []:
        if not isinstance(entry, dict):
            continue
        tool = entry.get("tool")
        suite = entry.get("suite")
        if not isinstance(tool, str) or not SAFE_TOOL_RE.match(tool):
            tool = "unknown"
        if not isinstance(suite, str) or not SAFE_SUITE_RE.match(suite):
            suite = "unknown:unknown"
        result = {}
        known = None
        new = None
        failed_cases = []
        known_cases = []
        new_cases = []
        stale_cases = []
        return_code = None
        rel = entry.get("json_path")
        base_dir = entry["run_dir"] if isinstance(entry.get("run_dir"), str) and os.path.isabs(entry["run_dir"]) else run_dir
        if isinstance(rel, str) and not os.path.isabs(rel):
            result_path = os.path.join(base_dir, rel)
            if _inside(base_dir, result_path) and os.path.isfile(result_path):
                result = _read_json(result_path)
                sibling = os.path.join(os.path.dirname(result_path), "known_failures.json")
                if os.path.isfile(sibling):
                    classified = _read_json(sibling)
                    known = _int(classified.get("known"), None)
                    new = _int(classified.get("new"), None)
                elif isinstance(result.get("known_failures"), dict):
                    # xfstests records its classification inside result.json instead
                    # of a sibling file; the suite status stays passed when every
                    # failure is known, so the counts must be read from here.
                    classified = result["known_failures"]
                    known_list = classified.get("known_cases")
                    new_list = classified.get("new_cases")
                    known = len(known_list) if isinstance(known_list, list) else 0
                    new = len(new_list) if isinstance(new_list, list) else 0
                else:
                    classified = None
                if classified is not None:
                    known_cases = _safe_cases(classified.get("known_cases"))
                    new_cases = _safe_cases(classified.get("new_cases"))
                    stale_cases = _safe_cases(classified.get("stale_entries"))
                failed_cases = _safe_cases(
                    case.get("name")
                    for case in result.get("test_cases") or []
                    if isinstance(case, dict) and case.get("status") == "FAILED"
                )
                value = result.get("return_code", result.get("exit_code"))
                if isinstance(value, int) and not isinstance(value, bool):
                    return_code = value
        counts = entry.get("counts") or {}
        failed = _int(counts.get("failed"))
        suite_status = SUITE_STATUS.get(entry.get("status"), "FAIL")
        if failed:
            # A suite that reports failures is not a passing row, even when the
            # lane accepted them as known; the Known/New columns say why.
            suite_status = "FAIL"
        details.append({
            "tool": tool,
            "suite": suite,
            "status": suite_status,
            "total": _int(counts.get("total")),
            "passed": _int(counts.get("passed")),
            "failed": failed,
            "real_failed": _opt_int(counts, "real_failed"),
            "report_errors": _opt_int(counts, "report_errors"),
            "source_failed": _opt_int(counts, "source_failed"),
            "skipped": _int(counts.get("skipped")),
            "duration_ms": entry.get("duration_ms"),
            "known": known,
            "new": new,
            "failed_cases": failed_cases,
            "known_cases": known_cases,
            "new_cases": new_cases,
            "stale_cases": stale_cases,
            "case_records": _case_records(entry),
            "return_code": return_code,
        })
    return details


def compute_verdict(run, details):
    status = run.get("status")
    attribution = run.get("failure_attribution")
    cleanup = run.get("cleanup") or {}
    cleanup_ok = (_int(cleanup.get("processes_left")) == 0 and
                  _int(cleanup.get("mounts_left")) == 0)
    classified = [item for item in details if item["new"] is not None]
    known_total = sum(item["known"] or 0 for item in classified)
    new_total = sum(item["new"] or 0 for item in classified)
    failed_total = sum(item["failed"] for item in details)
    # Suites without a classification report failures that are neither known nor
    # new; they must not be folded into the "all pre-existing" statement.
    unclassified_total = max(failed_total - known_total - new_total, 0)

    if status in ("build_failed", "deploy_failed", "aborted", "timeout", "harness_error"):
        return "NO-GO", new_total, known_total
    if isinstance(attribution, dict) and attribution:
        return "NO-GO", new_total, known_total
    if not cleanup_ok:
        return "NO-GO", new_total, known_total
    if any((item["status"] == "FAIL" or item["failed"] > 0) and
           (item["new"] is None or (item["known"] or 0) == 0) for item in details):
        return "NO-GO", new_total, known_total
    if known_total:
        # A known failure is still a failure: the release decision stays NO-GO
        # even when every failed case is pre-existing in the baseline.
        return "NO-GO", new_total, known_total
    raw_chaos = run.get("chaos")
    has_chaos = bool(raw_chaos) if isinstance(raw_chaos, (dict, list)) else False
    if status == "passed" and (details or has_chaos):
        return "GO", new_total, known_total
    return "NO-GO", new_total, known_total


def _gate_row(name, criterion, actual, ok):
    return [name, criterion, actual, "PASS" if ok else "FAIL"]


def _case_section(title, cases, count=None, missing=None):
    lines = ["### " + title, ""]
    if cases:
        shown = cases[:MAX_CASES]
        for case in shown:
            lines.append("- " + case)
        remaining = (count if isinstance(count, int) else len(cases)) - len(shown)
        if remaining > 0:
            lines.append("- and **%d** more" % remaining)
    elif isinstance(count, int) and count > 0:
        lines.append("**%d** %s recorded; case names are unavailable."
                     % (count, _plural(count, "failure")))
    elif missing:
        lines.append(missing)
    else:
        lines.append("None.")
    lines.append("")
    return lines


def _case_table(rows, include_suite):
    columns = ["Case"] + (["Suite"] if include_suite else []) + ["Baseline", "Key error"]
    table_rows = []
    for row in rows[:MAX_CASES]:
        cells = [row["case"]]
        if include_suite:
            cells.append(row["suite"] or "-")
        cells += [row["classification"], row["error"] or "-"]
        table_rows.append(cells)
    lines = _table(columns, table_rows)
    if len(rows) > MAX_CASES:
        lines += ["", "**%d** more failed cases are not shown." % (len(rows) - MAX_CASES)]
    return lines


def _case_count_text(rows):
    counts = {"new": 0, "known": 0, "unclassified": 0}
    for row in rows:
        counts[row["classification"]] += 1
    parts = ["%d %s" % (counts[key], key) for key in ("new", "known", "unclassified")
             if counts[key]]
    text = "%d failed %s" % (len(rows), _plural(len(rows), "case"))
    if parts:
        text += " (" + ", ".join(parts) + ")"
    return text


def _module_rows(profiles):
    """Fold profile rows into one row per module, preserving first-seen order."""
    order = []
    rows = {}
    for item in profiles:
        name = item.get("name") or "unknown"
        key = name.split(":", 1)[0] if ":" in name else name
        label = MODULE_LABELS.get(key, key)
        row = rows.get(label)
        if row is None:
            row = {"name": label, "profiles": 0, "preflight": None,
                   "result": "PASS", "duration_ms": 0, "class": "passed",
                   "cleanup": "PASSED"}
            rows[label] = row
            order.append(label)
        row["profiles"] += 1
        row["duration_ms"] += int(item.get("duration_ms") or 0)
        preflight = item.get("preflight")
        if preflight == "FAIL":
            row["preflight"] = "FAIL"
        elif preflight == "PASS" and row["preflight"] != "FAIL":
            row["preflight"] = "PASS"
        if item.get("result") == "FAIL":
            row["result"] = "FAIL"
            if row["class"] == "passed":
                row["class"] = item.get("class") or "failed"
        if item.get("cleanup") == "FAILED":
            row["cleanup"] = "FAILED"
    result = []
    for label in order:
        row = rows[label]
        row["preflight"] = row["preflight"] or "NOT_RECORDED"
        result.append(row)
    return result


def _chaos_blocks(run):
    raw = run.get("chaos")
    if isinstance(raw, dict):
        raw = [raw]
    if not isinstance(raw, list):
        return []
    return [block for block in raw if isinstance(block, dict)]


def _chaos_section(blocks):
    lines = [
        "### Chaos", "",
        "> [!NOTE]",
        "> Gate policy: **report only, non-blocking** in phase 1. Scenario verdicts "
        "are separate evidence and never change the release decision.",
        "",
    ]
    counts = {}
    rows = []
    details = []
    for block in blocks:
        scenario = block.get("scenario") if isinstance(block.get("scenario"), str) else ""
        if not SAFE_TOOL_RE.match(scenario):
            continue
        status = block.get("status")
        if not isinstance(status, str) or status not in CHAOS_STATUS:
            status = "unknown"
        counts[status] = counts.get(status, 0) + 1
        category = block.get("fault_class")
        category = category if isinstance(category, str) and SAFE_WORD_RE.match(category) else "-"
        reason = block.get("reason")
        reason = reason if isinstance(reason, str) and SAFE_WORD_RE.match(reason) else "-"
        checks = block.get("checks") if isinstance(block.get("checks"), dict) else {}
        total = _int(checks.get("total"))
        failed = _int(checks.get("failed"))
        failed_names = []
        for name in checks.get("failed_names") or []:
            if isinstance(name, str) and SAFE_WORD_RE.match(name) and name not in failed_names:
                failed_names.append(name)
        hit_tokens = []
        for token in block.get("fault_hit_evidence") or []:
            if isinstance(token, str) and re.match(r"^[a-z_]+(=([a-z0-9_.-]{1,48}))?$", token):
                if token not in hit_tokens:
                    hit_tokens.append(token)
        fault_hit = "YES" if block.get("fault_hit") is True and hit_tokens else "NO"
        cleanup_ok = block.get("cleanup_ok") is True
        interference = []
        for item in block.get("interference") or []:
            if not isinstance(item, dict):
                continue
            kind = item.get("kind")
            severity = item.get("severity")
            if isinstance(kind, str) and SAFE_WORD_RE.match(kind) and severity in ("warning", "critical"):
                interference.append("%s (%s)" % (kind, severity))
        rows.append([
            scenario,
            category,
            CHAOS_STATUS.get(status, "UNKNOWN"),
            reason,
            fault_hit,
            "%d/%d" % (failed, total),
            "PASSED" if cleanup_ok else "FAILED",
            str(len(interference)) if interference else "none",
            _duration(block.get("duration_ms")),
        ])
        if failed or status != "passed":
            note = "%s: status **%s**" % (scenario, CHAOS_STATUS.get(status, "UNKNOWN"))
            if reason != "-":
                note += ", reason **%s**" % reason
            if failed_names:
                note += ", failed checks %s" % ", ".join(failed_names[:8])
            if not fault_hit and status == "failed":
                note += ", fault was not confirmed hit"
            details.append("- " + note)
    if not rows:
        return []
    summary = ["**%d** passed" % counts.get("passed", 0),
               "**%d** failed" % counts.get("failed", 0)]
    for key in ("invalid", "blocked", "aborted"):
        if counts.get(key):
            summary.append("**%d** %s" % (counts[key], key))
    lines.append("- Scenarios recorded: **%d** (%s)" % (len(rows), ", ".join(summary)))
    lines.append("")
    lines += _table(
        ["Scenario", "Fault class", "Status", "Reason", "Fault hit", "Failed checks",
         "Cleanup", "Interference", "Duration"],
        rows,
    )
    if details:
        lines += ["", "#### Scenario notes", ""] + details
    lines.append("")
    return lines


def render(run, run_dir, profiles=None, baseline=None):
    date = report_date(run.get("started_at"))
    if not date:
        raise ValueError("run.json has no parseable started_at")
    baseline = baseline if isinstance(baseline, dict) else {}
    details = _suite_details(run, run_dir)
    verdict, new_total, known_total = compute_verdict(run, details)
    go = verdict == "GO"
    failed_total = sum(item["failed"] for item in details)
    unclassified_total = max(failed_total - known_total - new_total, 0)
    status = run.get("status")
    cleanup = run.get("cleanup") or {}
    processes_left = _int(cleanup.get("processes_left"))
    mounts_left = _int(cleanup.get("mounts_left"))
    attribution = run.get("failure_attribution")
    attribution = attribution if isinstance(attribution, dict) else {}
    perf = run.get("performance")
    perf = perf if isinstance(perf, dict) else None
    chaos_blocks = _chaos_blocks(run)
    perf_blocking = bool(perf) and perf.get("gate_mode") == "blocking"
    perf_failed, perf_degraded, perf_ungraded = _perf_verdicts(perf, baseline) if perf else (0, 0, 0)
    groups = _failure_groups(run)
    group_ids = {group["id"] for group in groups}
    records = []
    seen_records = set()
    new_names = set()
    known_names = set()
    case_suites = {}
    for item in details:
        classified = item["known"] is not None or item["new"] is not None
        if classified:
            for name in item["new_cases"]:
                new_names.add(name)
                case_suites.setdefault(name, item["suite"])
            for name in item["known_cases"]:
                known_names.add(name)
                case_suites.setdefault(name, item["suite"])
        known_set = set(item["known_cases"])
        new_set = set(item["new_cases"])
        for record in item["case_records"]:
            row = dict(record)
            # A case record without its own package falls back to the suite it
            # came from; a group id that no failure_groups entry declares is not
            # an attribution, so it is dropped and the case reads as unclassified.
            row["suite"] = row["suite"] or item["suite"]
            if row["group"] not in group_ids:
                row["group"] = None
            if classified and row["case"] in known_set:
                row["classification"] = "known"
            elif classified and row["case"] in new_set:
                row["classification"] = "new"
            else:
                row["classification"] = "unclassified"
            key = (row["case"], row["group"], row["suite"])
            if key in seen_records:
                continue
            seen_records.add(key)
            records.append(row)
    if groups:
        # Grouped reports own the full case listing: classified cases without a
        # per-case record still get a row, and a group whose cases were captured
        # only in its declaration still renders its table.
        record_names = {row["case"] for row in records}
        case_group = {}
        for group in groups:
            for name in group["cases"]:
                case_group.setdefault(name, group["id"])
        for name in sorted(new_names | known_names):
            if name in record_names:
                continue
            records.append({
                "case": name,
                "suite": case_suites.get(name),
                "status": "FAILED",
                "error": None,
                "group": case_group.get(name),
                "classification": "known" if name in known_names else "new",
            })
            record_names.add(name)
        for group in groups:
            existing = {row["case"] for row in records if row["group"] == group["id"]}
            for name in group["cases"]:
                if name in existing or name in record_names:
                    continue
                classification = ("known" if name in known_names
                                  else "new" if name in new_names else "unclassified")
                records.append({
                    "case": name,
                    "suite": case_suites.get(name),
                    "status": "FAILED",
                    "error": None,
                    "group": group["id"],
                    "classification": classification,
                })
                existing.add(name)
                record_names.add(name)

    suite_total = len(details)
    suite_passed = sum(1 for item in details if item["status"] == "PASS")
    suite_skipped = sum(1 for item in details if item["status"] == "SKIPPED")

    profile_total = len(profiles or [])
    modules = _module_rows(profiles or [])
    module_total = len(modules)
    modules_passed = sum(1 for item in modules if item["result"] == "PASS")
    modules_failed = module_total - modules_passed
    if modules and modules_failed and go:
        # A module that never reached passed or known_failures is a night-level
        # regression even when its suites report no new case names.
        verdict, go = "NO-GO", False
    perf_blocked = False
    if perf_blocking and perf_failed and go:
        # Only a blocking gate lets a slow row change the release decision; in
        # report_only mode the numbers are printed and nothing more.
        verdict, go, perf_blocked = "NO-GO", False, True

    if profiles:
        headline = ("Container lane **%s**; ran **%d** profiles in **%d** %s, "
                    "**%d** of **%d** %s passed."
                    % ("PASSED" if go else "FAILED", profile_total, module_total,
                       _plural(module_total, "module"), modules_passed, module_total,
                       _plural(module_total, "module")))
        if known_total and not new_total and not unclassified_total:
            headline += (" All **%d** %s are pre-existing known-baseline failures; "
                         "no new regressions were found."
                         % (known_total, _plural(known_total, "failure")))
        elif known_total and not new_total:
            headline += (" **%d** of the **%d** failures are pre-existing in the "
                         "baseline; **%d** are unclassified."
                         % (known_total, failed_total, unclassified_total))
    elif go:
        headline = "Container lane **PASSED**; no failures were reported."
    elif status == "build_failed":
        headline = "Container lane **FAILED** during the build; deploy and suites did not run."
    elif status in ("deploy_failed", "aborted"):
        headline = "Container lane **FAILED** before the suites completed."
    elif perf_blocked:
        headline = ("Container lane **FAILED**; the suites ran clean but **%d** measured "
                    "%s fell below the frozen baseline."
                    % (perf_failed, _plural(perf_failed, "row")))
    elif known_total and not new_total and not unclassified_total:
        headline = ("Container lane **FAILED**; **%d** known %s, all pre-existing in the "
                    "baseline; no new regressions were found."
                    % (known_total, _plural(known_total, "failure")))
    elif known_total and not new_total:
        headline = ("Container lane **FAILED**; **%d** %s reported, **%d** pre-existing "
                    "in the baseline and **%d** unclassified."
                    % (failed_total, _plural(failed_total, "failure"), known_total,
                       unclassified_total))
    else:
        parts = []
        if new_total:
            parts.append("**%d** new %s"
                         % (new_total, _plural(new_total, "failure")))
        if unclassified_total:
            parts.append("**%d** unclassified %s"
                         % (unclassified_total, _plural(unclassified_total, "failure")))
        headline = ("Container lane **FAILED**; %s detected." % " and ".join(parts)
                    if parts else "Container lane **FAILED**; the suites did not pass.")

    build_ok = status != "build_failed"
    build_actual = "failed" if status == "build_failed" else (
        "completed" if run.get("build") or run.get("suites") else "not recorded")
    suite_ok = suite_total > 0 and known_total == 0 and all(
        item["status"] in ("PASS", "SKIPPED") and item["failed"] == 0
        for item in details)
    cleanup_ok = processes_left == 0 and mounts_left == 0

    # Any failure blocks the release, so the gate is the failure count itself;
    # the known/new split is the breakdown, not a separate pass/fail condition.
    if failed_total:
        fail_actual = "%d failed: %d new, %d known" % (
            failed_total, new_total, known_total)
        if unclassified_total:
            fail_actual += ", %d unclassified" % unclassified_total
    else:
        fail_actual = "0 failed"
    quality_rows = [
        _gate_row("Modules" if profiles else "Container lane",
                  "Every module and every suite passed"
                  if profiles else
                  "Deploy completed and every suite passed",
                  "%d/%d modules passed" % (modules_passed, module_total)
                  if profiles else
                  "%d/%d suites passed, %d skipped"
                  % (suite_passed, suite_total, suite_skipped),
                  modules_failed == 0 if profiles else suite_ok),
        _gate_row("Failures",
                  "No failed cases, known or new",
                  fail_actual,
                  failed_total == 0),
        _gate_row("Build",
                  "Scoped build produced a usable dist",
                  build_actual,
                  build_ok),
        _gate_row("Resource cleanup",
                  "No leftover processes or mounts",
                  "%d processes / %d mounts" % (processes_left, mounts_left),
                  cleanup_ok),
    ]
    if groups or records:
        attributed = sum(1 for record in records if record["group"])
        actual = "%d/%d failed case records attributed; %d root-cause %s" % (
            attributed, len(records), len(groups), _plural(len(groups), "group"))
        if not records:
            actual = "%d root-cause %s; no case records" % (
                len(groups), _plural(len(groups), "group"))
        # Failures whose suite records no case (xfstests keeps only the count)
        # are listed with the known failures but cannot carry a group here.
        uncovered = max(failed_total - len(records), 0)
        if uncovered > 0:
            actual += "; %d %s without a case record" % (
                uncovered, _plural(uncovered, "failure"))
        quality_rows.append(_gate_row(
            "Failure attribution",
            "Every failed case record is assigned to a root-cause group",
            actual, attributed == len(records)))
    if perf:
        measured = _perf_row_count(perf)
        if measured and perf_ungraded == measured:
            perf_actual = "%d measured %s; no frozen baseline yet" % (
                measured, _plural(measured, "row"))
        else:
            perf_actual = ("%d measured %s; %d degraded, %d below the baseline threshold"
                           % (measured, _plural(measured, "row"),
                              perf_degraded, perf_failed))
            if perf_ungraded:
                perf_actual += ", %d ungraded" % perf_ungraded
        quality_rows.append(_gate_row(
            "Performance",
            "Every measured row stays within the frozen baseline" if perf_blocking
            else "Report only; the numbers never block a release",
            perf_actual,
            not (perf_blocking and perf_failed)))
    if chaos_blocks:
        passed_blocks = sum(1 for block in chaos_blocks if block.get("status") == "passed")
        failed_blocks = sum(1 for block in chaos_blocks if block.get("status") == "failed")
        other_blocks = len(chaos_blocks) - passed_blocks - failed_blocks
        chaos_actual = "%d scenarios; %d passed, %d failed" % (
            len(chaos_blocks), passed_blocks, failed_blocks)
        if other_blocks:
            chaos_actual += ", %d not completed" % other_blocks
        quality_rows.append(_gate_row(
            "Chaos",
            "Report only; scenario verdicts never block a release",
            chaos_actual,
            True))

    if profiles and go:
        conclusion = ("All **%d** %s passed with no failures."
                      % (module_total, _plural(module_total, "module")))
    elif go:
        conclusion = "The container lane passed with no failures."
    elif status == "build_failed":
        conclusion = ("The build failed, so deploy and suites were not attempted. "
                      "Fix the build before the next release decision.")
    elif isinstance(attribution, dict) and attribution:
        phase = attribution.get("phase")
        phase = phase if phase in DEPLOY_PHASES else "unknown"
        conclusion = ("The lane failed in the **%s** phase. Review the failed phase "
                      "before the next release decision." % phase)
    elif perf_blocked:
        conclusion = ("The suites ran clean, but **%d** measured %s fell below the frozen "
                      "baseline. Review the benchmark before the next release decision."
                      % (perf_failed, _plural(perf_failed, "row")))
    elif known_total and not new_total and not unclassified_total:
        conclusion = ("The release decision is NO-GO because **%d** known-baseline %s were "
                      "reported. They are pre-existing and no new regressions were found."
                      % (known_total, _plural(known_total, "failure")))
        if profiles and modules_failed:
            conclusion += (" **%d** of **%d** %s did not pass."
                           % (modules_failed, module_total,
                              _plural(module_total, "module")))
        conclusion += " Clear them before the next GO decision."
    elif profiles:
        conclusion = ("**%d** of **%d** %s did not pass. Resolve them before the "
                      "next release decision."
                      % (modules_failed, module_total, _plural(module_total, "module")))
    else:
        conclusion = ("The container lane did not pass. Review the failed suites and "
                      "new failures before the next release decision.")
        if perf_blocking and perf_failed:
            conclusion += " **%d** measured %s fell below the baseline threshold." % (
                perf_failed, _plural(perf_failed, "row"))

    lines = [
        "---",
        'title: "Curvine container lane daily test report - %s"' % date,
        'linkTitle: "%s container-lane"' % date,
        "date: %sT00:00:00Z" % date,
        "weight: -%s" % date.replace("-", ""),
        "tags: [container-lane, daily, %s]" % ("go" if go else "no-go"),
        "---",
        "",
        "## Quality conclusion",
        "",
        "### Executive summary",
        "",
        "> [%s]" % ("!TIP" if go else "!CAUTION"),
        "> Release decision: **%s**. %s" % (verdict, headline),
        "",
        "### Quality gates",
        "",
    ]
    lines += _table(["Gate", "Criterion", "Actual", "Verdict"], quality_rows)
    lines += ["", "### Conclusion", "", conclusion, "", "## Test results", ""]

    if profiles:
        lines += ["### Module summary", ""]
        lines += _table(
            ["Module", "Profiles", "Preflight", "Result", "Duration", "Class", "Cleanup"],
            [[item["name"], item["profiles"], item["preflight"], item["result"],
              _duration(item["duration_ms"]), item["class"], item["cleanup"]]
             for item in modules],
        )
        lines.append("")

    if details:
        lines += ["### Suite summary", ""]
        rows = []
        for item in details:
            rows.append([
                item["suite"],
                item["status"],
                item["total"],
                item["passed"],
                item["failed"],
                item["skipped"],
                "-" if item["known"] is None else item["known"],
                "-" if item["new"] is None else item["new"],
                _duration(item["duration_ms"]),
            ])
        lines += _table(
            ["Suite", "Result", "Total", "Passed", "Failed", "Skipped",
             "Known", "New", "Duration"],
            rows,
        )
        lines.append("")
    else:
        lines += ["### Suite summary", "", "No suites ran.", ""]

    ltp_items = [item for item in details if item["tool"] == "ltp"]
    if ltp_items:
        statuses = {item["status"] for item in ltp_items}
        overall = ("FAIL" if "FAIL" in statuses
                   else "SKIPPED" if statuses == {"SKIPPED"} else "PASS")
        passed = sum(item["passed"] for item in ltp_items)
        real_failed = sum(item["real_failed"]
                          if item["real_failed"] is not None else item["failed"]
                          for item in ltp_items)
        skipped = sum(item["skipped"] for item in ltp_items)
        report_errors = sum(item["report_errors"] or 0 for item in ltp_items)
        bullets = [
            "### LTP", "",
            "- Status: **%s**" % overall,
            "- Suites completed: **%d**" % len(ltp_items),
        ]
        expected = run.get("suites_expected")
        if isinstance(expected, list):
            # One suite can run under two profiles, so remaining counts the
            # planned suites that produced no row rather than the rows themselves.
            done = {item["suite"] for item in ltp_items}
            remaining = sum(1 for name in expected if name not in done)
            bullets.append("- Suites remaining: **%d**" % max(remaining, 0))
        bullets.append("- Stats: **%d** passed / **%d** real failed / **%d** skipped / "
                       "**%d** report-consistency errors"
                       % (passed, real_failed, skipped, report_errors))
        lines += bullets + [""]
        # The same suite can run under several profiles in one night; the table
        # needs one distinguishable row per run, as the profile table does.
        seen = {}
        rows = []
        for item in ltp_items:
            label = item["suite"].split(":", 1)[1]
            seen[label] = seen.get(label, 0) + 1
            if seen[label] > 1:
                label = "%s-%d" % (label, seen[label])
            rows.append([
                label,
                item["status"],
                item["passed"],
                item["real_failed"] if item["real_failed"] is not None else item["failed"],
                item["skipped"],
                item["report_errors"],
                item["return_code"],
            ])
        lines += _table(
            ["Suite", "Status", "Passed", "Real failed", "Skipped", "Report errors",
             "Return code"],
            rows,
        )
        lines.append("")

    if chaos_blocks:
        lines += _chaos_section(chaos_blocks)
        if lines and lines[-1]:
            lines.append("")

    if perf:
        lines += _performance_section(perf, baseline)
        if lines[-1]:
            lines.append("")

    deploy = []
    for stage in run.get("deploy") or []:
        if not isinstance(stage, dict):
            continue
        name = stage.get("name")
        if name not in DEPLOY_PHASES:
            continue
        deploy.append([
            name,
            DEPLOY_STATUS.get(stage.get("status"), "FAIL"),
            _duration(stage.get("duration_ms")),
        ])
    if deploy and not profiles:
        lines += ["### Deploy", ""]
        lines += _table(["Phase", "Status", "Duration"], deploy)
        lines.append("")

    failed_or_known = bool(new_total or known_total or attribution or groups or records
                           or not go)
    if failed_or_known:
        lines += ["## Failures and attribution", ""]
        # A known-only suite has an empty new_cases list, not a missing one: only a
        # suite with no classification file falls back to the raw failures, or the
        # known cases would be published as regressions.
        new_cases = _unique(
            case for item in details
            for case in (item["new_cases"]
                         if item["known"] is not None or item["new"] is not None
                         else item["failed_cases"]))
        known_cases = _unique(case for item in details for case in item["known_cases"])
        if groups:
            lines += ["### Failure analysis", ""]
            record_counts = {"new": 0, "known": 0, "unclassified": 0}
            for record in records:
                record_counts[record["classification"]] += 1
            breakdown = ["%d %s" % (record_counts[key], key)
                         for key in ("new", "known", "unclassified")
                         if record_counts[key]]
            summary = ("Failed cases are grouped by root cause: **%d** root-cause %s, "
                       "**%d** failed case %s"
                       % (len(groups), _plural(len(groups), "group"),
                          len(records), _plural(len(records), "record")))
            if breakdown:
                summary += " (" + ", ".join(breakdown) + ")"
            lines += [summary + ". Cases are listed under their group below.", ""]
            for group in groups:
                case_rows = [record for record in records
                             if record["group"] == group["id"]]
                block = ["#### %s: %s"
                         % (group["id"], _case_count_text(case_rows)), ""]
                bullets = []
                meta = []
                if group["class"]:
                    meta.append("Class: **%s**" % group["class"])
                if group["layer"]:
                    meta.append("layer: **%s**" % group["layer"])
                if group["confidence"]:
                    meta.append("confidence: **%s**" % group["confidence"])
                if group["issue"]:
                    meta.append("issue: **%s**" % group["issue"])
                if meta:
                    bullets.append("- " + "; ".join(meta))
                if group["hypothesis"]:
                    bullets.append("- Root cause: " + group["hypothesis"])
                if group["recommendation"]:
                    bullets.append("- Recommendation: " + group["recommendation"])
                suites = _unique(row["suite"] for row in case_rows)
                if len(suites) == 1:
                    bullets.append("- Suite: **%s**" % suites[0])
                if bullets:
                    block += bullets + [""]
                if case_rows:
                    block += _case_table(case_rows, include_suite=len(suites) > 1)
                else:
                    block.append("No failed case records were captured for this group.")
                block.append("")
                lines += block
            unattributed = [record for record in records if not record["group"]]
            if unattributed:
                lines += ["### Unattributed failures", ""]
                suites = _unique(row["suite"] for row in unattributed)
                if len(suites) == 1:
                    lines += ["- Suite: **%s**" % suites[0], ""]
                lines += _case_table(unattributed, include_suite=len(suites) > 1)
                lines.append("")
        else:
            lines += _case_section(
                "New failures", new_cases, len(new_cases),
                "No new failures." if not new_total else None)
            if known_total or known_cases:
                lines += _case_section("Known failures", known_cases, len(known_cases))
        if attribution:
            phase = attribution.get("phase")
            reason = attribution.get("reason")
            if isinstance(phase, str) and phase in DEPLOY_PHASES:
                reason_text = reason if isinstance(reason, str) and SAFE_WORD_RE.match(reason) else "not recorded"
                lines += ["### Attribution", "",
                          "Phase: **%s**. Reason: **%s**." % (phase, reason_text), ""]
        elif status == "failed":
            lines += ["### Attribution", "",
                      "Source-test failures are classified against the known baseline.", ""]
        if records and not groups:
            lines += ["### Failed case summary", ""]
            lines += _table(
                ["Case", "Suite", "Status", "Key error", "Root group"],
                [[record["case"], record["suite"] or "-", record["status"],
                  record["error"] or "-", record["group"] or "-"]
                 for record in records],
            )
            lines.append("")
        rows = []
        source_available = any(item["source_failed"] is not None for item in details)
        for item in details:
            named = len(set(item["failed_cases"]) | set(item["new_cases"] or [])
                        | set(item["known_cases"] or []))
            if not item["failed"] and not named and item["source_failed"] is None:
                continue
            source = item["source_failed"]
            if source_available:
                rows.append([
                    item["suite"],
                    item["failed"],
                    "-" if source is None else source,
                    "-" if source is None else item["failed"] - source,
                ])
            else:
                rows.append([
                    item["suite"],
                    item["failed"],
                    named if named else "-",
                    item["failed"] - named if named else 0,
                ])
        if rows:
            lines += ["### Failed case reconciliation", ""]
            lines += _table(
                ["Suite", "Reported failures", "Source failures", "Delta"]
                if source_available else
                ["Suite", "Reported failures", "Case names", "Delta"],
                rows)
            lines.append("")

    stale = _unique(case for item in details for case in (item["stale_cases"] or []))
    # The nextest lane reports its own baseline count; the report owns the
    # aggregate over every suite, so that partial line is replaced below.
    risks = [risk for risk in _risks(run)
             if not NEXTEST_KNOWN_RISK_RE.match(risk)]
    if known_total:
        risks.insert(0, "**%d** known %s remain in the nightly baseline; they are "
                        "pre-existing, not new regressions."
                        % (known_total, _plural(known_total, "failure")))
    issues = _unique(group["issue"] for group in groups if group["issue"])
    lines += ["## Follow-up", "", "### Defects and fixes", ""]
    if not go and new_total:
        lines.append("Open a product defect for each new failure case, then rerun the lane.")
    elif not go and known_total and known_total == failed_total:
        lines.append("No new defects: the failures are pre-existing known-baseline failures. "
                     "Clear them before the next GO decision, then rerun the lane.")
    elif not go:
        lines.append("Attribute the failed phase, fix the cause, then rerun the lane.")
    else:
        lines.append("No defects were found in this run.")
    if issues:
        lines.append("")
        lines += ["- Related issue: **%s**" % issue for issue in issues]
    lines += ["", "### Risks", ""]
    if risks:
        lines += ["- " + risk for risk in risks]
    elif stale:
        lines.append("**%d** baseline %s no longer failed; remove them in a reviewed change."
                     % (len(stale), _plural(len(stale), "entry", "entries")))
    else:
        lines.append("No known risks were recorded.")
    lines += ["", "### Next actions", ""]
    if go:
        lines.append("The nightly lane reruns automatically. Keep the baseline under review.")
    else:
        lines.append("Fix the failures and rerun the lane; do not publish a GO decision.")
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


def _front_matter(text):
    if not text.startswith("---\n"):
        return None, None
    parts = text.split("---", 2)
    if len(parts) != 3:
        return None, None
    return parts[1], parts[2]


def _front_value(front, key):
    match = re.search(r"^%s:\s*(.+)$" % re.escape(key), front, re.M)
    return match.group(1).strip() if match else None


def validate_document(text, expected_date=None):
    errors = []
    front, body = _front_matter(text)
    if front is None:
        return ["missing or malformed front matter"]
    if "`" in text:
        errors.append("backticks in report")
    if CJK_RE.search(text):
        errors.append("CJK text in report")
    if H1_RE.search(body):
        errors.append("H1 in body")
    for pattern, label in FORBIDDEN:
        if pattern.search(text):
            errors.append("forbidden %s in report" % label)
    if TIMESTAMP_RE.search(body):
        errors.append("precise timestamp in report")
    if "<" in text:
        errors.append("raw angle bracket in report")
    alerts = body.count("> [!TIP]") + body.count("> [!CAUTION]")
    if alerts != 1:
        errors.append("expected exactly one GO/NO-GO alert")
    if "## Quality conclusion" not in body:
        errors.append("missing Quality conclusion")
    if "## Test results" not in body:
        errors.append("missing Test results")

    date_value = _front_value(front, "date")
    match = re.match(r"^(\d{4}-\d{2}-\d{2})T00:00:00Z$", date_value or "")
    date_text = None
    if not match:
        errors.append("date must be YYYY-MM-DDT00:00:00Z")
    else:
        date_text = match.group(1)
        if expected_date and date_text != expected_date:
            errors.append("front matter date does not match report date")
        if DATE_RE.match(date_text):
            try:
                parsed = datetime.date.fromisoformat(date_text)
                if parsed > datetime.datetime.now(datetime.timezone.utc).date():
                    errors.append("date is in the future")
            except ValueError:
                errors.append("invalid date")
    weight = _front_value(front, "weight")
    expected_weight = "-" + date_text.replace("-", "") if date_text else None
    if not weight or not WEIGHT_RE.match(weight) or weight != expected_weight:
        errors.append("weight must be -YYYYMMDD")
    title = _front_value(front, "title")
    link_title = _front_value(front, "linkTitle")
    tags = _front_value(front, "tags")
    if date_text:
        expected_title = '"Curvine container lane daily test report - %s"' % date_text
        expected_link = '"%s container-lane"' % date_text
        if title != expected_title:
            errors.append("unexpected title")
        if link_title != expected_link:
            errors.append("unexpected linkTitle")
    else:
        if not title:
            errors.append("missing title")
        if not link_title:
            errors.append("missing linkTitle")
    if not tags or not (tags.startswith("[container-lane, daily, ") and tags.endswith("]")):
        errors.append("missing container-lane tag")
    elif "> [!TIP]" in body and tags != "[container-lane, daily, go]":
        errors.append("GO alert and tags disagree")
    elif "> [!CAUTION]" in body and tags != "[container-lane, daily, no-go]":
        errors.append("NO-GO alert and tags disagree")

    lines = body.splitlines()
    index = 0
    while index < len(lines):
        line = lines[index]
        if re.match(r"^\| .+\|$", line) and index + 1 < len(lines) and re.match(r"^\|[-: |]+\|$", lines[index + 1]):
            cells = lambda value: value.strip().strip("|").split("|")
            header = cells(line)
            separator = cells(lines[index + 1])
            if len(header) != len(separator):
                errors.append("table header/separator width mismatch: %s" % line)
            for name in header:
                # The performance tables carry a unit in a header (Speed GiB/s),
                # so slashes are allowed for those two names only.
                if name.strip() in PERF_SLASH_HEADERS:
                    continue
                if "/" in name or "(" in name or ")" in name:
                    errors.append("unsupported character in table header: %s" % name)
            row_index = index + 2
            while row_index < len(lines) and lines[row_index].startswith("|"):
                if len(cells(lines[row_index])) != len(header):
                    errors.append("table row width mismatch: %s" % lines[row_index])
                row_index += 1
            if index > 0 and lines[index - 1].strip():
                errors.append("table is not preceded by a blank line")
            if row_index < len(lines) and lines[row_index].strip():
                errors.append("table is not followed by a blank line")
            index = row_index
            continue
        index += 1

    size = len(text.encode("utf-8"))
    if size > MAX_BYTES:
        errors.append("report is %d bytes, above the %d byte limit" % (size, MAX_BYTES))
    return errors


def _write(path, data):
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        handle.write(data)
    os.replace(tmp, path)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", nargs="?", help="run directory, runs root, or run.json")
    parser.add_argument("--aggregate", metavar="FILE",
                        help="merged document from tools/aggregate_runs.py")
    parser.add_argument("--out", help="write the Markdown report here")
    parser.add_argument("--meta", help="write dispatch metadata JSON here")
    parser.add_argument("--validate", metavar="FILE", help="validate an existing report")
    parser.add_argument("--baseline", metavar="FILE",
                        help="performance baseline (default: %s)" % BASELINE_PATH)
    args = parser.parse_args(argv)

    if args.validate:
        try:
            with open(args.validate, "r", encoding="utf-8") as handle:
                text = handle.read()
        except OSError as exc:
            print("cannot read %s: %s" % (args.validate, exc), file=sys.stderr)
            return 2
        errors = validate_document(text)
        for error in errors:
            print("invalid: %s" % error, file=sys.stderr)
        if errors:
            return 2
        print("report ok (%d bytes)" % len(text.encode("utf-8")))
        return 0

    if args.aggregate:
        run = _read_json(args.aggregate)
        if not run:
            print("cannot read %s" % args.aggregate, file=sys.stderr)
            return 2
        profiles = run.get("profiles") or None
        root = args.path or os.path.dirname(os.path.abspath(args.aggregate))
        run_json = None
    else:
        if not args.path:
            parser.error("path is required unless --validate or --aggregate is used")
        run_json = find_run_json(args.path)
        if not run_json:
            print("no run.json under %s" % args.path, file=sys.stderr)
            return 2
        run = _read_json(run_json)
        profiles = None
        root = os.path.dirname(run_json)
    if not run:
        print("cannot read the run document" if run_json is None else "cannot read %s" % run_json,
              file=sys.stderr)
        return 2
    try:
        text, meta = render(run, root, profiles, load_baseline(args.baseline))
    except ValueError as exc:
        print("cannot render: %s" % exc, file=sys.stderr)
        return 2
    errors = validate_document(text, meta["date"])
    if errors:
        for error in errors:
            print("invalid report: %s" % error, file=sys.stderr)
        return 2
    if args.out:
        _write(args.out, text)
    else:
        sys.stdout.write(text)
    if args.meta:
        _write(args.meta, json.dumps(meta, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
