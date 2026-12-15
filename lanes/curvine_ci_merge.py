#!/usr/bin/env python3
"""Merge the curvine-ci fmt/clippy gate results into the run's run.json.

The gates run from the checkout (no cluster, no cvdeploy), so the container
seeds run.json and this script appends one suite entry per gate:
`curvine-ci:fmt`, `curvine-ci:clippy`, `curvine-ci:clippy-etcd`. A failing gate
keeps its own log path and first error line, so a formatting diff does not
hide behind a clippy error.

Exit status is the gate verdict (0 = all passed, 1 = any failed), so the
container shell can use it directly.
"""

import argparse
import json
import os
import sys

GATES = ("fmt", "clippy", "clippy-etcd")
FAILED = 1
PASSED = 0
MAX_ERROR = 200


class GateError(Exception):
    pass


def load_gates(suite_dir):
    """Read gates.tsv (`name<TAB>exit<TAB>duration_ms`) in canonical order."""
    path = os.path.join(suite_dir, "gates.tsv")
    found = {}
    try:
        with open(path, "r", encoding="utf-8") as handle:
            lines = handle.readlines()
    except OSError as exc:
        raise GateError("cannot read %s: %s" % (path, exc))
    for number, line in enumerate(lines, 1):
        text = line.strip()
        if not text:
            continue
        fields = text.split("\t")
        if len(fields) != 3:
            raise GateError("%s:%d: expected name, exit and duration" % (path, number))
        name, exit_text, duration_text = fields
        if name not in GATES:
            raise GateError("%s:%d: unknown gate %r" % (path, number, name))
        if name in found:
            raise GateError("%s:%d: gate %r repeated" % (path, number, name))
        try:
            exit_code = int(exit_text)
            duration_ms = int(duration_text)
        except ValueError:
            raise GateError("%s:%d: exit and duration must be integers" % (path, number))
        found[name] = {
            "name": name,
            "exit_code": exit_code,
            "duration_ms": max(duration_ms, 0),
            "status": "passed" if exit_code == 0 else "failed",
        }
    missing = [name for name in GATES if name not in found]
    if missing:
        # A gate that never wrote a row was killed before running; treating it
        # as absent would let a timeout look like a pass.
        raise GateError("%s: gates did not run: %s" % (path, ", ".join(missing)))
    return [found[name] for name in GATES]


def first_error(suite_dir, name):
    """First line of the gate log that explains the failure, if any."""
    path = os.path.join(suite_dir, name + ".log")
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                text = line.strip()
                if not text:
                    continue
                if text.startswith("error") or "Diff in " in text:
                    return text[:MAX_ERROR]
    except OSError:
        return None
    return None


def verdict(gates):
    failed = [gate["name"] for gate in gates if gate["status"] == "failed"]
    return {
        "status": "failed" if failed else "passed",
        "failed": failed,
    }


def apply_to_run(run, gates, suite_dir, result_rel):
    """Append one suite entry per gate; returns the run status."""
    for gate in gates:
        passed = gate["status"] == "passed"
        entry = {
            "tool": "curvine-ci",
            "suite": "curvine-ci:" + gate["name"],
            "status": gate["status"],
            "json_path": result_rel,
            "log_path": os.path.join(os.path.dirname(result_rel),
                                     gate["name"] + ".log"),
            "counts": {"total": 1, "passed": 1 if passed else 0,
                       "failed": 0 if passed else 1, "skipped": 0},
            "success_rate": 1.0 if passed else 0.0,
            "duration_ms": gate["duration_ms"],
        }
        if not passed:
            error = first_error(suite_dir, gate["name"])
            case = {"case": gate["name"], "status": "FAILED"}
            case["error"] = error or ("exit %d" % gate["exit_code"])
            entry["failed_cases"] = [case]
        run.setdefault("suites", []).append(entry)
    verdict_doc = verdict(gates)
    if verdict_doc["status"] == "failed":
        run["status"] = "failed"
        run["failure_attribution"] = {
            "phase": "tests",
            "reason": "test_failures",
            "message": "curvine-ci: %s failed" % ", ".join(verdict_doc["failed"]),
        }
    else:
        run["status"] = "passed"
        run["failure_attribution"] = None
    return run["status"]


def _write(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2)
        handle.write("\n")
    os.replace(tmp, path)


def merge(suite_dir, run_json, duration_ms):
    gates = load_gates(suite_dir)
    verdict_doc = verdict(gates)
    result_path = os.path.join(suite_dir, "result.json")
    _write(result_path, {
        "status": verdict_doc["status"],
        "duration_ms": duration_ms,
        "gates": gates,
    })
    base = os.path.dirname(os.path.abspath(run_json))
    result_rel = os.path.relpath(os.path.abspath(result_path), base)
    try:
        with open(run_json, "r", encoding="utf-8") as handle:
            run = json.load(handle)
    except (OSError, ValueError) as exc:
        print("curvine-ci: cannot read run.json (%s); evidence left on disk" % exc,
              file=sys.stderr)
        return FAILED if verdict_doc["status"] == "failed" else PASSED
    status = apply_to_run(run, gates, os.path.abspath(suite_dir), result_rel)
    artifacts = run.setdefault("artifacts", [])
    for name in ["result.json", "run.log", "gates.tsv"] + [
            gate["name"] + ".log" for gate in gates]:
        path = os.path.join(suite_dir, name)
        if not os.path.isfile(path):
            continue
        rel = os.path.relpath(path, base)
        if rel not in artifacts:
            artifacts.append(rel)
    _write(run_json, run)
    print("curvine-ci: status=%s gates=%s"
          % (status, " ".join("%s:%s" % (gate["name"], gate["status"])
                              for gate in gates)))
    return FAILED if status == "failed" else PASSED


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite-dir", required=True)
    parser.add_argument("--run-json", required=True)
    parser.add_argument("--duration-ms", type=int, required=True)
    args = parser.parse_args(argv)
    try:
        return merge(args.suite_dir, args.run_json, max(args.duration_ms, 0))
    except GateError as exc:
        print("curvine-ci: %s" % exc, file=sys.stderr)
        return FAILED


if __name__ == "__main__":
    sys.exit(main())
