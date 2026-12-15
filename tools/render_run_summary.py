#!/usr/bin/env python3
"""Render a container-lane run.json as Markdown for GITHUB_STEP_SUMMARY.

Exit status only reports whether the report itself could be produced; the lane
process owns the pass/fail verdict. Pass --log to append the tail of the lane
container log when run.json is missing (crash before cvdeploy wrote it).
"""

import argparse
import json
import os
import sys


def load_run(path):
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


def find_run_json(root):
    """Prefer a build-failure record, then the newest run.json under `root`."""
    if not os.path.isdir(root):
        return None
    candidates = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [name for name in dirnames if name not in ("work", "suites")]
        if "run.json" in filenames:
            candidates.append(os.path.join(dirpath, "run.json"))
    if not candidates:
        return None
    preferred = [
        path for path in candidates
        if os.sep + "build-failure" + os.sep in path
    ]
    return max(preferred or candidates, key=os.path.getmtime)


def _result_details(data, run_json):
    """Read known/new failure counters from the nextest suite's result.json."""
    details = {}
    base = os.path.dirname(os.path.abspath(run_json))
    for entry in data.get("suites") or []:
        rel = entry.get("json_path")
        if not rel or entry.get("tool") != "nextest":
            continue
        path = os.path.join(base, rel)
        try:
            with open(path, "r", encoding="utf-8") as handle:
                result = json.load(handle)
        except (OSError, ValueError):
            continue
        details[id(entry)] = result
    return details


def _fmt_duration(ms):
    if not isinstance(ms, (int, float)):
        return "-"
    seconds = float(ms) / 1000.0
    if seconds < 60:
        return "%.1fs" % seconds
    minutes, seconds = divmod(seconds, 60)
    if minutes < 60:
        return "%dm%02.0fs" % (minutes, seconds)
    hours, minutes = divmod(minutes, 60)
    return "%dh%02.0fm" % (hours, minutes)


def _fmt_rate(rate):
    if not isinstance(rate, (int, float)):
        return "-"
    value = float(rate)
    if value <= 1.0:
        value *= 100.0
    return "%.2f%%" % value


def _cell(value):
    text = "-" if value in (None, "") else str(value)
    return text.replace("|", "\\|").replace("\n", " ")


def _table(header, rows):
    lines = ["| " + " | ".join(header) + " |",
             "| " + " | ".join("---" for _ in header) + " |"]
    for row in rows:
        lines.append("| " + " | ".join(_cell(item) for item in row) + " |")
    return lines


def render(data, run_json=None):
    status = data.get("status") or "unknown"
    if status == "passed":
        verdict = "PASSED"
    elif status == "known_failures":
        verdict = "PASSED (known failures)"
    else:
        verdict = status.upper()
    build = data.get("build") or {}
    artifact = data.get("artifact") or {}
    lane = data.get("lane") or {}

    lines = ["## CV container lane: %s" % verdict, ""]
    rows = [
        ("run_id", data.get("run_id")),
        ("status", status),
        ("commit", build.get("commit")),
        ("version", build.get("package_version") or artifact.get("version")),
        ("image", build.get("image") or artifact.get("image")),
        ("toolchain", build.get("toolchain")),
        ("run", lane.get("host_run_id") or lane.get("name")),
        ("started", data.get("started_at")),
        ("finished", data.get("finished_at")),
    ]
    lines += _table(["field", "value"], [row for row in rows if row[1] not in (None, "")])
    lines.append("")

    suites = data.get("suites") or []
    if suites:
        details = _result_details(data, run_json) if run_json else {}
        lines.append("### Suites")
        lines.append("")
        rows = []
        for entry in suites:
            counts = entry.get("counts") or {}
            extra = details.get(id(entry)) or {}
            rows.append([
                entry.get("tool"),
                entry.get("suite"),
                entry.get("status"),
                counts.get("total"),
                counts.get("passed"),
                counts.get("failed"),
                counts.get("skipped"),
                extra.get("known_failures", 0) if entry.get("tool") == "nextest" else None,
                extra.get("new_failures") if entry.get("tool") == "nextest" else None,
                _fmt_rate(entry.get("success_rate")),
                _fmt_duration(entry.get("duration_ms")),
            ])
        lines += _table(
            ["tool", "suite", "status", "total", "passed", "failed", "skipped",
             "known", "new", "rate", "duration"],
            rows,
        )
        lines.append("")

    deploy = data.get("deploy") or []
    if deploy:
        lines.append("### Deploy")
        lines.append("")
        rows = [
            (stage.get("name"), stage.get("status"),
             _fmt_duration(stage.get("duration_ms")), stage.get("reason"))
            for stage in deploy
        ]
        lines += _table(["phase", "status", "duration", "reason"], rows)
        lines.append("")

    attribution = data.get("failure_attribution")
    if attribution:
        lines.append("### Failure attribution")
        lines.append("")
        lines.append("- phase: `%s`" % _cell(attribution.get("phase")))
        lines.append("- reason: `%s`" % _cell(attribution.get("reason")))
        message = attribution.get("message")
        if message:
            lines.append("- message: %s" % _cell(message))
        lines.append("")

    cleanup = data.get("cleanup") or {}
    if cleanup:
        lines.append("### Cleanup")
        lines.append("")
        lines.append("- processes_left: %s" % _cell(cleanup.get("processes_left")))
        lines.append("- mounts_left: %s" % _cell(cleanup.get("mounts_left")))
        lines.append("")

    artifacts = data.get("artifacts") or []
    if artifacts:
        lines.append("<details><summary>Artifacts (%d)</summary>" % len(artifacts))
        lines.append("")
        for name in artifacts:
            lines.append("- `%s`" % name)
        lines.append("")
        lines.append("</details>")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def _log_tail(path, lines=80):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            content = handle.readlines()
    except OSError as exc:
        return "cannot read %s: %s" % (path, exc)
    return "".join(content[-lines:])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", help="run.json or a runs directory to search")
    parser.add_argument("--log", help="lane container log to show if run.json is missing")
    args = parser.parse_args(argv)
    run_json = args.path
    if os.path.isdir(args.path):
        direct = os.path.join(args.path, "run.json")
        run_json = direct if os.path.isfile(direct) else find_run_json(args.path)
    if not run_json or not os.path.isfile(run_json):
        print("## CV container lane: NO RESULT")
        print("")
        print("run.json was not written; the lane failed before cvdeploy recorded a run.")
        if args.log:
            print("")
            print("```")
            print(_log_tail(args.log).rstrip())
            print("```")
        return 0
    try:
        data = load_run(run_json)
    except (OSError, ValueError) as exc:
        print("## CV container lane: NO RESULT")
        print("")
        print("cannot read %s: %s" % (run_json, exc))
        return 1
    print(render(data, run_json), end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
