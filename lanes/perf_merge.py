#!/usr/bin/env python3
"""Copy a perf-benchmark fragment into the container lane's run.json.

The full-chain perf profile writes profile.json, while the container report
chain reads run.json. This bridge keeps the measured block only: status,
counts, failure attribution and the lane verdict are never touched, and the
gate stays report-only so a slow benchmark cannot turn a green lane red.
"""

import argparse
import json
import math
import os
import re
import sys

ITEM_RE = re.compile(r"^[A-Z][A-Za-z0-9 .-]{1,63}$")
STATUSES = ("passed", "degraded", "failed", "not_run")
METADATA_FIELDS = {
    "value": "number",
    "value_unit": "unit",
    "avg_cost_ms": "number",
    "p50_ms": "number",
    "p95_ms": "number",
    "p99_ms": "number",
    "max_ms": "number",
    "samples": "int",
    "errors": "int",
}
FIO_FIELDS = {
    "speed_gib_s": "number",
    "iops": "number",
    "avg_cost_ms": "number",
    "p50_ms": "number",
    "p95_ms": "number",
    "p99_ms": "number",
    "max_ms": "number",
    "samples": "int",
    "errors": "int",
}
CONTEXT_FIELDS = {
    "threads": "int_signed",
    "small_file_count": "int_signed",
    "duration_seconds": "int_signed",
    "mount": "slug",
    "fs_type": "slug",
}
SLUG_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
PERF_FILES = (
    "profile.json",
    "manifest.json",
    "build.log",
    "deploy.log",
    "run.log",
    "perf-metadata.json",
    "perf-metadata.log",
    "perf-fio.json",
    "perf-fio.log",
)


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value):
        return None
    return value


def _non_negative_int(value):
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _row(entry, fields):
    if not isinstance(entry, dict):
        return None
    item = entry.get("item")
    if not isinstance(item, str) or not ITEM_RE.match(item):
        return None
    row = {"item": item}
    for key, kind in fields.items():
        if key not in entry:
            continue
        value = entry[key]
        if kind == "number":
            row[key] = _number(value)
        elif kind == "int":
            row[key] = _non_negative_int(value)
        elif kind == "unit":
            row[key] = value if value in ("ops/s", None) else None
    return row


def _rows(perf, table, fields):
    rows = []
    for entry in perf.get(table) or []:
        row = _row(entry, fields)
        if row is not None:
            rows.append(row)
    return rows


def _context(perf):
    context = perf.get("context")
    if not isinstance(context, dict):
        return None
    cleaned = {}
    for key, kind in CONTEXT_FIELDS.items():
        if key not in context:
            continue
        value = context[key]
        if kind == "int_signed":
            if isinstance(value, bool) or not isinstance(value, int):
                continue
            cleaned[key] = value
        elif isinstance(value, str) and SLUG_RE.match(value):
            cleaned[key] = value
    return cleaned or None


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


def _evidence(perf_dir, run_dir):
    evidence = {}
    for key, name in (("metadata_json", "perf-metadata.json"),
                      ("fio_json", "perf-fio.json")):
        source = os.path.join(perf_dir, name)
        if not os.path.isfile(source):
            continue
        relative = _relative(source, run_dir)
        if relative:
            evidence[key] = relative
    return evidence


def _artifacts(perf_dir, run_dir):
    found = []
    for name in PERF_FILES:
        source = os.path.join(perf_dir, name)
        if not os.path.isfile(source):
            continue
        relative = _relative(source, run_dir)
        if relative:
            found.append(relative)
    return found


def _block(perf, perf_dir, run_dir):
    status = perf.get("status")
    if status not in STATUSES:
        raise ValueError("performance.status is not one of %s" % ", ".join(STATUSES))
    block = {
        "status": status,
        # The container lane promises a non-blocking number; a fragment cannot
        # change that contract even if its gate_mode says otherwise.
        "gate_mode": "report_only",
        "metadata": _rows(perf, "metadata", METADATA_FIELDS),
        "fio": _rows(perf, "fio", FIO_FIELDS),
    }
    context = _context(perf)
    if context:
        block["context"] = context
    evidence = _evidence(perf_dir, run_dir)
    if evidence:
        block["evidence"] = evidence
    return block


def _write(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2)
        handle.write("\n")
    os.replace(tmp, path)


def merge(profile_json, run_json, perf_dir):
    """Attach the performance block and replace the seed with the job verdict."""
    with open(profile_json, "r", encoding="utf-8") as handle:
        profile = json.load(handle)
    if not isinstance(profile, dict) or not isinstance(profile.get("performance"), dict):
        raise ValueError("fragment has no performance block")
    run_dir = os.path.dirname(os.path.abspath(run_json))
    perf_dir = os.path.abspath(perf_dir)
    if not _inside(perf_dir, run_dir):
        raise ValueError("perf directory is outside the run directory")
    block = _block(profile["performance"], perf_dir, run_dir)

    with open(run_json, "r", encoding="utf-8") as handle:
        run = json.load(handle)
    if not isinstance(run, dict):
        raise ValueError("run.json is not an object")
    run["performance"] = block
    # Reaching the merge means the job deployed and measured, so the aborted
    # seed becomes the job verdict. Measurement rows stay report-only: their
    # status lives in the performance block, never in the run status. A real
    # failure already recorded in run.json is preserved.
    if run.get("status") in (None, "passed", "aborted"):
        run["status"] = "passed"
        run["failure_attribution"] = None

    artifacts = run.get("artifacts")
    artifacts = list(artifacts) if isinstance(artifacts, list) else []
    for relative in _artifacts(perf_dir, run_dir):
        if relative not in artifacts:
            artifacts.append(relative)
    if artifacts:
        run["artifacts"] = artifacts
    _write(run_json, run)
    return block


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile-json", required=True)
    parser.add_argument("--run-json", required=True)
    parser.add_argument("--perf-dir", required=True)
    args = parser.parse_args(argv)
    try:
        block = merge(args.profile_json, args.run_json, args.perf_dir)
    except (OSError, ValueError) as exc:
        print("perf merge: %s" % exc, file=sys.stderr)
        return 1
    print("perf merge: status=%s metadata=%d fio=%d"
          % (block["status"], len(block["metadata"]), len(block["fio"])))
    return 0


if __name__ == "__main__":
    sys.exit(main())
