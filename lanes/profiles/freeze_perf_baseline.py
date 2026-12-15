#!/usr/bin/env python3
"""Freeze a container-environment performance baseline from nightly profiles.

Reads the perf-benchmark profile.json fragments of at least five nights and
writes the per-item medians as a schema_version 2 baseline. The report chain
compares each new run against this file; the gate stays report_only until the
baseline has enough nights to be trusted.
"""

import argparse
import datetime
import json
import os
import statistics
import sys

MIN_NIGHTS = 5
ENVIRONMENT = "container-gha"
CONTEXT_KEYS = ("threads", "small_file_count", "mount", "fs_type")
TABLES = {
    "metadata": (("value", "ops/s"), ("avg_cost_ms", None), ("p99_ms", None)),
    "fio": (("speed_gib_s", "GiB/s"), ("iops", None),
            ("avg_cost_ms", None), ("p99_ms", None)),
}


def _read(path):
    with open(path, "r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ValueError("%s: not a profile fragment" % path)
    return data


def _numbers(rows, key):
    values = {}
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        item = row.get("item")
        value = row.get(key)
        if isinstance(item, str) and isinstance(value, (int, float)) \
                and not isinstance(value, bool):
            values.setdefault(item, []).append(float(value))
    return values


def _medians(fragments, table, min_nights):
    keys = [key for key, _ in TABLES[table]]
    collected = {key: {} for key in keys}
    for fragment in fragments:
        performance = fragment.get("performance") or {}
        for key in keys:
            for item, values in _numbers(performance.get(table), key).items():
                collected[key].setdefault(item, []).extend(values)
    primary = keys[0]
    order = [item for item, values in collected[primary].items()
             if len(values) >= min_nights]
    unit = TABLES[table][0][1]
    rows = []
    for item in order:
        row = {"item": item}
        for key in keys:
            values = collected[key].get(item) or []
            row[key] = round(statistics.median(values), 2) if values else None
        if unit:
            row["value_unit"] = unit
        rows.append(row)
    return rows


def _contexts(fragments):
    contexts = []
    for fragment in fragments:
        context = (fragment.get("performance") or {}).get("context") or {}
        contexts.append({key: context.get(key) for key in CONTEXT_KEYS})
    return contexts


def freeze(fragments, min_nights=MIN_NIGHTS):
    """Return the baseline document; raises ValueError on unusable input."""
    usable = []
    for fragment in fragments:
        performance = fragment.get("performance")
        if not isinstance(performance, dict):
            continue
        if performance.get("gate_mode", "report_only") != "report_only":
            raise ValueError("performance gate_mode must stay report_only while freezing")
        if performance.get("status") not in ("passed", "degraded"):
            continue
        usable.append(fragment)
    if len(usable) < min_nights:
        raise ValueError(
            "need at least %d passing nights, got %d" % (min_nights, len(usable))
        )
    contexts = _contexts(usable)
    if any(context != contexts[0] for context in contexts[1:]):
        raise ValueError("performance contexts differ across nights; baseline not comparable")
    baseline = {
        "schema_version": 2,
        "environment": ENVIRONMENT,
        "source": "median of %d container full-chain perf profiles" % len(usable),
        "collected_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "context": contexts[0],
    }
    for table in TABLES:
        baseline[table] = _medians(usable, table, min_nights)
    return baseline


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inputs", nargs="+", required=True,
                        help="per-night perf-benchmark profile.json fragments")
    parser.add_argument("--out", required=True)
    parser.add_argument("--min-nights", type=int, default=MIN_NIGHTS)
    args = parser.parse_args(argv)

    try:
        baseline = freeze([_read(path) for path in args.inputs], args.min_nights)
    except (OSError, ValueError) as exc:
        print("freeze_perf_baseline: %s" % exc, file=sys.stderr)
        return 2
    tmp = args.out + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(baseline, handle, indent=2)
        handle.write("\n")
    os.replace(tmp, args.out)
    print("wrote %s (%d metadata, %d fio rows)"
          % (args.out, len(baseline["metadata"]), len(baseline["fio"])))
    return 0


if __name__ == "__main__":
    sys.exit(main())
