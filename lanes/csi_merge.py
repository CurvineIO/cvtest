#!/usr/bin/env python3
"""Merge the csi fmt/vet/unit/race gates into the run's run.json.

The gates run from the checkout (no cluster, no cvdeploy), so the container
seeds run.json and this script appends one suite entry per gate:
`csi:fmt`, `csi:vet`, `csi:unit` and, when requested, `csi:race`.
`go test -json` events are normalized into top-level case results; full case
detail stays in the gate result artifact and only bounded failures enter
run.json.

Exit status is the gate verdict (0 = all passed, 1 = any failed), so the
container shell can use it directly.
"""

import argparse
import json
import os
import re
import sys

TOOL = "csi"
REQUIRED_GATES = ("fmt", "vet", "unit")
OPTIONAL_GATES = ("race",)
FAILED = 1
PASSED = 0
MAX_ERROR = 200
MAX_FAILED_CASES = 200
ACTION_STATUS = {"pass": "PASSED", "fail": "FAILED", "skip": "SKIPPED"}
STRONG_ERROR_RE = re.compile(
    r"(_test\.go:\d+:|panic:|WARNING: DATA RACE|\bexpected\b|\bgot\b)",
    re.IGNORECASE)
ERROR_LINE_RE = re.compile(r"\b(error|fail|failed|fatal)\b", re.IGNORECASE)


class GateError(Exception):
    pass


def load_gates(suite_dir, race=False):
    """Read gates.tsv (`name<TAB>exit<TAB>duration_ms`) in canonical order."""
    path = os.path.join(suite_dir, "gates.tsv")
    expected = list(REQUIRED_GATES) + (["race"] if race else [])
    allowed = set(REQUIRED_GATES) | set(OPTIONAL_GATES)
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
        if name not in allowed:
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
        }
    missing = [name for name in expected if name not in found]
    if missing:
        raise GateError("%s: gates did not run: %s" % (path, ", ".join(missing)))
    unexpected = [name for name in found if name not in expected]
    if unexpected:
        raise GateError("%s: unexpected gates: %s" % (path, ", ".join(unexpected)))
    for gate in (found[name] for name in expected):
        gate["status"] = "passed" if gate["exit_code"] == 0 else "failed"
    return [found[name] for name in expected]


def _test_record(parsed, package, name):
    key = (package, name)
    record = parsed["tests"].get(key)
    if record is None:
        record = {"status": None, "elapsed_ms": 0, "outputs": [], "sub_failed": False}
        parsed["tests"][key] = record
    return record


def parse_go_test_json(path):
    """Parse `go test -json` lines into top-level case records."""
    parsed = {
        "tests": {},
        "package_output": [],
        "build_output": [],
        "raw_lines": [],
        "events": 0,
        "read_error": None,
    }
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            lines = handle.readlines()
    except OSError as exc:
        parsed["read_error"] = str(exc)
        return parsed
    for line in lines:
        text = line.strip()
        if not text:
            continue
        try:
            event = json.loads(text)
        except ValueError:
            parsed["raw_lines"].append(text)
            continue
        if not isinstance(event, dict):
            parsed["raw_lines"].append(text)
            continue
        parsed["events"] += 1
        action = event.get("Action")
        package = str(event.get("Package") or "")
        test = str(event.get("Test") or "")
        output = event.get("Output")
        if action == "output":
            if not isinstance(output, str):
                continue
            cleaned = output.rstrip("\n")
            if test:
                top = test.split("/", 1)[0]
                _test_record(parsed, package, top)["outputs"].append(cleaned)
            else:
                parsed["package_output"].append(cleaned)
            continue
        if action == "build-output":
            if isinstance(output, str):
                parsed["build_output"].append(output.rstrip("\n"))
            continue
        if test:
            top = test.split("/", 1)[0]
            record = _test_record(parsed, package, top)
            if action in ACTION_STATUS:
                if test == top:
                    record["status"] = ACTION_STATUS[action]
                    elapsed = event.get("Elapsed")
                    if isinstance(elapsed, (int, float)) and not isinstance(elapsed, bool):
                        record["elapsed_ms"] = max(0, int(round(float(elapsed) * 1000)))
                elif action == "fail":
                    record["sub_failed"] = True
    return parsed


def _clean_line(text):
    return " ".join(str(text).split())


def _short(text):
    return _clean_line(text)[:MAX_ERROR]


