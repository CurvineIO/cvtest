#!/usr/bin/env python3
"""Publish one night's public report once, with a deadline-safe fallback.

The agent loop calls ``--mode agent`` after it has injected failure
attribution; the fallback timer calls ``--mode fallback`` at the deadline. A
completion marker under the state directory makes the operation idempotent:

- ``fallback`` publishes only when no marker exists for the destination, so it
  never overwrites an attributed report;
- ``agent`` republishes over a fallback marker, but skips its own identical
  output.

Markers record the destination repository and channel, so switching target
publishes the same night once to the new destination.

The report itself still goes through tools/publish_public_report.py, which
re-validates and dispatches it. Tokens are read from GH_TOKEN/GITHUB_TOKEN,
then ``gh auth token``, then gh's existing hosts.yml; they are never printed
or written.

Environment:
    NIGHTLY_MIRROR        local mirror root, default /data/cvtest-nightly-mirror
    NIGHTLY_STATE         publish markers, default /data/cvtest-nightly-state
    TEST_REPORTS_REPO     destination, default CurvineIO/test-reports
    TEST_REPORTS_CHANNEL  release or probe, default release

Usage:
    publish_night.py --run /data/cvtest-nightly-mirror/20261213T183326Z --mode agent
    publish_night.py --mode fallback
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

RUN_DIR_RE = re.compile(r"\d{8}T\d{6}Z")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
ROOT = Path(__file__).resolve().parents[2]
PUBLISHER = ROOT / "tools" / "publish_public_report.py"
DEFAULT_REPO = "CurvineIO/test-reports"


class PublishError(Exception):
    pass


def hosts_token(path=None):
    """Read oauth_token for github.com from gh's hosts.yml without PyYAML."""
    if path is None:
        config = os.environ.get("GH_CONFIG_DIR")
        if not config:
            base = os.environ.get("XDG_CONFIG_HOME")
            config = os.path.join(base, "gh") if base else os.path.expanduser("~/.config/gh")
        path = os.path.join(config, "hosts.yml")
    try:
        with open(path, "r", encoding="utf-8") as handle:
            lines = handle.read().splitlines()
    except OSError:
        return ""
    host = None
    for raw in lines:
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip())
        if indent == 0 and raw.rstrip().endswith(":"):
            host = raw.strip()[:-1]
            continue
        if host == "github.com" and indent == 4 \
                and raw.strip().startswith("oauth_token:"):
            return raw.split(":", 1)[1].strip().strip("'\"")
    return ""


def resolve_token(env=None):
    env = os.environ if env is None else env
    token = (env.get("GH_TOKEN") or env.get("GITHUB_TOKEN") or "").strip()
    if token:
        return token
    gh = shutil.which("gh")
    if gh:
        try:
            proc = subprocess.run([gh, "auth", "token"], capture_output=True,
                                  text=True, timeout=15)
        except (OSError, subprocess.SubprocessError):
            proc = None
        if proc is not None and proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    return hosts_token()


def newest_mirror(mirror):
    root = Path(mirror)
    try:
        dirs = sorted((p for p in root.iterdir()
                       if p.is_dir() and RUN_DIR_RE.fullmatch(p.name)
                       and (p / ".complete").is_file()),
                      key=lambda p: p.name, reverse=True)
    except OSError:
        dirs = []
    return dirs[0] if dirs else None


def _load_json(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError) as exc:
        raise PublishError("cannot read %s: %s" % (path, exc))


def started_age_hours(run_dir):
    started = _load_json(Path(run_dir) / "aggregate.json").get("started_at")
    if not isinstance(started, str):
        raise PublishError("aggregate.json has no started_at")
    try:
        when = datetime.fromisoformat(started.replace("Z", "+00:00"))
    except ValueError as exc:
        raise PublishError("invalid started_at %r: %s" % (started, exc))
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - when).total_seconds() / 3600.0


