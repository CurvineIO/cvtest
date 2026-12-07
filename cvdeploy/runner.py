"""Manifest-level runner: deploy -> suite -> teardown -> run.json."""

import datetime
import getpass
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import time

from . import contract, lifecycle, manifest as manifest_mod
from .result import atomic_write_json, now_iso

RUN_SCHEMA_VERSION = 2
BUILD_FAILURE_REASONS = ("build_failed", "build_dir_missing", "build_version_unreadable")


def _build_provenance(data):
    build = data.get("build")
    if not build:
        return None
    return {
        "commit": build["commit"],
        "image": build["image"],
        "toolchain": build["toolchain"],
        "package_version": data["artifact"]["version"],
    }


def _zero_cleanup():
    return {
        "processes_left": 0,
        "mounts_left": 0,
        "state_removed": False,
        "verified_at": now_iso(),
    }


def _observed_cleanup(data):
    recorded = lifecycle.read_cluster(lifecycle.instance_paths(data))
    processes = recorded.get("processes", []) if recorded else []
    return {
        "processes_left": sum(1 for proc in processes if lifecycle._alive(proc["pid"])),
        "mounts_left": 1
        if lifecycle.mount_entry(data["instance"]["mount_path"]) is not None
        else 0,
        "state_removed": False,
        "verified_at": now_iso(),
    }