def _first_matching(lines, predicate):
    for line in lines:
        text = _clean_line(line)
        if text and predicate(text):
            return text
    return None


def _looks_like_error(line):
    return (".go:" in line or line.startswith("vet:")
            or bool(STRONG_ERROR_RE.search(line))
            or bool(ERROR_LINE_RE.search(line)))


def failure_error(outputs):
    lines = [_clean_line(line) for line in outputs if _clean_line(line)]
    candidates = [line for line in lines if not line.startswith("--- FAIL:")]
    for pattern in (STRONG_ERROR_RE, ERROR_LINE_RE):
        for line in candidates:
            if pattern.search(line):
                return _short(line)
    if lines:
        return _short(lines[0])
    return "go test failed"


def _log_lines(suite_dir, name):
    path = os.path.join(suite_dir, name + ".log")
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            return [_clean_line(line) for line in handle if _clean_line(line)]
    except OSError:
        return []


def gate_error(suite_dir, gate, parsed=None):
    name = gate["name"]
    if name == "fmt":
        lines = _log_lines(suite_dir, "fmt")
        files = [line for line in lines
                 if not line.startswith("These files are not gofmt-formatted")]
        if files:
            return _short("gofmt required for: " + files[0])
        if lines:
            return _short(lines[0])
        return "gofmt failed (exit %d)" % gate["exit_code"]
    if name == "vet":
        lines = _log_lines(suite_dir, "vet")
        preferred = _first_matching(lines, _looks_like_error)
        if preferred:
            return _short(preferred)
        if lines:
            return _short(lines[0])
        return "go vet failed (exit %d)" % gate["exit_code"]
    if gate["exit_code"] in (124, 137):
        return "timed out (exit %d)" % gate["exit_code"]
    if parsed is not None and parsed.get("events", 0) == 0:
        return "no test results in go test output (exit %d)" % gate["exit_code"]
    candidates = []
    if parsed:
        candidates += parsed.get("build_output") or []
        candidates += parsed.get("raw_lines") or []
        candidates += parsed.get("package_output") or []
    preferred = _first_matching(candidates, _looks_like_error)
    if preferred:
        return _short(preferred)
    for line in candidates:
        if line:
            return _short(line)
    return "go test exited %d" % gate["exit_code"]


def _normalized_cases(parsed):
    keys = list(parsed["tests"].keys())
    packages = {package for package, _name in keys}
    multi_package = len(packages) > 1
    cases = []
    for (package, name), record in parsed["tests"].items():
        status = record.get("status")
        if status is None or status == "RUNNING":
            status = "FAILED"
        elif record.get("sub_failed"):
            status = "FAILED"
        display = name
        if multi_package:
            display = "%s:%s" % (os.path.basename(package) or package, name)
        case = {
            "name": display,
            "package": package,
            "status": status,
            "duration_ms": record.get("elapsed_ms", 0),
        }
        if status == "FAILED":
            case["error"] = failure_error(record.get("outputs") or [])
        cases.append(case)
    return cases


def _counts(cases):
    passed = sum(1 for case in cases if case["status"] == "PASSED")
    failed = sum(1 for case in cases if case["status"] == "FAILED")
    skipped = sum(1 for case in cases if case["status"] == "SKIPPED")
    total = passed + failed + skipped
    return {
        "counts": {"total": total, "passed": passed, "failed": failed,
                   "skipped": skipped},
        "success_rate": round(passed / total, 4) if total else 0.0,
    }


def _failed_cases(cases, suite_name):
    failed = []
    for case in cases:
        if case["status"] != "FAILED":
            continue
        failed.append({
            "case": case["name"],
            "suite": suite_name,
            "status": "FAIL",
            "error": case.get("error") or "failed",
        })
        if len(failed) >= MAX_FAILED_CASES:
            break
    return failed


