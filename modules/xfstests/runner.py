#!/usr/bin/env python3
"""Run the curated xfstests generic group against a Curvine FUSE mount.

This is the xfstests module runner, wired into `./cvtest run --suite
xfstests:<suite>` and also callable directly by the lane through `run_suite()`;
the JSON payload follows the shape cvtest already writes for LTP:

    {
      "tool": "xfstests", "suite": "xfstests:generic",
      "status": "completed|completed_with_failures|timed_out|error",
      "return_code": n, "log_file": "...", "duration_ms": n,
      "passed_count": n, "failed_count": n, "skipped_count": n,
      "total_count": n, "success_rate": f,
      "counts": {"total": n, "passed": n, "failed": n, "skipped": n},
      "test_cases": [{"name": "generic/001", "status": "PASSED|FAILED|SKIPPED"}],
      "known_failures": {"file": "...", "known_cases": [],
                         "new_cases": [], "stale_entries": []}
    }

`success_rate` is the LTP payload's percentage (0..100); the lane converts
`counts` into run.json's 0..1 `success_rate`. A test that xfstests itself
could not start (no ./check, no mount, empty curation) reports status
"error" with an `error` field instead of pretending every test failed.

Curation is frozen in suites/xfstests/generic-fuse.txt; the rule that produced
it lives in suites/xfstests/fuse-exclude.txt and is re-implemented here by
`select_generic_tests()` (`--list --filter`), so the list can be audited and
regenerated against an installed tree.

Failures listed in suites/xfstests/known-failures.txt are accepted
(product-visible FUSE semantics), so the exit code stays 0 for them; any
unlisted failure is a new regression and exits 1, mirroring the nextest
baseline (tools/known_failures.py).
"""

import argparse
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

TOOL = "xfstests"
DEFAULT_SUITE = "xfstests:generic"
REPO_ROOT = Path(__file__).resolve().parents[2]
CURATION = REPO_ROOT / "suites" / "xfstests" / "generic-fuse.txt"
RULES = REPO_ROOT / "suites" / "xfstests" / "fuse-exclude.txt"
KNOWN = REPO_ROOT / "suites" / "xfstests" / "known-failures.txt"

TEST_RE = re.compile(r"^generic/(\d+)$")
BEGIN_RE = re.compile(r"^[ \t]*_begin_fstest[ \t]+([^\n]*)", re.MULTILINE)
REQUIRE_RE = re.compile(r"_require_[a-z0-9_]+")
COMMAND_RE = re.compile(r'_require_xfs_io_command\s+"([^"]*)"')
RAN_RE = re.compile(r"^Ran:\s*(.*)$")
NOTRUN_RE = re.compile(r"^Not run:\s*(.*)$")
FAILURES_RE = re.compile(r"^Failures:\s*(.*)$")
PASSED_ALL_RE = re.compile(r"^Passed all \d+ tests?\b")
FAILED_N_RE = re.compile(r"^Failed \d+ of \d+ tests?\b")
TEST_LINE_RE = re.compile(r"^(generic/\d+)\s*(.*)$")
MARK_FAILED = "[failed"
MARK_CORE = "[dumped core]"
MARK_NOTRUN = "[not run]"
# `./check` prints this instead of a timing line when a test's output does not
# match; without the final `Failures:` summary (interrupted run) it is the only
# evidence the test did not pass.
MARK_MISMATCH = "output mismatch"
MARK_EXPUNGED = "[expunged]"
RULE_KINDS = ("group", "require", "command", "test")


class CurationError(Exception):
    pass


def _read(path):
    with open(str(path), "r", encoding="utf-8") as handle:
        return handle.read()


def _tokens(text):
    """Return the generic/NNN tokens of a whitespace-separated list."""
    return [token for token in text.split() if TEST_RE.match(token)]


def _sort_key(name):
    match = TEST_RE.match(name)
    return (0, int(match.group(1))) if match else (1, name)