def check_run(run_dir):
    stamp = Path(run_dir).name
    if not RUN_DIR_RE.fullmatch(stamp):
        raise PublishError("run directory is not a night stamp: %s" % run_dir)
    report = Path(run_dir) / "public-report.md"
    meta_path = Path(run_dir) / "public-report.json"
    report_rc = _load_json(Path(run_dir) / "nightly.json").get("report_rc")
    if report_rc != 0:
        raise PublishError("night %s did not render a report (report_rc=%r)"
                           % (stamp, report_rc))
    if not report.is_file() or not meta_path.is_file():
        raise PublishError("night %s has no report/meta pair" % stamp)
    meta = _load_json(meta_path)
    date = meta.get("date")
    if not isinstance(date, str) or not DATE_RE.match(date):
        raise PublishError("meta date must be YYYY-MM-DD")
    if meta.get("filename") != "%s-container-lane.md" % date:
        raise PublishError("meta filename does not match its date")
    return stamp, date, report, meta_path


def _marker_path(state, stamp):
    return Path(state) / (stamp + ".json")


def _write_marker(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = str(path) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2, sort_keys=True)
        handle.write("\n")
    os.replace(tmp, path)


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def should_publish(mode, marker, sha, repo, channel):
    if marker is None:
        return True
    same_target = (str(marker.get("repo", "")).lower() == repo.lower()
                   and marker.get("channel") == channel)
    if not same_target:
        return True
    if mode == "fallback":
        return False
    return not (marker.get("mode") == "agent" and marker.get("sha256") == sha)


def publish(run_dir, mode, repo, channel, state, dry_run=False,
            max_age_hours=24):
    stamp, date, report, meta_path = check_run(run_dir)
    if max_age_hours > 0:
        age = started_age_hours(run_dir)
        if age > max_age_hours:
            raise PublishError("night %s started %.1fh ago; refusing stale "
                               "evidence" % (stamp, age))
    if channel not in ("release", "probe"):
        raise PublishError("channel must be release or probe")
    sha = _sha256(report)
    marker_file = _marker_path(state, stamp)
    marker = _load_json(marker_file) if marker_file.is_file() else None
    if not should_publish(mode, marker, sha, repo, channel):
        print("[publish] %s already published (%s); nothing to do"
              % (stamp, (marker or {}).get("mode", "unknown")), file=sys.stderr)
        return 0
    cmd = [sys.executable, str(PUBLISHER), "--report", str(report),
           "--meta", str(meta_path), "--repo", repo, "--channel", channel]
    if dry_run:
        cmd.append("--dry-run")
    env = dict(os.environ)
    if not dry_run:
        token = resolve_token()
        if not token:
            raise PublishError("GH_TOKEN is required to dispatch the report")
        env["GH_TOKEN"] = token
    proc = subprocess.run(cmd, capture_output=True, text=True, env=env)
    out = (proc.stdout or proc.stderr or "").strip()
    if proc.returncode != 0:
        raise PublishError("publisher failed (%d): %s" % (proc.returncode, out))
    if dry_run:
        print(out, file=sys.stderr)
        return 0
    commit = _load_json(Path(run_dir) / "nightly.json").get("commit")
    _write_marker(marker_file, {
        "stamp": stamp,
        "date": date,
        "repo": repo,
        "channel": channel,
        "mode": mode,
        "bytes": report.stat().st_size,
        "sha256": sha,
        "commit": commit,
        "published_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    })
    print("[publish] %s (%s) via %s to %s channel %s: %s"
          % (date, stamp, mode, repo, channel, out), file=sys.stderr)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--run", default="")
    parser.add_argument("--mode", required=True, choices=("agent", "fallback"))
    parser.add_argument("--repo", default=os.environ.get("TEST_REPORTS_REPO",
                                                        DEFAULT_REPO))
    parser.add_argument("--channel",
                        default=os.environ.get("TEST_REPORTS_CHANNEL", "release"))
    parser.add_argument("--state", default=os.environ.get("NIGHTLY_STATE",
                                                          "/data/cvtest-nightly-state"))
    parser.add_argument("--max-age-hours",
                        type=float,
                        default=float(os.environ.get("NIGHTLY_MAX_AGE_HOURS", "24")),
                        help="refuse evidence older than this; 0 disables")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    run_dir = args.run
    if not run_dir:
        found = newest_mirror(os.environ.get("NIGHTLY_MIRROR",
                                             "/data/cvtest-nightly-mirror"))
        if found is None:
            print("publish: no complete mirrored night", file=sys.stderr)
            return 1
        run_dir = str(found)
    try:
        return publish(run_dir, args.mode, args.repo, args.channel,
                       args.state, args.dry_run, args.max_age_hours)
    except PublishError as exc:
        print("publish: %s" % exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
