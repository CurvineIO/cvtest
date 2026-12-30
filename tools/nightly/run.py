#!/usr/bin/env python3
"""Local nightly: build a plan, run the lane, render a sanitized report.

This is the deterministic half of the phase-2 nightly. A systemd user timer (or
any scheduler) invokes it; the agent layer stays out of the execution path. It
never publishes: the report is written next to the evidence for review.

Environment (also accepted as flags):
    REPO_DIR       curvine checkout to build and test (required); use a
                   dedicated clone so FETCH can move it
    FETCH          fetch REMOTE/BRANCH and check it out first, default 0
    BRANCH         branch to fetch and test, default main
    REMOTE         remote name to fetch from, default origin
    IMAGE          tests image pinned by digest (required)
    SUITES         comma-separated suite ids (empty = the built-in suite plan)
    RUN_NEXTEST   0/1, default 1
    RUN_PERF      0/1, default 1
    RUN_CURVINE_CI 0/1, default 1
    RUN_CSI       0/1, default 1
    RUN_CHAOS     0/1, default 0 (phase-1 report-only rollout)
    CHAOS_SCENARIOS comma-separated scenario ids (default: all when enabled)
    CONCURRENCY    container concurrency, default 1
    RUNS_ROOT      parent dir for the night, default /data/cvtest-nightly-runs
    RUNS_KEEP      timestamped night dirs to keep under RUNS_ROOT, default 3;
                   only applies when the run dir is derived from RUNS_ROOT

Usage:
    REPO_DIR=/data/curvine-nightly FETCH=1 IMAGE=<digest> \
    python3 tools/nightly/run.py [--runs <night-dir>] [--no-nextest]
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from lanes import nightly_plan
from orchestrator import modules as registry_mod
from orchestrator import plan as lane_plan


class NightlyError(Exception):
    pass


RUN_DIR_RE = re.compile(r"\d{8}T\d{6}Z")


def git(repo, *args):
    try:
        proc = subprocess.run(["git", "-C", repo] + list(args),
                              capture_output=True, text=True)
    except OSError as exc:
        raise NightlyError("cannot run git: %s" % exc)
    if proc.returncode != 0:
        raise NightlyError("git %s failed: %s"
                           % (" ".join(args), (proc.stderr or proc.stdout).strip()))
    return proc.stdout.strip()


def repo_head(repo):
    if not os.path.isdir(repo):
        raise NightlyError("REPO_DIR does not exist: %s" % repo)
    return git(repo, "rev-parse", "HEAD")


def require_clean(repo):
    dirty = git(repo, "status", "--porcelain", "-uno")
    if dirty:
        raise NightlyError("REPO_DIR has uncommitted changes; the nightly needs "
                           "a clean checkout:\n%s" % dirty)


def check_ref_name(kind, value):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]*", value) \
            or ".." in value or value.endswith("/"):
        raise NightlyError("invalid %s: %r" % (kind, value))


def prepare_repo(repo, fetch, branch, remote):
    """Optionally move a dedicated clone to the branch tip, then require clean.

    The checkout only happens when the clone has no local commits of its own;
    anything else is refused instead of being reset away.
    """
    if not os.path.isdir(repo):
        raise NightlyError("REPO_DIR does not exist: %s" % repo)
    if fetch:
        check_ref_name("branch", branch)
        check_ref_name("remote", remote)
        tracking = "%s/%s" % (remote, branch)
        last = None
        for attempt in range(3):
            try:
                git(repo, "-c", "http.version=HTTP/1.1", "fetch", "--prune",
                    remote,
                    "+refs/heads/%s:refs/remotes/%s" % (branch, tracking))
                break
            except NightlyError as exc:
                last = exc
                if attempt < 2:
                    time.sleep(15)
        else:
            raise last
        ahead = git(repo, "rev-list", "--count", "%s..HEAD" % tracking)
        if ahead != "0":
            raise NightlyError("REPO_DIR has %s local commit(s) not on %s; "
                               "use a dedicated clean clone" % (ahead, tracking))
        git(repo, "checkout", "--quiet", "-B", branch, tracking)
    require_clean(repo)


def plan_env(repo, image, suites, nextest, perf, curvine_ci, concurrency,
             chaos=False, scenarios="", csi=True):
    return {
        "COMMIT": repo_head(repo),
        "IMAGE": image,
        "SUITES": suites,
        "RUN_NEXTEST": "1" if nextest else "0",
        "RUN_PERF": "1" if perf else "0",
        "RUN_CURVINE_CI": "1" if curvine_ci else "0",
        "RUN_CSI": "1" if csi else "0",
        "RUN_CHAOS": "1" if chaos else "0",
        "CHAOS_SCENARIOS": scenarios,
        "CONCURRENCY": str(concurrency),
    }


def link_build_cache(root):
    """Point this night's artifact cache at a sibling shared one.

    Cache keys already include commit, image and targets, so reusing the
    directory only lets an unchanged build be hit; a new commit still builds.
    """
    target = root / "build-cache"
    if os.path.lexists(str(target)):
        return
    shared = Path(os.path.abspath(str(root.parent))) / "build-cache"
    try:
        shared.mkdir(parents=True, exist_ok=True)
        os.symlink(str(shared), str(target))
    except OSError as exc:
        raise NightlyError("cannot link the build cache: %s" % exc)


def remove_tree(path, runs_root):
    """Remove one night dir; container-written files are root-owned.

    Runs from the user timer cannot unlink root-owned job evidence, so a
    permitted-but-partial rmtree falls back to a throwaway root container.
    """
    try:
        shutil.rmtree(path)
        return
    except PermissionError:
        pass
    except OSError as exc:
        raise NightlyError("cannot remove %s: %s" % (path, exc))
    image = os.environ.get("CVTEST_RM_IMAGE", "curvine/curvine-tests:rocky9")
    proc = subprocess.run(["docker", "run", "--rm", "-v",
                           "%s:/runs" % runs_root, "--entrypoint", "rm",
                           image, "-rf", "/runs/%s" % path.name],
                          capture_output=True, text=True)
    if proc.returncode != 0:
        raise NightlyError("cannot remove %s: %s"
                           % (path, (proc.stderr or proc.stdout).strip()))


def prune_runs(runs_root, keep):
    """Delete timestamped night dirs beyond the newest keep, oldest first."""
    try:
        dirs = sorted((p for p in Path(runs_root).iterdir()
                       if p.is_dir() and RUN_DIR_RE.fullmatch(p.name)),
                      key=lambda p: p.name, reverse=True)
    except OSError as exc:
        raise NightlyError("cannot list %s: %s" % (runs_root, exc))
    removed = []
    for old in dirs[keep:]:
        remove_tree(old, runs_root)
        removed.append(old.name)
    return removed


def lane_command(plan_path, runs):
    return [str(ROOT / "cvtest"), "lane", "run",
            "--plan", str(plan_path), "--runs", str(runs)]


def run_report(runs):
    """Aggregate job evidence and render the public draft; never publish."""
    jobs = runs / "jobs"
    aggregate = runs / "aggregate.json"
    report = runs / "public-report.md"
    meta = runs / "public-report.json"
    for cmd in (
        [sys.executable, str(ROOT / "tools" / "aggregate_runs.py"),
         str(jobs), "--out", str(aggregate)],
        [sys.executable, str(ROOT / "tools" / "render_public_report.py"),
         "--aggregate", str(aggregate), "--out", str(report), "--meta", str(meta)],
        [sys.executable, str(ROOT / "tools" / "render_public_report.py"),
         "--validate", str(report)],
    ):
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode != 0:
            raise NightlyError("%s failed: %s"
                               % (Path(cmd[1]).name,
                                  (proc.stderr or proc.stdout).strip()))
    return report, meta


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo", default=os.environ.get("REPO_DIR", ""))
    parser.add_argument("--image", default=os.environ.get("IMAGE", ""))
    parser.add_argument("--suites", default=os.environ.get("SUITES", ""))
    parser.add_argument("--runs", default="")
    parser.add_argument("--concurrency",
                        default=os.environ.get("CONCURRENCY", "1"))
    parser.add_argument("--fetch", action=argparse.BooleanOptionalAction,
                        default=None)
    parser.add_argument("--branch", default=os.environ.get("BRANCH", ""))
    parser.add_argument("--remote", default=os.environ.get("REMOTE", ""))
    parser.add_argument("--no-nextest", action="store_true")
    parser.add_argument("--no-perf", action="store_true")
    parser.add_argument("--no-curvine-ci", action="store_true")
    parser.add_argument("--no-csi", action="store_true")
    parser.add_argument("--keep", default=os.environ.get("RUNS_KEEP", "3"),
                        help="night dirs to keep under RUNS_ROOT (default 3)")
    args = parser.parse_args(argv)

    repo = os.path.abspath(args.repo or ".")
    fetch = (args.fetch if args.fetch is not None
             else nightly_plan.enabled(os.environ, "FETCH", False))
    branch = args.branch or "main"
    remote = args.remote or "origin"
    try:
        if not args.repo:
            raise NightlyError("REPO_DIR is required")
        if not args.image:
            raise NightlyError("IMAGE is required")
        prepare_repo(repo, fetch, branch, remote)
        env = plan_env(repo, args.image, args.suites,
                       not args.no_nextest and nightly_plan.enabled(os.environ, "RUN_NEXTEST"),
                       not args.no_perf and nightly_plan.enabled(os.environ, "RUN_PERF"),
                       not args.no_curvine_ci and nightly_plan.enabled(
                           os.environ, "RUN_CURVINE_CI"),
                       args.concurrency,
                       chaos=nightly_plan.enabled(os.environ, "RUN_CHAOS", False),
                       scenarios=os.environ.get("CHAOS_SCENARIOS", ""),
                       csi=(not args.no_csi
                            and nightly_plan.enabled(os.environ, "RUN_CSI")))
        registry = registry_mod.load_registry(ROOT)
        data = nightly_plan.build(env, registry)
    except (NightlyError, nightly_plan.PlanError,
            registry_mod.ContractError) as exc:
        print("nightly: %s" % exc, file=sys.stderr)
        return 2

    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    root = Path(args.runs) if args.runs else Path(
        os.environ.get("RUNS_ROOT", "/data/cvtest-nightly-runs")) / stamp
    root.mkdir(parents=True, exist_ok=True)
    if not args.runs:
        try:
            keep = int(args.keep)
            if keep < 1:
                raise ValueError
        except ValueError:
            print("nightly: invalid RUNS_KEEP: %r" % args.keep, file=sys.stderr)
            return 2
        try:
            removed = prune_runs(root.parent, keep)
        except NightlyError as exc:
            print("nightly: prune: %s" % exc, file=sys.stderr)
        else:
            if removed:
                print("[nightly] pruned %d old run(s): %s"
                      % (len(removed), " ".join(removed)), file=sys.stderr)
    try:
        link_build_cache(root)
    except NightlyError as exc:
        print("nightly: %s" % exc, file=sys.stderr)
        return 2
    plan_path = root / "plan.json"
    plan_path.write_text(lane_plan.dumps(data))
    digest = lane_plan.digest(data)
    print("[nightly] %s commit=%s jobs=%d digest=%s"
          % (root, data["revision"]["commit"], len(data["jobs"]), digest),
          file=sys.stderr)

    lane = subprocess.run(lane_command(plan_path, root), cwd=str(ROOT),
                          env={**os.environ, "REPO_DIR": repo})
    summary = {"runs": str(root), "commit": data["revision"]["commit"],
               "fetched": fetch, "plan_digest": digest,
               "lane_rc": lane.returncode}
    if fetch:
        summary["branch"] = "%s/%s" % (remote, branch)
    report_rc = 0
    if (root / "jobs").is_dir():
        try:
            report, meta = run_report(root)
            summary.update({"report": str(report), "meta": str(meta)})
        except NightlyError as exc:
            print("nightly: report: %s" % exc, file=sys.stderr)
            report_rc = 2
    summary["report_rc"] = report_rc
    (root / "nightly.json").write_text(
        json.dumps(summary, indent=2, sort_keys=True) + "\n")
    return lane.returncode or report_rc


if __name__ == "__main__":
    sys.exit(main())
