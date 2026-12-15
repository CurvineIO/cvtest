#!/usr/bin/env python3
"""Copy the newest completed nightly evidence from the cloud host.

Only the small JSON evidence and the rendered public draft are copied; logs,
caches and build artifacts stay on the host. The mirror is the input for the
agent attribution loop and for the fallback publisher. A mirror marked complete
is never overwritten, so a later fetch cannot race an analysis in progress.

Environment:
    NIGHTLY_HOST         ssh alias of the nightly host, default cv103
    NIGHTLY_REMOTE_RUNS  remote runs root, default /data/data1/cvtest-nightly-runs
    NIGHTLY_MIRROR       local mirror root, default /data/cvtest-nightly-mirror

Usage:
    python3 tools/nightly/fetch_night.py [--stamp 20261213T183326Z] [--force]
"""

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
from datetime import datetime, timezone
from pathlib import Path

RUN_DIR_RE = re.compile(r"\d{8}T\d{6}Z")
TOP_FILES = ("nightly.json", "lane.json", "plan.json", "aggregate.json",
             "public-report.md", "public-report.json")
# result.json is the per-suite evidence the renderer reads for known/new
# classification (xfstests keeps it inside result.json; other tools beside it).
JOB_FILES = ("run.json", "result.json", "known_failures.json",
             "test_summary.json", "error_candidates.json")
MAX_JOB_FILE = "4M"
SSH_OPTS = ("-o", "BatchMode=yes", "-o", "ConnectTimeout=15")


class FetchError(Exception):
    pass