def _os_pretty_name():
    try:
        with open("/etc/os-release", "r", encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("PRETTY_NAME="):
                    return line.partition("=")[2].strip().strip('"')
    except OSError:
        pass
    return platform.platform()


def _cvtest_version(binary):
    try:
        proc = subprocess.run(
            [binary, "--version"], capture_output=True, text=True, timeout=10
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    if proc.returncode != 0:
        return "unknown"
    output = (proc.stdout or proc.stderr).strip()
    if not output:
        return "unknown"
    first = output.splitlines()[0].strip()
    if first.lower().startswith(("usage:", "error:")):
        return "unknown"
    return first[:120]


def host_info(cvtest_bin):
    return {
        "os": _os_pretty_name(),
        "kernel": platform.release(),
        "arch": platform.machine(),
        "user": getpass.getuser(),
        "cvtest_version": _cvtest_version(cvtest_bin),
        "hostname": socket.gethostname(),
    }


def _deploy_list(stages):
    names = contract.DEPLOY_PHASES
    entries = []
    for name in names:
        stage = stages.get(name)
        if stage is None:
            continue
        entries.append(
            {
                "name": name,
                "status": stage["status"],
                "duration_ms": stage["duration_ms"],
                "reason": stage.get("reason"),
            }
        )
    return entries


def _default_counts():
    return {"total": 0, "passed": 0, "failed": 0, "skipped": 0}


def _suite_stats(json_path):
    counts = _default_counts()
    rate = 0.0
    try:
        with open(json_path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return counts, rate
    if not isinstance(data, dict):
        return counts, rate
    raw = data.get("counts")
    flat = not isinstance(raw, dict)
    if flat:
        # cvtest v1 emits flat passed_count/failed_count/total_count.
        source = {
            "total": data.get("total_count"),
            "passed": data.get("passed_count"),
            "failed": data.get("failed_count"),
            "skipped": data.get("skipped_count"),
        }
    else:
        source = raw
    for key in counts:
        value = source.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            counts[key] = value
    if not isinstance(source.get("skipped"), int):
        counts["skipped"] = max(counts["total"] - counts["passed"] - counts["failed"], 0)
    if counts["total"]:
        if flat:
            # Derived from counts; cvtest's success_rate is a percentage.
            rate = float(counts["passed"]) / float(counts["total"])
        else:
            rate_value = data.get("success_rate")
            if isinstance(rate_value, (int, float)) and not isinstance(rate_value, bool):
                rate = float(rate_value)
            else:
                rate = float(counts["passed"]) / float(counts["total"])
        rate = min(max(rate, 0.0), 1.0)
    return counts, rate


def _run_dir(runs_dir, instance_id):
    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    run_id = "%s-%s" % (stamp, instance_id)
    base = run_dir = os.path.join(runs_dir, run_id)
    suffix = 1
    while os.path.exists(run_dir):
        run_dir = "%s-%d" % (base, suffix)
        suffix += 1
    os.makedirs(run_dir)
    return run_id, run_dir


def _describe_failure(exc):
    return {"phase": exc.phase, "reason": exc.reason, "message": exc.message or exc.reason}


def _archive_service_logs(logs_dir, run_dir):
    """Copy service logs into the run directory; return their relative paths."""
    target = os.path.join(run_dir, "logs", "services")
    archived = []
    try:
        names = sorted(os.listdir(logs_dir))
    except OSError:
        return archived
    for name in names:
        source = os.path.join(logs_dir, name)
        if os.path.islink(source) or not os.path.isfile(source):
            continue
        os.makedirs(target, exist_ok=True)
        shutil.copy2(source, os.path.join(target, name))
        archived.append(os.path.join("logs", "services", name))
    return archived


def _rotate_service_logs(logs_dir, archived, log):
    """Truncate archived sources so each run only snapshots its own logs."""
    for rel in archived:
        path = os.path.join(logs_dir, os.path.basename(rel))
        try:
            os.truncate(path, 0)
        except OSError as exc:
            log("cannot truncate %s: %s" % (path, exc))


def run(manifest_path, suite, cvtest_bin="cvtest", runs_dir=None, keep_cluster=False, log=None):
    """Deploy, execute one suite, tear down, and write run.json.

    Raises manifest.ManifestError for an invalid manifest; every later problem is
    folded into run.json so the evidence survives.
    """
    data, ports = manifest_mod.load(manifest_path)
    base = runs_dir or os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "runs"
    )
    run_id, run_dir = _run_dir(base, data["instance"]["id"])
    logs_dir = os.path.join(run_dir, "logs")
    os.makedirs(logs_dir)
    deploy_log = os.path.join(logs_dir, "deploy.log")
    open(deploy_log, "a", encoding="utf-8").close()
    log = log or lifecycle._Log(deploy_log)
    started_at = now_iso()

    stages = {}
    suites = []
    attribution = None
    status = "passed"
    cleanup = _zero_cleanup()

    try:
        lifecycle.up(data, ports, log, stages)
    except lifecycle.DeployFailure as exc:
        status = "deploy_failed"
        attribution = _describe_failure(exc)
        try:
            cleanup = lifecycle.down(data, log)
        except lifecycle.DeployFailure as down_exc:
            log("cleanup after failed deploy: %s" % down_exc)
            cleanup = _observed_cleanup(data)

    if status == "passed":
        step = time.time()
        suite_rel_dir = os.path.join("suites", suite.replace(":", "_"))
        suite_dir = os.path.join(run_dir, suite_rel_dir)
        os.makedirs(suite_dir)
        json_path = os.path.join(suite_dir, "result.json")
        log_path = os.path.join(suite_dir, "run.log")

        argv = [cvtest_bin, "run", "--suite", suite, "--json", json_path, "--log", log_path]
        if data["fuse"]["enabled"]:
            argv += ["--mount", data["instance"]["mount_path"]]

        suite_status = "passed"
        suite_reason = None
        try:
            with open(log_path, "ab") as output:
                proc = subprocess.run(argv, stdout=output, stderr=subprocess.STDOUT)
            if proc.returncode == 2:
                suite_status = "skipped"
                suite_reason = ("suite_aborted", "cvtest exited 2 (usage/env)")
            elif proc.returncode != 0:
                suite_status = "failed"
                suite_reason = ("suite_failed", "cvtest exited %d" % proc.returncode)
        except OSError as exc:
            suite_status = "skipped"
            suite_reason = ("suite_aborted", "cannot run %s: %s" % (cvtest_bin, exc))

        counts, rate = _suite_stats(json_path)
        suites.append(
            {
                "tool": suite.split(":", 1)[0],
                "suite": suite,
                "status": suite_status,
                "json_path": os.path.join(suite_rel_dir, "result.json"),
                "log_path": os.path.join(suite_rel_dir, "run.log"),
                "counts": counts,
                "success_rate": rate,
                "duration_ms": int((time.time() - step) * 1000),
            }
        )
        if suite_status != "passed":
            status = "aborted" if suite_reason[0] == "suite_aborted" else "failed"
            attribution = {"phase": "suite", "reason": suite_reason[0], "message": suite_reason[1]}

    if not keep_cluster:
        step = time.time()
        try:
            cleanup = lifecycle.down(data, log)
        except lifecycle.DeployFailure as exc:
            log("teardown: %s" % exc)
            cleanup = _observed_cleanup(data)
        broke = cleanup["processes_left"] or cleanup["mounts_left"]
        lifecycle._stage(
            stages,
            "teardown",
            "failed" if broke else "passed",
            time.time() - step,
            "cleanup_incomplete" if broke else None,
        )
        if broke and status == "passed":
            status = "failed"
            attribution = {
                "phase": "teardown",
                "reason": "cleanup_incomplete",
                "message": "%d processes, %d mounts left"
                % (cleanup["processes_left"], cleanup["mounts_left"]),
            }

    paths = lifecycle.instance_paths(data)
    artifacts = ["logs/deploy.log"]
    archived = _archive_service_logs(paths["logs"], run_dir)
    artifacts += archived
    # Rotate only once teardown is complete: the archive is the evidence of
    # record, and truncating under a still-running writer would lose data.
    if not keep_cluster and cleanup["processes_left"] == 0:
        _rotate_service_logs(paths["logs"], archived, log)
    if os.path.exists(paths["cluster"]):
        shutil.copy2(paths["cluster"], os.path.join(run_dir, "cluster.json"))
        artifacts.append("cluster.json")
    for entry in suites:
        artifacts += [entry["json_path"], entry["log_path"]]

    result = {
        "schema_version": RUN_SCHEMA_VERSION,
        "run_id": run_id,
        "started_at": started_at,
        "finished_at": now_iso(),
        "status": status,
        "host": host_info(cvtest_bin),
        "deploy": _deploy_list(stages),
        "suites": suites,
        "failure_attribution": attribution,
        "cleanup": cleanup,
        "artifacts": artifacts,
    }
    provenance = _build_provenance(data)
    if provenance is not None:
        result["build"] = provenance
    atomic_write_json(os.path.join(run_dir, "run.json"), result)
    return exit_code(result), result, run_dir


def record_build_failure(
    manifest_path,
    run_dir,
    reason="build_failed",
    message=None,
    build_exit_code=1,
    started_at=None,
    finished_at=None,
    build_log=None,
    build_version=None,
    cvtest_bin="cvtest",
):
    """Write a build_failed run.json without touching any cluster state."""
    data, _ports = manifest_mod.load(manifest_path)
    if not data.get("build"):
        raise manifest_mod.ManifestError(
            ["record-build-failure requires artifact.source=build_dir with manifest.build"]
        )
    if reason not in BUILD_FAILURE_REASONS:
        raise manifest_mod.ManifestError(
            ["reason must be one of %s" % ", ".join(BUILD_FAILURE_REASONS)]
        )
    os.makedirs(run_dir, exist_ok=True)
    artifacts = []
    problem = None
    for source, rel in ((build_log, os.path.join("logs", "build.log")), (build_version, "build-version")):
        if not source:
            continue
        target = os.path.join(run_dir, rel)
        try:
            os.makedirs(os.path.dirname(target), exist_ok=True)
            if os.path.realpath(source) != os.path.realpath(target):
                shutil.copy2(source, target)
            artifacts.append(rel)
        except OSError as exc:
            problem = problem or "cannot archive %s: %s" % (source, exc)

    finished = finished_at or now_iso()
    started = started_at or finished
    run_id = os.path.basename(os.path.normpath(run_dir))
    if not re.match(r"^[A-Za-z0-9._-]{1,64}$", run_id):
        stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        run_id = "%s-%s" % (stamp, data["instance"]["id"])

    provenance = _build_provenance(data)
    provenance["started_at"] = started
    provenance["finished_at"] = finished
    provenance["exit_code"] = build_exit_code
    result = {
        "schema_version": RUN_SCHEMA_VERSION,
        "run_id": run_id,
        "started_at": started,
        "finished_at": finished,
        "status": "build_failed",
        "host": host_info(cvtest_bin),
        "deploy": [],
        "suites": [],
        "failure_attribution": {
            "phase": "build",
            "reason": reason,
            "message": "; ".join(part for part in (message or reason, problem) if part),
        },
        "cleanup": _zero_cleanup(),
        "artifacts": artifacts,
        "build": provenance,
    }
    atomic_write_json(os.path.join(run_dir, "run.json"), result)
    return exit_code(result), result, run_dir


def exit_code(result):
    if result["status"] == "passed":
        return 0
    if result["status"] == "build_failed":
        return 1
    attribution = result.get("failure_attribution") or {}
    if result["status"] == "aborted" and attribution.get("reason") == "suite_aborted":
        return 2
    if result["status"] == "deploy_failed" and attribution.get("phase") == "preflight":
        return 2
    return 1
