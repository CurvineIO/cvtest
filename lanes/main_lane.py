#!/usr/bin/env python3
"""Shared lane helpers for the split-host orchestrator.

The old single-container all-role lane is retired: every deploy module runs the
server (master+worker) and client (FUSE+suite) roles in separate containers on
the baseline hosts. This module keeps the build manifest, version prediction
and evidence helpers that the split executor and CLI still import.
"""

import fcntl
import json
import os
import platform
import re
import shutil
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lane_common import find_run_json, result_exit_code  # noqa: E402

COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
SHORT_COMMIT_RE = re.compile(r"^[0-9a-f]{7,40}$")
SANITIZE_RE = re.compile(r"[^A-Za-z0-9._-]+")
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class LaneError(Exception):
    def __init__(self, message, code=2):
        super().__init__(message)
        self.code = code


def _run(args, env=None):
    proc = subprocess.run(
        args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise LaneError("%s failed (%d): %s" % (" ".join(args[:3]), proc.returncode, detail))
    return proc.stdout


def _git(repo, *args, env=None):
    return _run(["git", "-C", repo] + list(args), env=env).strip()


def restore_loose_tag_refs(repo, base_dir=None):
    """Recreate loose tag refs so curvine-sys does not rebuild every run."""
    script = os.path.join(base_dir or BASE_DIR, "tools", "ensure-loose-tag-refs.sh")
    if not os.path.isfile(script):
        raise LaneError("tools/ensure-loose-tag-refs.sh is missing from the cvtest checkout")
    output = _run(["bash", script, repo]).strip()
    restored = output.splitlines()[-1] if output else "0"
    print("lane: restored %s loose tag refs" % restored)


def sanitize_component(value):
    cleaned = SANITIZE_RE.sub("-", value).strip("-")
    return re.sub(r"-{2,}", "-", cleaned)


def _is_dirty(repo):
    described = _git(repo, "describe", "--tags", "--always", "--dirty")
    return described.endswith("-dirty")


def predict_version(repo):
    short = _git(repo, "rev-parse", "--short", "HEAD")
    if not SHORT_COMMIT_RE.match(short):
        raise LaneError("unexpected short commit: %s" % short)
    try:
        tag = _git(repo, "describe", "--tags", "--exact-match", "HEAD")
    except LaneError:
        tag = ""
    if tag:
        base = sanitize_component(tag[1:] if tag.startswith("v") else tag)
    else:
        branch = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
        if not branch or branch == "HEAD":
            raise LaneError("main lane requires a branch checkout, not a detached HEAD")
        base = sanitize_component(branch)
    if not base:
        raise LaneError("cannot derive a package version from git")
    version = "%s-%s" % (base, short)
    if _is_dirty(repo):
        version += "-dirty"
    return version


def ensure_checkout(cfg):
    repo = cfg["repo"]
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    branch = cfg["branch"]
    remote = cfg["remote"]
    current = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    if current != branch:
        raise LaneError("expected branch %s, found %s" % (branch, current))
    if cfg["fetch"]:
        _git(repo, "fetch", "--prune", remote, branch, env=env)
    if cfg["update"]:
        _git(repo, "merge", "--ff-only", "%s/%s" % (remote, branch), env=env)
    head = _git(repo, "rev-parse", "HEAD")
    if not COMMIT_RE.match(head):
        raise LaneError("unexpected HEAD commit: %s" % head)
    upstream = _git(repo, "rev-parse", "%s/%s" % (remote, branch))
    if head != upstream:
        raise LaneError(
            "HEAD %s is not %s/%s (%s); set UPDATE=1 to fast-forward"
            % (head[:12], remote, branch, upstream[:12])
        )
    status = _git(repo, "status", "--porcelain")
    if status:
        raise LaneError("working tree is not clean:\n%s" % status)
    restore_loose_tag_refs(repo, cfg.get("base_dir"))
    return head


def build_manifest(cfg, head, version, toolchain):
    if platform.machine() != "x86_64":
        raise LaneError("build_dir lane requires x86_64, found %s" % platform.machine())
    work = "/var/lib/curvine-cvtest/%s" % cfg["instance"]
    return {
        "schema_version": 1,
        "instance": {
            "id": cfg["instance"],
            "work_dir": work,
            "mount_path": "/mnt/curvine-main",
            "worker_count": 1,
            "reset_policy": "clean",
        },
        "artifact": {
            "source": "build_dir",
            "version": version,
            "path": "/workspace/build/dist",
            "arch": "x86_64",
        },
        "build": {
            "commit": head,
            "image": cfg["image"],
            "toolchain": toolchain,
            "dirty": False,
        },
        "ports": {"master_rpc": 18995, "worker_rpc": 18997, "web": 19001},
        "dirs": {
            "meta": os.path.join(work, "meta"),
            "journal": os.path.join(work, "journal"),
            "worker_data": [os.path.join(work, "data")],
            "logs": os.path.join(work, "logs"),
        },
        "fuse": {"enabled": True, "mount_options": []},
        "timeouts": {"startup": 180, "readiness": 120, "teardown": 60},
        "env": {"RUST_LOG": "info"},
    }


def acquire_lock(runs_dir):
    os.makedirs(runs_dir, exist_ok=True)
    path = os.path.join(runs_dir, ".main-lane.lock")
    handle = open(path, "w", encoding="utf-8")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        raise LaneError("another main lane run holds %s" % path)
    handle.write(str(os.getpid()))
    handle.flush()
    return handle


def _atomic_write(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2)
        handle.write("\n")
    os.replace(tmp, path)


def archive_build_evidence(run_json, build_log, build_version):
    with open(run_json, "r", encoding="utf-8") as handle:
        data = json.load(handle)
    run_dir = os.path.dirname(run_json)
    artifacts = list(data.get("artifacts") or [])
    changed = False
    for source, rel in ((build_log, os.path.join("logs", "build.log")), (build_version, "build-version")):
        if not source or not os.path.isfile(source):
            continue
        target = os.path.join(run_dir, rel)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        if os.path.realpath(source) != os.path.realpath(target):
            shutil.copy2(source, target)
            changed = True
        if rel not in artifacts:
            artifacts.append(rel)
            changed = True
    if changed:
        data["artifacts"] = artifacts
        _atomic_write(run_json, data)


def annotate_lane(run_json, host_run_id):
    """Record the lane identity in run.json; the public report never copies it."""
    with open(run_json, "r", encoding="utf-8") as handle:
        data = json.load(handle)
    lane = {
        "name": os.environ.get("LANE_NAME", "").strip() or "main-lane",
        "host_run_id": host_run_id,
    }
    workflow_run = os.environ.get("GITHUB_RUN_ID") or os.environ.get("WORKFLOW_RUN_ID")
    if workflow_run:
        lane["workflow_run_id"] = workflow_run
    if data.get("lane") == lane:
        return
    data["lane"] = lane
    _atomic_write(run_json, data)


def annotate_expected_suites(run_json, suites):
    """The LTP part of the night's plan powers the report's Suites remaining.

    The historical LTP block counted planned runtest suites, so only ltp: ids
    belong here; a nextest pass is not an outstanding LTP suite.
    """
    expected = [suite for suite in suites if suite.startswith("ltp:")]
    if not expected:
        return
    with open(run_json, "r", encoding="utf-8") as handle:
        data = json.load(handle)
    if data.get("suites_expected") == expected:
        return
    data["suites_expected"] = expected
    _atomic_write(run_json, data)


def main(argv=None):
    print(
        "lane: the single-container all-role lane is retired; "
        "use the split-host orchestrator (cvtest lane run)",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    sys.exit(main())
