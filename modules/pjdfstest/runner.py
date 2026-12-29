#!/usr/bin/env python3
"""Run a curated pjdfstest suite against a Curvine FUSE mount.

Wired into `./cvtest run --suite pjdfstest:<suite>`. The JSON payload follows
the shape cvtest writes for LTP and xfstests:

    {
      "tool": "pjdfstest", "suite": "full",
      "status": "completed|completed_with_failures|timed_out|error",
      "return_code": n, "log_file": "...",
      "passed_count": n, "failed_count": n, "skipped_count": n,
      "total_count": n, "success_rate": f,
      "counts": {"total": n, "passed": n, "failed": n, "skipped": n},
      "test_cases": [{"name": "unlink/14.t::1", "status": "PASSED|FAILED|SKIPPED"}],
      "known_failures": {"file": "...", "known_cases": [],
                         "new_cases": [], "stale_entries": []}
    }

pjdfstest cases are shell scripts under <prefix>/tests/ that emit TAP from
tests/misc.sh. `prove -v` runs each one directly from --mount, without an
extra scratch directory: dirgen_max builds a PATH_MAX - 1 relative path, so
any additional mount-relative prefix would push the resolved absolute path
past the filesystem's PATH_MAX byte limit. Curation lives in
suites/pjdfstest/<suite> (one <family>/<NN>.t per
line). Case names are "<relative test path>::<TAP number>" so a failing
assertion is addressable without the full log.

A case marked "# TODO" is an expected failure and is reported as SKIPPED:
prove counts it as a pass and Curvine's known-failure policy treats it the
same way.

Failures listed in suites/pjdfstest/known-failures.txt are accepted
(product-visible FUSE semantics), so the exit code stays 0 for them; any
unlisted failure is a new regression and exits 1, mirroring the xfstests
baseline. Baseline entries keep status FAILED in test_cases so the evidence
stays complete. An environment problem (no prove, no pinned tree, no
curation) reports status "error" instead of pretending every case failed.
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

TOOL = "pjdfstest"
REPO_ROOT = Path(__file__).resolve().parents[2]
CURATION_DIR = REPO_ROOT / "suites" / TOOL
KNOWN = REPO_ROOT / "suites" / TOOL / "known-failures.txt"

CASE_RE = re.compile(r"^[A-Za-z0-9_.-]+/[0-9]+\.t$")
CASE_ID_RE = re.compile(r"^[A-Za-z0-9_.-]+/[0-9]+\.t::[0-9]+$")
TAP_RE = re.compile(r"^(not )?ok[ \t]+([0-9]+)\b(.*)$")


class CurationError(Exception):
    pass


def load_curation(name, directory=CURATION_DIR):
    """Read the frozen test list; one <family>/<NN>.t per line, '#' comments."""
    path = directory / name
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise CurationError("cannot read curation %s: %s" % (path, exc))
    tests = []
    for number, raw in enumerate(lines, 1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        if len(line.split()) != 1 or not CASE_RE.match(line):
            raise CurationError("%s:%d: expected one <family>/<NN>.t, got %r"
                                % (path, number, raw.strip()))
        if line not in tests:
            tests.append(line)
    if not tests:
        raise CurationError("%s: empty curation" % path)
    return tests


def parse_tap(text, name):
    """Turn one .t file's TAP stream into named cases.

    tests/misc.sh emits `ok <n>`, `ok <n> # TODO ...`, `not ok <n> - ...`
    and `not ok <n> # TODO ...`. TODO failures are expected by upstream.
    """
    cases = {}
    for line in text.splitlines():
        match = TAP_RE.match(line.strip())
        if not match:
            continue
        failed, number, rest = match.groups()
        directive = "#" in rest
        if failed and directive and "TODO" in rest.upper():
            status = "SKIPPED"
        elif failed:
            status = "FAILED"
        elif directive and "TODO" in rest.upper():
            status = "SKIPPED"
        else:
            status = "PASSED"
        cases[int(number)] = status
    if not cases:
        # A .t that died before emitting TAP must not disappear from the
        # report; the log carries the stderr that explains why.
        return [{"name": "%s::0" % name, "status": "FAILED"}]
    return [{"name": "%s::%d" % (name, number), "status": cases[number]}
            for number in sorted(cases)]


def counts_of(cases):
    counts = {"total": len(cases), "passed": 0, "failed": 0, "skipped": 0}
    for case in cases:
        counts[case["status"].lower()] += 1
    return counts


def payload_for(name, cases, status, return_code, log_file, error=None):
    counts = counts_of(cases)
    # Same denominator as the LTP and xfstests payloads: percentage of all
    # reported cases, including SKIPPED/TODO ones.
    rate = counts["passed"] / counts["total"] * 100.0 if counts["total"] else 0.0
    payload = {
        "tool": TOOL,
        "suite": name,
        "status": status,
        "return_code": return_code,
        "log_file": str(log_file),
        "passed_count": counts["passed"],
        "failed_count": counts["failed"],
        "skipped_count": counts["skipped"],
        "total_count": counts["total"],
        "success_rate": round(rate, 2),
        "counts": counts,
        "test_cases": cases,
    }
    if error:
        payload["error"] = error
    if status == "timed_out":
        payload["timed_out"] = True
    return payload


def load_known_failures(path=KNOWN):
    """Read the accepted-failure baseline; one <file>[::<n>] per line.

    A missing file means no baseline: every failure counts as new. Blank
    lines and '#' comments are ignored, same as the curation file.
    """
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return set()
    except OSError as exc:
        raise CurationError("cannot read known failures %s: %s" % (path, exc))
    known = set()
    for number, raw in enumerate(lines, 1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        if len(line.split()) != 1 or not (CASE_RE.match(line)
                                          or CASE_ID_RE.match(line)):
            raise CurationError("%s:%d: expected one <file>[::<n>], got %r"
                                % (path, number, raw.strip()))
        known.add(line)
    return known


def _baseline_key(case_name, known):
    """Return the baseline entry covering this case, if any."""
    if case_name in known:
        return case_name
    # A file-level entry covers every assertion in that .t.
    file_name = case_name.split("::", 1)[0]
    return file_name if file_name in known else None


def classify_failures(cases, known):
    """Split failed cases into accepted (baseline) and new ones."""
    failed = sorted(case["name"] for case in cases
                    if case.get("status") == "FAILED")
    accepted = [name for name in failed if _baseline_key(name, known)]
    new = [name for name in failed if not _baseline_key(name, known)]
    used = {_baseline_key(name, known) for name in accepted}
    return {"known_cases": accepted, "new_cases": new,
            "stale_entries": sorted(known - used)}


def suite_exit_code(payload):
    """Red only for new failures; baseline entries keep the lane green."""
    if payload["status"] in ("error", "timed_out"):
        return 1
    known = payload.get("known_failures") or {}
    return 1 if known.get("new_cases") else 0


def emit(payload, json_path):
    if json_path:
        Path(json_path).write_text(json.dumps(payload, indent=2) + "\n",
                                  encoding="utf-8")
        print("[cvtest] JSON written to %s" % json_path)
    counts = payload["counts"]
    print("[cvtest] %s: %d passed, %d failed, %d skipped (%.2f%%) rc=%d"
          % (payload["suite"], counts["passed"], counts["failed"],
             counts["skipped"], payload["success_rate"], payload["return_code"]))
    blocked = payload.get("known_failures") or {}
    if blocked.get("known_cases") or blocked.get("new_cases") or blocked.get("stale_entries"):
        print("[cvtest] %s: %d known, %d new, %d stale baseline entries"
              % (payload["suite"], len(blocked.get("known_cases", [])),
                 len(blocked.get("new_cases", [])),
                 len(blocked.get("stale_entries", []))))


def run_suite(args):
    """Run the curated suite; returns (payload, exit_code)."""
    _, _, name = args.suite.partition(":")
    if not name:
        name = args.suite
    prefix = Path(args.pjdfstest)
    log_file = Path(args.log or tempfile.mktemp(prefix="cvtest-pjdfstest-", suffix=".log"))
    log_file.parent.mkdir(parents=True, exist_ok=True)
    logs = []
    cases = []
    status = "completed"
    return_code = 0
    error = None

    if not os.path.isdir(args.mount):
        return payload_for(name, [], "error", 2, log_file,
                           "mount point %s is not a directory" % args.mount), 2
    if not shutil.which("prove"):
        return payload_for(name, [], "error", 2, log_file,
                           "prove not found (perl TAP::Harness required)"), 2
    if not (prefix / "pjdfstest").is_file() or not os.access(prefix / "pjdfstest", os.X_OK):
        return payload_for(name, [], "error", 2, log_file,
                           "pjdfstest not found at %s (run tools/pjdfstest/install-pjdfstest.sh)"
                           % prefix), 2
    if not (prefix / "tests" / "conf").is_file():
        return payload_for(name, [], "error", 2, log_file,
                           "tests/conf not found under %s" % prefix), 2
    try:
        tests = load_curation(name)
        known = load_known_failures(getattr(args, "known_failures", KNOWN))
    except CurationError as exc:
        return payload_for(name, [], "error", 2, log_file, str(exc)), 2

    # prove must run from inside the filesystem under test: the .t scripts
    # create their namegen files in the current directory. Use --mount itself
    # so dirgen_max's PATH_MAX - 1 relative path resolves to exactly PATH_MAX
    # bytes in the namespace; a nested scratch directory would add a prefix
    # and make every PATH_MAX-boundary case fail with ENAMETOOLONG.
    workdir = Path(args.mount)
    deadline = time.monotonic() + args.timeout if args.timeout else None

    try:
        for rel in tests:
            path = prefix / "tests" / rel
            if not path.is_file():
                cases.append({"name": "%s::0" % rel, "status": "FAILED"})
                logs.append("[cvtest] %s: missing test file %s" % (rel, path))
                continue
            remaining = deadline - time.monotonic() if deadline else None
            if remaining is not None and remaining <= 0:
                status = "timed_out"
                return_code = 124
                break
            cmd = ["prove", "-v", str(path)]
            logs.append("[cvtest] cd %s && %s" % (workdir, " ".join(cmd)))
            try:
                proc = subprocess.run(cmd, cwd=str(workdir), env=dict(os.environ),
                                      stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                      text=True, timeout=remaining, check=False)
                output = proc.stdout
            except subprocess.TimeoutExpired as exc:
                output = exc.stdout or ""
                if isinstance(output, bytes):
                    output = output.decode("utf-8", "replace")
                status = "timed_out"
                return_code = 124
                logs.append(output)
                break
            logs.append(output)
            cases.extend(parse_tap(output, rel))
    finally:
        log_file.write_text("\n".join(logs) + "\n", encoding="utf-8")

    counts = counts_of(cases)
    if status == "timed_out":
        pass
    elif counts["failed"]:
        status = "completed_with_failures"
        return_code = 1
    payload = payload_for(name, cases, status, return_code, log_file, error)
    payload["known_failures"] = dict(
        file=str(getattr(args, "known_failures", KNOWN)),
        **classify_failures(cases, known))
    # Baseline entries stay FAILED in test_cases (complete evidence) but do
    # not decide the gate; only unlisted failures do.
    return payload, suite_exit_code(payload)


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--suite", required=True, help="pjdfstest:<name>")
    ap.add_argument("--mount", required=True, help="Curvine FUSE mount point")
    ap.add_argument("--pjdfstest", default="/opt/pjdfstest",
                    help="pinned pjdfstest prefix (default /opt/pjdfstest)")
    ap.add_argument("--json", help="write results JSON here")
    ap.add_argument("--log", help="combined TAP log path")
    ap.add_argument("--timeout", type=int, default=0,
                    help="overall deadline in seconds (0 disables it)")
    ap.add_argument("--known-failures", default=str(KNOWN),
                    help="accepted-failure baseline (default suites/pjdfstest/known-failures.txt)")
    args = ap.parse_args()
    tool = args.suite.partition(":")[0]
    if tool not in (TOOL, ""):
        print("cvtest: unknown tool %r (expected pjdfstest:<suite>)" % tool,
              file=sys.stderr)
        return 2
    payload, code = run_suite(args)
    emit(payload, args.json)
    return code


if __name__ == "__main__":
    sys.exit(main())