def _canonical(name):
    """Return generic/NNN with zero padding, as xfstests names its files."""
    match = TEST_RE.match(name)
    return "generic/%03d" % int(match.group(1)) if match else name


def load_curation(path=CURATION):
    """Read the frozen test list; one generic/NNN per line, '#' comments."""
    tests = []
    try:
        lines = _read(path).splitlines()
    except OSError as exc:
        raise CurationError("cannot read curation %s: %s" % (path, exc))
    for number, raw in enumerate(lines, 1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        if len(line.split()) != 1 or not TEST_RE.match(line):
            raise CurationError("%s:%d: expected one generic/NNN, got %r"
                                % (path, number, raw.strip()))
        tests.append(_canonical(line))
    return sorted(set(tests), key=_sort_key)


def load_known_failures(path=KNOWN):
    """Read the accepted-failure baseline; one generic/NNN per line.

    A missing file means no baseline: every failure counts as new. Blank
    lines and '#' comments are ignored, same as the curation file.
    """
    try:
        lines = _read(path).splitlines()
    except FileNotFoundError:
        return set()
    except OSError as exc:
        raise CurationError("cannot read known failures %s: %s" % (path, exc))
    known = set()
    for number, raw in enumerate(lines, 1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        if len(line.split()) != 1 or not TEST_RE.match(line):
            raise CurationError("%s:%d: expected one generic/NNN, got %r"
                                % (path, number, raw.strip()))
        known.add(_canonical(line))
    return known


def classify_failures(payload, known):
    """Split failed cases into accepted (baseline) and new ones."""
    failed = [case["name"] for case in payload.get("test_cases", [])
              if case.get("status") == "FAILED"]
    accepted = sorted((name for name in failed if name in known), key=_sort_key)
    new = sorted((name for name in failed if name not in known), key=_sort_key)
    stale = sorted(known - set(failed), key=_sort_key)
    return {"known_cases": accepted, "new_cases": new, "stale_entries": stale}


def suite_exit_code(payload):
    """Red only for new failures; baseline entries keep the lane green."""
    if payload.get("status") in ("error", "timed_out"):
        return 1
    known = payload.get("known_failures") or {}
    return 1 if known.get("new_cases") else 0


def load_rules(path=RULES):
    """Read fuse-exclude.txt into {kind: set(values)}."""
    rules = {kind: set() for kind in RULE_KINDS}
    try:
        lines = _read(path).splitlines()
    except OSError as exc:
        raise CurationError("cannot read rules %s: %s" % (path, exc))
    for number, raw in enumerate(lines, 1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) != 2 or parts[0] not in rules:
            raise CurationError("%s:%d: expected '<kind> <value>', got %r"
                                % (path, number, raw.strip()))
        kind, value = parts[0], parts[1].strip()
        if kind == "test" and not TEST_RE.match(value):
            raise CurationError("%s:%d: %r is not generic/NNN" % (path, number, value))
        if not value:
            raise CurationError("%s:%d: empty value" % (path, number))
        rules[kind].add(_canonical(value) if kind == "test" else value)
    return rules


def _generic_tests(root):
    directory = Path(root) / "tests" / "generic"
    try:
        names = os.listdir(str(directory))
    except OSError as exc:
        raise CurationError("cannot read %s: %s" % (directory, exc))
    return sorted(("generic/%03d" % int(name) for name in names
                   if name.isdigit()), key=_sort_key)


def _test_metadata(root, test):
    path = Path(root) / "tests" / ("generic/%03d" % int(test.split("/", 1)[1]))
    try:
        text = _read(path)
    except OSError:
        return None
    match = BEGIN_RE.search(text)
    if not match:
        return None
    tags = set(match.group(1).split())
    requires = set(REQUIRE_RE.findall(text))
    commands = {value.split()[0] for value in COMMAND_RE.findall(text) if value.split()}
    return tags, requires, commands


def select_generic_tests(root, rules):
    """Apply fuse-exclude.txt to tests/generic of an xfstests tree.

    This is the rule the frozen list was generated with: keep a test only when
    none of its group tags, _require_* helpers or requested xfs_io commands is
    excluded, and it is not named explicitly.
    """
    kept = []
    for test in _generic_tests(root):
        if test in rules["test"]:
            continue
        meta = _test_metadata(root, test)
        if meta is None:
            continue
        tags, requires, commands = meta
        if tags & rules["group"]:
            continue
        if requires & rules["require"]:
            continue
        if commands & rules["command"]:
            continue
        kept.append(test)
    return kept


def parse_check_log(text, return_code=0, fallback="xfstests/run"):
    """Parse `./check` output into {test name: PASSED|FAILED|SKIPPED}.

    The per-section summary is authoritative: `Ran:` lists tests that really
    started, `Failures:` the ones that failed, `Not run:` the ones skipped by
    a _notrun (including a test binary the build did not produce, which
    xfstests reports as "[not run] ... not built"). Per-test lines are a
    fallback for a run that died before printing the summary. A nonzero exit
    with nothing parsable produces one synthetic FAILED case so the lane does
    not report an empty suite as a pass.
    """
    ran, failed, not_run = [], [], []
    saw_summary = False
    per_test = {}
    for line in str(text or "").splitlines():
        stripped = line.strip()
        match = RAN_RE.match(stripped)
        if match:
            ran.extend(_tokens(match.group(1)))
            saw_summary = True
            continue
        match = NOTRUN_RE.match(stripped)
        if match:
            not_run.extend(_tokens(match.group(1)))
            saw_summary = True
            continue
        match = FAILURES_RE.match(stripped)
        if match:
            failed.extend(_tokens(match.group(1)))
            saw_summary = True
            continue
        if PASSED_ALL_RE.match(stripped) or FAILED_N_RE.match(stripped):
            saw_summary = True
            continue
        match = TEST_LINE_RE.match(line)
        if match:
            per_test.setdefault(match.group(1), match.group(2))

    cases = {}
    for name in ran:
        cases[name] = "PASSED"
    for name in failed:
        cases[name] = "FAILED"
    for name in not_run:
        cases[name] = "SKIPPED"
    for name, rest in per_test.items():
        if MARK_EXPUNGED in rest:
            continue
        if MARK_NOTRUN in rest:
            cases[name] = "SKIPPED"
        elif (MARK_FAILED in rest or MARK_CORE in rest
              or MARK_MISMATCH in rest):
            cases[name] = "FAILED"
        elif not rest.strip() or rest.startswith("[cvtest]"):
            # A bare name is the test `./check` was running when it was
            # interrupted; the runner's own summary can land on that line.
            # Neither may read as a pass.
            cases[name] = "FAILED"
        else:
            cases.setdefault(name, "PASSED")
    if not saw_summary and not cases:
        for name in _tokens(str(text or "")):
            cases.setdefault(name, "PASSED")
    if not cases and return_code not in (0, None):
        cases[fallback] = "FAILED"
    return {name: cases[name] for name in sorted(cases, key=_sort_key)}


def _duration_ms(started):
    return int((time.monotonic() - started) * 1000)


def build_payload(suite, cases, return_code, log_path=None, duration_ms=0,
                  timed_out=False, error=None, tool_version=None):
    """Shape a parse result into the cvtest per-suite JSON payload."""
    ordered = sorted(cases.items(), key=lambda item: _sort_key(item[0]))
    passed = sum(1 for _, status in ordered if status == "PASSED")
    failed = sum(1 for _, status in ordered if status == "FAILED")
    skipped = sum(1 for _, status in ordered if status == "SKIPPED")
    total = passed + failed + skipped
    if error:
        status = "error"
    elif timed_out:
        status = "timed_out"
    elif failed:
        status = "completed_with_failures"
    else:
        status = "completed"
    payload = {
        "tool": TOOL,
        "suite": suite,
        "status": status,
        "return_code": return_code,
        "log_file": str(log_path) if log_path else None,
        "duration_ms": duration_ms,
        "passed_count": passed,
        "failed_count": failed,
        "skipped_count": skipped,
        "total_count": total,
        "success_rate": round(passed / total * 100.0, 2) if total else 0.0,
        "counts": {
            "total": total,
            "passed": passed,
            "failed": failed,
            "skipped": skipped,
        },
        "test_cases": [{"name": name, "status": status}
                       for name, status in ordered],
    }
    if timed_out:
        payload["timed_out"] = True
    if error:
        payload["error"] = error
    if tool_version:
        payload["tool_version"] = tool_version
    return payload


def mount_layout(mount, scratch=None):
    """Disjoint TEST_DIR and SCRATCH_MNT directories on the same FUSE mount.

    Two mounts of the Curvine namespace expose the same tree, so files a test
    creates under TEST_DIR also show up at SCRATCH_MNT. Keeping both under the
    single deploy mount makes the trees disjoint while staying on one
    filesystem.
    """
    root = Path(mount)
    test_dir = root / "xfstests" / "test"
    scratch_dir = Path(scratch) if scratch else root / "xfstests" / "scratch"
    return test_dir, scratch_dir


def write_local_config(mount, scratch, fuse_subtype, mount_options):
    """Return a local.config xfstests sources through HOST_OPTIONS.

    The install prefix may be read-only in a container, so the config lives in
    the run directory instead of $XFSTESTS/local.config. TEST_DEV/SCRATCH_DEV
    are dummy tags: for FSTYP=fuse xfstests mounts through
    mount -t fuse<FUSE_SUBTYP>, i.e. /sbin/mount.fuse<subtype> supplied by the
    container image.
    """
    options = mount_options or "-oallow_other,default_permissions"
    lines = ["# generated by modules/xfstests/runner.py",
             "export TEST_DEV=non1",
             "export SCRATCH_DEV=non2"]
    for name, value in (
            ("TEST_DIR", mount), ("SCRATCH_MNT", scratch),
            ("FSTYP", "fuse"), ("FUSE_SUBTYP", fuse_subtype),
            ("FUSE_MOUNT_OPTIONS", options),
            ("TEST_FS_MOUNT_OPTS", options)):
        lines.append("export %s=%s" % (name, shlex.quote(str(value))))
    return lines


def build_env(root, config_path, result_base):
    env = dict(os.environ)
    env["HOST_OPTIONS"] = str(config_path)
    env["RESULT_BASE"] = str(result_base)
    env["LANG"] = "C"
    env["LC_ALL"] = "C"
    env["PATH"] = "%s:%s" % (root, env.get("PATH", "/usr/bin:/bin"))
    return env


class _Deadline:
    """Kill the xfstests process group at the deadline, then escalate."""

    def __init__(self, proc, seconds, grace=15):
        self.expired = False
        self._proc = proc
        self._grace = grace
        self._timer = None
        self._kill_timer = None
        if seconds:
            self._timer = threading.Timer(seconds, self._expire)
            self._timer.daemon = True
            self._timer.start()

    def _expire(self):
        self.expired = True
        try:
            os.killpg(self._proc.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            return
        self._kill_timer = threading.Timer(self._grace, self._kill)
        self._kill_timer.daemon = True
        self._kill_timer.start()

    def _kill(self):
        try:
            os.killpg(self._proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass

    def cancel(self):
        for timer in (self._timer, self._kill_timer):
            if timer:
                timer.cancel()


def _shared_log(log_path):
    """True when log_path is this process's own stdout.

    cvdeploy points the suite's stdout at run.log and also passes the same
    path as --log. Opening it "w" there truncates the wrapper's preamble and
    races the append-mode fd cvdeploy keeps; writing twice duplicates every
    line. In that case stdout alone is the log.
    """
    try:
        return os.path.samestat(os.fstat(sys.stdout.fileno()), os.stat(str(log_path)))
    except (OSError, ValueError):
        return False


def run_check(root, tests, env, log_path, timeout=0):
    """Run ./check for the given tests; return (return_code, timed_out).

    xfstests must run from its own tree (check uses `here=$(pwd)`), so the
    child's cwd is the install prefix. Output is streamed into log_path.
    """
    cmd = ["./check"] + list(tests)
    shared = _shared_log(log_path)
    handle = (sys.stdout if shared
              else open(str(log_path), "w", encoding="utf-8"))
    try:
        proc = subprocess.Popen(
            cmd, cwd=str(root), env=env, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, start_new_session=True)
        deadline = _Deadline(proc, timeout)
        try:
            for line in proc.stdout:
                handle.write(line)
                handle.flush()
                if not shared:
                    sys.stdout.write(line)
                    sys.stdout.flush()
            return_code = proc.wait()
        finally:
            deadline.cancel()
    finally:
        if not shared:
            handle.close()
    if deadline.expired:
        return 124, True
    return return_code, False


def tool_version(root):
    """Read the installer's version marker, if any."""
    try:
        text = _read(Path(root) / ".cvtest-xfstests-version").strip()
    except OSError:
        return None
    return text or None


def run_suite(args):
    """Run one curated xfstests suite; return (payload, exit_code)."""
    suite = args.suite or DEFAULT_SUITE
    root = Path(args.xfstests)
    mount = Path(args.mount)
    log_path = Path(args.log) if args.log else Path(
        tempfile.mkdtemp(prefix="cvtest-xfstests-")) / "check.log"
    started = time.monotonic()

    def failed(message, return_code=2):
        payload = build_payload(suite, {}, return_code, log_path,
                                _duration_ms(started), error=message)
        _write_json(args.json, payload)
        print("[cvtest] xfstests: %s" % message, file=sys.stderr)
        return payload, 2

    if not os.access(str(root / "check"), os.X_OK):
        return failed("check not executable at %s "
                      "(run tools/xfstests/install-xfstests.sh %s)"
                      % (root / "check", root), 127)
    if not mount.is_dir():
        return failed("mount point %s is not a directory" % mount)
    if args.timeout < 0:
        return failed("--timeout must be >= 0 (0 disables the deadline)")

    try:
        known = load_known_failures(args.known_failures)
    except CurationError as exc:
        return failed(str(exc))

    if args.filter:
        try:
            tests = select_generic_tests(root, load_rules(args.rules))
        except CurationError as exc:
            return failed(str(exc))
    else:
        try:
            tests = load_curation(args.config)
        except CurationError as exc:
            return failed(str(exc))
    present = [test for test in tests if (root / "tests" / test).is_file()]
    kept = set(present)
    missing = [test for test in tests if test not in kept]
    for test in missing:
        print("[cvtest] xfstests: %s is not in %s, skipping" % (test, root),
              file=sys.stderr)
    if not present:
        return failed("curation selected no tests present under %s" % root)

    scratch = Path(args.scratch) if args.scratch else None
    test_dir, scratch = mount_layout(mount, scratch)
    try:
        for path in (test_dir, scratch):
            path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return failed("cannot create %s: %s" % (path, exc))
    if args.json:
        run_dir = Path(args.json).resolve().parent
    else:
        run_dir = Path(tempfile.mkdtemp(prefix="cvtest-xfstests-"))
    config_path = run_dir / ("xfstests-%s.config" % _slug(suite))
    try:
        config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text(
            "\n".join(write_local_config(test_dir, scratch, args.fuse_subtype,
                                         args.mount_options)) + "\n",
            encoding="utf-8")
    except OSError as exc:
        return failed("cannot write %s: %s" % (config_path, exc))

    env = build_env(root, config_path, run_dir / "xfstests-results")
    print("[cvtest] xfstests %s: %d tests from %s"
          % (suite, len(present), "rules" if args.filter else args.config),
          flush=True)
    return_code, timed_out = run_check(root, present, env, log_path, args.timeout)
    try:
        text = _read(log_path)
    except OSError:
        text = ""
    cases = parse_check_log(text, return_code)
    payload = build_payload(suite, cases, return_code, log_path,
                            _duration_ms(started), timed_out=timed_out,
                            tool_version=tool_version(root))
    payload["known_failures"] = dict(
        file=str(args.known_failures), **classify_failures(payload, known))
    _write_json(args.json, payload)
    print("[cvtest] %s: %d passed, %d failed, %d skipped (rc=%d)"
          % (suite, payload["counts"]["passed"], payload["counts"]["failed"],
             payload["counts"]["skipped"], return_code))
    blocked = payload["known_failures"]
    if blocked["known_cases"] or blocked["new_cases"]:
        print("[cvtest] %s: %d known, %d new, %d stale baseline entries"
              % (suite, len(blocked["known_cases"]), len(blocked["new_cases"]),
                 len(blocked["stale_entries"])))
    if args.json:
        print("[cvtest] JSON written to %s" % args.json)
    return payload, suite_exit_code(payload)


def _slug(value):
    return re.sub(r"[^a-z0-9._-]+", "-", str(value).lower()).strip("-._") or "suite"


def _write_json(path, payload):
    if not path:
        return
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Run curated xfstests generic tests on a FUSE mount.")
    parser.add_argument("--xfstests", default=os.environ.get("XFSTESTS", "/opt/xfstests"),
                        help="xfstests install prefix (default /opt/xfstests)")
    parser.add_argument("--mount", default=os.environ.get("XFSTESTS_TEST_DIR"),
                        help="root of the mounted Curvine FUSE filesystem; "
                             "TEST_DIR defaults to <mount>/xfstests/test")
    parser.add_argument("--scratch", default=os.environ.get("XFSTESTS_SCRATCH_MNT"),
                        help="explicit scratch directory (default "
                             "<mount>/xfstests/scratch)")
    parser.add_argument("--suite", default=DEFAULT_SUITE,
                        help="cvtest suite id (default %s)" % DEFAULT_SUITE)
    parser.add_argument("--config", default=str(CURATION),
                        help="curated test list (default suites/xfstests/generic-fuse.txt)")
    parser.add_argument("--rules", default=str(RULES),
                        help="exclusion rules for --filter (default suites/xfstests/fuse-exclude.txt)")
    parser.add_argument("--known-failures", default=str(KNOWN),
                        help="accepted-failure baseline, one generic/NNN per line "
                             "(default suites/xfstests/known-failures.txt; a missing "
                             "file means every failure is new)")
    parser.add_argument("--filter", action="store_true",
                        help="derive the test list from the installed tree and --rules")
    parser.add_argument("--list", action="store_true",
                        help="print the selected test ids and exit")
    parser.add_argument("--fuse-subtype", default=".curvine",
                        help="FUSE_SUBTYP, i.e. /sbin/mount.fuse<subtype> (default .curvine)")
    parser.add_argument("--mount-options", default="-oallow_other,default_permissions",
                        help="mount options handed to the FUSE mount helper")
    parser.add_argument("--json", help="write the payload to this path")
    parser.add_argument("--log", help="write the ./check log to this path")
    parser.add_argument("--timeout", type=int, default=0,
                        help="kill ./check after N seconds (0 disables)")
    args = parser.parse_args(argv)

    if args.list:
        try:
            tests = (select_generic_tests(args.xfstests, load_rules(args.rules))
                     if args.filter else load_curation(args.config))
        except CurationError as exc:
            print("cvtest: xfstests: %s" % exc, file=sys.stderr)
            return 2
        for test in tests:
            print(test)
        return 0
    if not args.mount:
        parser.error("--mount is required (directory of the Curvine FUSE mount)")
    _, exit_code = run_suite(args)
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