def evaluate_gate(gate, suite_dir):
    """Normalize one gate into its run.json suite entry plus result detail."""
    name = gate["name"]
    suite_name = TOOL + ":" + name
    passed_gate = gate["status"] == "passed"
    reason = None
    if name in ("fmt", "vet"):
        cases = [{
            "name": name,
            "status": "PASSED" if passed_gate else "FAILED",
        }]
        if not passed_gate:
            cases[0]["error"] = gate_error(suite_dir, gate)
            reason = "test_failures"
    else:
        parsed = parse_go_test_json(os.path.join(suite_dir, name + ".log"))
        cases = _normalized_cases(parsed)
        failed_before = sum(1 for case in cases if case["status"] == "FAILED")
        if not cases or (not passed_gate and failed_before == 0):
            error = gate_error(suite_dir, gate, parsed)
            cases.append({
                "name": name,
                "package": "",
                "status": "FAILED",
                "duration_ms": 0,
                "error": error,
            })
            reason = "test_harness_failed"
        elif failed_before:
            reason = "test_failures"
        passed_gate = passed_gate and not any(
            case["status"] == "FAILED" for case in cases)
    counts = _counts(cases)
    failed_cases = _failed_cases(cases, suite_name)
    result = {
        "name": name,
        "exit_code": gate["exit_code"],
        "duration_ms": gate["duration_ms"],
        "status": "passed" if passed_gate else "failed",
        "counts": counts["counts"],
        "success_rate": counts["success_rate"],
        "test_cases": cases,
        "failed_cases": failed_cases,
    }
    if reason and result["status"] == "failed":
        result["reason"] = reason
    return result


def verdict(results):
    failed = [item["name"] for item in results if item["status"] == "failed"]
    reasons = {item.get("reason") for item in results
               if item["status"] == "failed" and item.get("reason")}
    if not failed:
        reason = None
    elif reasons == {"test_harness_failed"}:
        reason = "test_harness_failed"
    else:
        reason = "test_failures"
    return {
        "status": "failed" if failed else "passed",
        "failed": failed,
        "reason": reason,
    }


def apply_to_run(run, results, result_rel):
    """Append one suite entry per gate; returns the run status."""
    for item in results:
        gate = item["name"]
        entry = {
            "tool": TOOL,
            "suite": TOOL + ":" + gate,
            "status": item["status"],
            "json_path": result_rel,
            "log_path": os.path.join(os.path.dirname(result_rel), gate + ".log"),
            "counts": dict(item["counts"]),
            "success_rate": item["success_rate"],
            "duration_ms": item["duration_ms"],
        }
        if item["status"] == "failed":
            entry["failed_cases"] = list(item["failed_cases"])
        run.setdefault("suites", []).append(entry)
    verdict_doc = verdict(results)
    if verdict_doc["status"] == "failed":
        run["status"] = "failed"
        run["failure_attribution"] = {
            "phase": "tests",
            "reason": verdict_doc["reason"] or "test_failures",
            "message": "csi: %s failed" % ", ".join(verdict_doc["failed"]),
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


def merge(suite_dir, run_json, duration_ms, race=False):
    gates = load_gates(suite_dir, race=race)
    results = [evaluate_gate(gate, suite_dir) for gate in gates]
    verdict_doc = verdict(results)
    result_path = os.path.join(suite_dir, "result.json")
    _write(result_path, {
        "status": verdict_doc["status"],
        "duration_ms": max(duration_ms, 0),
        "gates": results,
    })
    base = os.path.dirname(os.path.abspath(run_json))
    result_rel = os.path.relpath(os.path.abspath(result_path), base)
    try:
        with open(run_json, "r", encoding="utf-8") as handle:
            run = json.load(handle)
    except (OSError, ValueError) as exc:
        print("csi: cannot read run.json (%s); evidence left on disk" % exc,
              file=sys.stderr)
        return FAILED if verdict_doc["status"] == "failed" else PASSED
    status = apply_to_run(run, results, result_rel)
    artifacts = run.setdefault("artifacts", [])
    names = ["result.json", "run.log", "gates.tsv"] + [
        gate["name"] + ".log" for gate in gates]
    for name in names:
        path = os.path.join(suite_dir, name)
        if not os.path.isfile(path):
            continue
        rel = os.path.relpath(path, base)
        if rel not in artifacts:
            artifacts.append(rel)
    _write(run_json, run)
    print("csi: status=%s gates=%s"
          % (status, " ".join("%s:%s" % (item["name"], item["status"])
                              for item in results)))
    return FAILED if status == "failed" else PASSED


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite-dir", required=True)
    parser.add_argument("--run-json", required=True)
    parser.add_argument("--duration-ms", type=int, required=True)
    parser.add_argument("--race", choices=("0", "1"), default="0")
    args = parser.parse_args(argv)
    try:
        return merge(args.suite_dir, args.run_json, max(args.duration_ms, 0),
                     race=args.race == "1")
    except GateError as exc:
        print("csi: %s" % exc, file=sys.stderr)
        return FAILED


if __name__ == "__main__":
    sys.exit(main())