def ssh(host, command):
    try:
        proc = subprocess.run(
            ["ssh"] + list(SSH_OPTS) + [host, command],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except OSError as exc:
        raise FetchError("cannot run ssh: %s" % exc)
    if proc.returncode != 0:
        raise FetchError("ssh %s failed (%d): %s"
                         % (host, proc.returncode,
                            (proc.stderr or proc.stdout).decode("utf-8", "replace").strip()))
    return proc.stdout.decode("utf-8", "replace")


def list_stamps(host, remote_runs):
    out = ssh(host, "ls -1 %s" % shlex.quote(remote_runs))
    stamps = [line.strip() for line in out.splitlines()
              if RUN_DIR_RE.fullmatch(line.strip())]
    return sorted(stamps, reverse=True)


def pick_latest(stamps, complete):
    """Return the newest stamp whose predicate reports a finished night."""
    for stamp in stamps:
        if complete(stamp):
            return stamp
    return None


def is_complete_remote(host, remote_runs, stamp):
    path = os.path.join(remote_runs, stamp)
    command = ("test -f %s && test -f %s && test -d %s"
               % (shlex.quote(os.path.join(path, "nightly.json")),
                  shlex.quote(os.path.join(path, "public-report.md")),
                  shlex.quote(os.path.join(path, "jobs"))))
    try:
        ssh(host, command)
    except FetchError:
        return False
    return True


def tar_command(remote_runs, stamp):
    path = os.path.join(remote_runs, stamp)
    find = ("find jobs -type f -size -%s \\( %s \\)"
            % (MAX_JOB_FILE,
               " -o ".join("-name %s" % name for name in JOB_FILES)))
    return "cd %s && tar czf - %s $(%s)" % (
        shlex.quote(path), " ".join(TOP_FILES), find)


def safe_members(tar):
    for member in tar.getmembers():
        parts = Path(member.name).parts
        if member.name.startswith("/") or ".." in parts:
            raise FetchError("unsafe archive member: %s" % member.name)


def download(host, remote_runs, stamp, dest):
    command = tar_command(remote_runs, stamp)
    try:
        proc = subprocess.Popen(
            ["ssh"] + list(SSH_OPTS) + [host, command],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except OSError as exc:
        raise FetchError("cannot run ssh: %s" % exc)
    with open(dest, "wb") as handle:
        shutil.copyfileobj(proc.stdout, handle)
    stderr = proc.stderr.read().decode("utf-8", "replace").strip()
    proc.stderr.close()
    if proc.wait() != 0:
        raise FetchError("ssh %s failed (%d): %s"
                         % (host, proc.returncode, stderr))


def night_age_hours(root):
    try:
        with open(os.path.join(root, "aggregate.json"), "r", encoding="utf-8") as handle:
            started = json.load(handle).get("started_at")
    except (OSError, ValueError) as exc:
        raise FetchError("unreadable aggregate.json: %s" % exc)
    if not isinstance(started, str):
        raise FetchError("aggregate.json has no started_at")
    try:
        when = datetime.fromisoformat(started.replace("Z", "+00:00"))
    except ValueError as exc:
        raise FetchError("invalid started_at %r: %s" % (started, exc))
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - when).total_seconds() / 3600.0


def verify_fresh(root, stamp, max_age_hours):
    if max_age_hours <= 0:
        return
    age = night_age_hours(root)
    if age > max_age_hours:
        raise FetchError("night %s started %.1fh ago; refusing stale evidence"
                         % (stamp, age))


def verify_tree(root, stamp):
    nightly_path = os.path.join(root, "nightly.json")
    try:
        with open(nightly_path, "r", encoding="utf-8") as handle:
            nightly = json.load(handle)
    except (OSError, ValueError) as exc:
        raise FetchError("unreadable nightly.json: %s" % exc)
    if nightly.get("report_rc") != 0:
        raise FetchError("night %s did not render a report (report_rc=%r)"
                         % (stamp, nightly.get("report_rc")))
    for name in ("nightly.json", "aggregate.json",
                 "public-report.md", "public-report.json"):
        if not os.path.isfile(os.path.join(root, name)):
            raise FetchError("night %s is missing %s" % (stamp, name))
    jobs = os.path.join(root, "jobs")
    if not os.path.isdir(jobs) or not os.listdir(jobs):
        raise FetchError("night %s has no job evidence" % stamp)


def fetch_night(host, remote_runs, mirror, stamp=None, force=False,
                max_age_hours=24):
    mirror = Path(mirror)
    mirror.mkdir(parents=True, exist_ok=True)
    if stamp is None:
        stamp = pick_latest(
            list_stamps(host, remote_runs),
            lambda value: is_complete_remote(host, remote_runs, value))
        if stamp is None:
            raise FetchError("no completed night under %s:%s"
                             % (host, remote_runs))
    elif not RUN_DIR_RE.fullmatch(stamp):
        raise FetchError("invalid stamp: %r" % stamp)
    dest = mirror / stamp
    if (dest / ".complete").is_file():
        if not force:
            verify_fresh(dest, stamp, max_age_hours)
            print("[fetch] %s already mirrored" % stamp, file=sys.stderr)
            return dest
        shutil.rmtree(dest)
    elif dest.exists():
        raise FetchError("%s exists without a completion marker; inspect it"
                         % dest)

    tmpdir = Path(tempfile.mkdtemp(prefix=".fetch-%s-" % stamp, dir=str(mirror)))
    archive = tmpdir / "night.tar.gz"
    try:
        download(host, remote_runs, stamp, archive)
        with tarfile.open(archive, "r:gz") as tar:
            safe_members(tar)
            tar.extractall(tmpdir)
        verify_tree(tmpdir, stamp)
        verify_fresh(tmpdir, stamp, max_age_hours)
        (tmpdir / ".complete").write_text("1\n")
        os.replace(str(tmpdir), str(dest))
    except Exception:
        shutil.rmtree(tmpdir, ignore_errors=True)
        raise
    print("[fetch] %s -> %s" % (stamp, dest), file=sys.stderr)
    return dest


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--host", default=os.environ.get("NIGHTLY_HOST", "cv103"))
    parser.add_argument("--remote-runs",
                        default=os.environ.get("NIGHTLY_REMOTE_RUNS",
                                               "/data/data1/cvtest-nightly-runs"))
    parser.add_argument("--mirror",
                        default=os.environ.get("NIGHTLY_MIRROR",
                                               "/data/cvtest-nightly-mirror"))
    parser.add_argument("--stamp", default="")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--max-age-hours",
                        type=float,
                        default=float(os.environ.get("NIGHTLY_MAX_AGE_HOURS", "24")),
                        help="refuse evidence older than this; 0 disables")
    args = parser.parse_args(argv)
    try:
        dest = fetch_night(args.host, args.remote_runs, args.mirror,
                           args.stamp or None, args.force,
                           args.max_age_hours)
    except FetchError as exc:
        print("fetch: %s" % exc, file=sys.stderr)
        return 2
    print(dest)
    return 0


if __name__ == "__main__":
    sys.exit(main())
