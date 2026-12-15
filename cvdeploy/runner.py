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

from . import contract, evidence, lifecycle, manifest as manifest_mod
from .result import atomic_write_json, now_iso

RUN_SCHEMA_VERSION = 3
BUILD_FAILURE_REASONS = ("build_failed", "build_dir_missing", "build_version_unreadable")
RUN_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
CASE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}$")
# xfstests names tests as "<group>/<number>"; the leading alphanumeric keeps
# the value relative so it can never read as an absolute path.
CASE_NAME_WITH_GROUP_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,199}$")
CVTEST_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _build_provenance(data):
    build = data.get("build")
    if not build:
        return None
    image = build["image"]
    return {
        "commit": build["commit"],
        "image": image,
        "image_kind": "local" if image.startswith("sha256:") else "digest",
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
                # xfstests emits a percentage; nextest a 0..1 fraction.
                if rate > 1.0:
                    rate /= 100.0
            else:
                rate = float(counts["passed"]) / float(counts["total"])
        rate = min(max(rate, 0.0), 1.0)
    return counts, rate


def _suite_timeout(deadline):
    """Seconds left until the suite deadline; 60 is the smallest real attempt."""
    if not deadline:
        return 0
    return max(int(deadline - time.time()), 60)


def _suite_timed_out(json_path):
    """True when cvtest stopped runltp at its deadline instead of finishing."""
    try:
        with open(json_path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return False
    return isinstance(data, dict) and data.get("timed_out") is True


def _ltp_group_id(suite):
    name = suite.split(":", 1)[1] if ":" in suite else suite
    return ("g-ltp-" + evidence.slug(name))[:62].rstrip("-._")


def ltp_known_failures(suite, root=None):
    """Load the per-suite known-failure baseline; None when there is none.

    The file lists one case tag per line under suites/ltp/known-failures,
    named after the suite's local half (ltp:syscalls-jfs ->
    syscalls-jfs.txt). A missing file means no baseline: every failure stays
    new and keeps the lane red.
    """
    name = suite.split(":", 1)[1] if ":" in suite else suite
    path = os.path.join(root or CVTEST_ROOT, "suites", "ltp",
                        "known-failures", name + ".txt")
    if not os.path.isfile(path):
        return None, set()
    entries = set()
    try:
        with open(path, "r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if line and not line.startswith("#"):
                    entries.add(line.split()[0])
    except OSError:
        return None, set()
    return path, entries


def _ltp_classify(failed_cases, excluded, failed_count, baseline):
    """Split LTP failures into known/new against the curated baseline.

    real_failed keeps the legacy meaning -- failures neither excluded nor
    accepted by the baseline -- so the report's LTP table still counts what a
    release gate should act on.
    """
    names = {case["case"] for case in failed_cases}
    known = names & baseline
    new = names - excluded - baseline
    stale = baseline - names
    return {
        "failed": len(names),
        "known": len(known),
        "new": len(new),
        "stale": len(stale),
        "known_cases": sorted(known),
        "new_cases": sorted(new),
        "stale_entries": sorted(stale),
        "real_failed": max(int(failed_count) - len(names & excluded) - len(known), 0),
    }


def _ltp_evidence(json_path, suite, failed_count):
    """Return LTP-only count extras and failed-case records for run.json.

    report_errors counts the tags where the runltp log and result.json
    disagree, which is the legacy report-consistency check. real_failed drops
    the tags the curated exclusion lists remove. Both stay absent for non-LTP
    tools because neither quantity has a meaning there.
    """
    try:
        with open(json_path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, ValueError):
        return {}, [], {}
    if not isinstance(payload, dict):
        return {}, [], {}

    reported = {}
    for case in payload.get("test_cases") or []:
        if isinstance(case, dict) and case.get("name"):
            reported[str(case["name"])] = str(case.get("status") or "").upper()
    log_cases = evidence.parse_ltp_cases(
        payload.get("log_file") or "", payload.get("return_code") or 0, suite
    )
    report_errors = sum(
        1 for name in set(reported) | set(log_cases)
        if reported.get(name) != log_cases.get(name, ("",))[0]
    )

    log_failed = {
        name: line for name, (status, line) in log_cases.items()
        if status == "FAILED" and CASE_NAME_RE.match(name)
    }
    reported_failed = {
        name for name, status in reported.items()
        if status == "FAILED" and CASE_NAME_RE.match(name)
    }
    excluded = evidence.ltp_exclusions(CVTEST_ROOT)
    group = _ltp_group_id(suite)
    failed_cases = []
    contexts = {}
    for name in sorted(set(log_failed) | reported_failed):
        error, context = evidence.failure_context(log_failed.get(name, ""))
        failed_cases.append({
            "case": name,
            "suite": suite,
            "status": "FAIL",
            "error": error,
            "group": group,
        })
        if context:
            contexts[name] = {"error": error, "context": context}
    excluded_hits = sum(1 for case in failed_cases if case["case"] in excluded)
    counts = {
        "real_failed": max(int(failed_count) - excluded_hits, 0),
        "report_errors": report_errors,
        "source_failed": len(log_failed),
    }
    return counts, failed_cases, contexts


# xfstests prints a failed case as "<group>/<NNN> - output mismatch (see
# <path>)" followed by an indented diff. The added line states the behavior
# that diverged, so it is preferred over the removed golden line; key_error
# strips the paths and timestamps the diff header would otherwise leak.
XFSTESTS_MISMATCH_RE = re.compile(r"^(\S+)\s+-\s+output mismatch\b")
XFSTESTS_DIFF_RE = re.compile(r"^\s+([+-])(?![+-]{2})\s*(\S.*)$")
XFSTESTS_LOG_LIMIT = 1024 * 1024


def _xfstests_case_errors(json_path):
    """Return ({case: {error, context}} from the suite log), or None.

    The added line states the behavior that diverged, so it is preferred over
    the removed golden line for the published error; the context keeps the
    publishable diff lines of the block for the attribution agent.
    """
    log_path = os.path.join(os.path.dirname(os.path.abspath(json_path)), "run.log")
    try:
        with open(log_path, "r", encoding="utf-8", errors="replace") as handle:
            lines = handle.readlines(XFSTESTS_LOG_LIMIT)
    except OSError:
        return None
    first = {}
    raw = {}
    current = None
    for line in lines:
        match = XFSTESTS_MISMATCH_RE.match(line)
        if match:
            current = match.group(1)
            first.setdefault(current, {"+": "", "-": ""})
            raw.setdefault(current, [])
            continue
        if current is None:
            continue
        if not line[:1].isspace():
            current = None
            continue
        match = XFSTESTS_DIFF_RE.match(line)
        if match:
            raw[current].append(match.group(2))
            if not first[current][match.group(1)]:
                text = evidence.key_error(match.group(2))
                if text:
                    first[current][match.group(1)] = text
    details = {}
    for name, pair in first.items():
        error = pair["+"] or pair["-"]
        _, context = evidence.failure_context("\n".join(raw.get(name, [])))
        if error:
            context = [error] + [line for line in context if line != error]
        details[name] = {"error": error, "context": context[:evidence.MAX_CONTEXT]}
    return details


def _xfstests_evidence(json_path, suite):
    """Return failed cases, classification, log-side count and candidates.

    xfstests writes every case status into result.json and keeps the
    known/new split inside the same file instead of a sibling baseline file.
    Without these records the public report can only count the failures. The
    per-case error comes from the suite log, since result.json has no text;
    the distinct cases in its mismatch blocks are the log-side failure count
    the report reconciles against result.json.
    """
    try:
        with open(json_path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, ValueError):
        return [], None, None, {}
    if not isinstance(payload, dict):
        return [], None, None, {}

    log_errors = _xfstests_case_errors(json_path)
    errors = log_errors or {}
    group = "g-" + suite.replace(":", "-")
    failed_cases = []
    contexts = {}
    for case in payload.get("test_cases") or []:
        if not isinstance(case, dict):
            continue
        name = str(case.get("name") or "")
        if str(case.get("status") or "").upper() != "FAILED":
            continue
        if not CASE_NAME_WITH_GROUP_RE.match(name):
            continue
        detail = errors.get(name) or {}
        failed_cases.append({
            "case": name,
            "suite": suite,
            "status": "FAIL",
            "error": detail.get("error") or ("output mismatch" if name in errors else ""),
            "group": group,
        })
        if detail.get("context"):
            contexts[name] = detail

    classified = payload.get("known_failures")
    classification = None
    if isinstance(classified, dict):
        classification = {
            key: len([name for name in classified.get(field) or []
                      if isinstance(name, str)])
            for key, field in (("known", "known_cases"), ("new", "new_cases"),
                               ("stale", "stale_entries"))
        }
    source_failed = None if log_errors is None else len(log_errors)
    return failed_cases, classification, source_failed, contexts


def _write_error_context(suite_dir, suite_rel_dir, suite, contexts):
    """Write the failure candidates beside the result; return the rel path.

    The public run.json keeps one sanitized sentence per case. The whole
    ranked list stays in the suite directory for the attribution agent, which
    can then tell a rule mistake from a genuinely quiet log.
    """
    if not contexts:
        return None
    atomic_write_json(
        os.path.join(suite_dir, "error_candidates.json"),
        {"suite": suite, "cases": contexts})
    return os.path.join(suite_rel_dir, "error_candidates.json")


def _run_dir(runs_dir, instance_id, run_id=None):
    if run_id is not None:
        if not RUN_ID_RE.match(run_id):
            raise ValueError("run_id must match [A-Za-z0-9._-]{1,64}")
        run_dir = os.path.join(runs_dir, run_id)
        os.makedirs(run_dir, exist_ok=True)
        return run_id, run_dir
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


def run(manifest_path, suite, cvtest_bin="cvtest", runs_dir=None, keep_cluster=False,
        log=None, run_id=None, suite_deadline=0, topology=None):
    """Deploy, execute one suite, tear down, and write run.json.

    Raises manifest.ManifestError for an invalid manifest; every later problem is
    folded into run.json so the evidence survives. `run_id` lets the caller own
    the run directory name (the container lane does) so the host directory and
    the run.json identity match. `suite_deadline` (epoch seconds) caps runltp
    itself so a hanging suite still writes result.json before the caller's
    outer kill.
    """
    if not isinstance(topology, dict):
        raise ValueError(
            "split topology is required: role server or client with "
            "master_host, worker_host and client_host")
    topology = contract.normalize_topology(
        role=topology.get("role"),
        master_host=topology.get("master_host"),
        worker_host=topology.get("worker_host"),
        client_host=topology.get("client_host"),
    )
    data, ports = manifest_mod.load(manifest_path)
    base = runs_dir or os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "runs"
    )
    run_id, run_dir = _run_dir(base, data["instance"]["id"], run_id)
    logs_dir = os.path.join(run_dir, "logs")
    os.makedirs(logs_dir, exist_ok=True)
    deploy_log = os.path.join(logs_dir, "deploy.log")
    open(deploy_log, "a", encoding="utf-8").close()
    log = log or lifecycle._Log(deploy_log)
    started_at = now_iso()

    stages = {}
    suites = []
    extra_artifacts = []
    known_failures_seen = False
    attribution = None
    status = "passed"
    cleanup = _zero_cleanup()

    try:
        lifecycle.up(data, ports, log, stages, topology)
    except lifecycle.DeployFailure as exc:
        status = "deploy_failed"
        attribution = _describe_failure(exc)
        try:
            cleanup = lifecycle.down(data, log, topology)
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
        suite_timeout = _suite_timeout(suite_deadline)
        if suite_timeout:
            argv += ["--timeout", str(suite_timeout)]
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
                if _suite_timed_out(json_path):
                    suite_reason = (
                        "suite_failed",
                        "cvtest timed out after %ds" % suite_timeout,
                    )
                else:
                    suite_reason = ("suite_failed", "cvtest exited %d" % proc.returncode)
        except OSError as exc:
            suite_status = "skipped"
            suite_reason = ("suite_aborted", "cannot run %s: %s" % (cvtest_bin, exc))

        counts, rate = _suite_stats(json_path)
        entry = {
            "tool": suite.split(":", 1)[0],
            "suite": suite,
            "status": suite_status,
            "json_path": os.path.join(suite_rel_dir, "result.json"),
            "log_path": os.path.join(suite_rel_dir, "run.log"),
            "counts": counts,
            "success_rate": rate,
            "duration_ms": int((time.time() - step) * 1000),
        }
        if entry["tool"] == "ltp":
            extras, failed_cases, contexts = _ltp_evidence(
                json_path, suite, counts["failed"])
            counts.update(extras)
            if failed_cases:
                entry["failed_cases"] = failed_cases[:200]
            context_rel = _write_error_context(
                suite_dir, suite_rel_dir, suite, contexts)
            if context_rel:
                extra_artifacts.append(context_rel)
            baseline_file, baseline = ltp_known_failures(suite)
            known_only = False
            if baseline_file:
                verdict = _ltp_classify(
                    failed_cases, evidence.ltp_exclusions(CVTEST_ROOT),
                    counts["failed"], baseline,
                )
                counts["real_failed"] = verdict["real_failed"]
                entry["classification"] = {
                    "known": verdict["known"],
                    "new": verdict["new"],
                    "stale": verdict["stale"],
                }
                known_rel = os.path.join(suite_rel_dir, "known_failures.json")
                atomic_write_json(os.path.join(suite_dir, "known_failures.json"),
                                  verdict)
                extra_artifacts.append(known_rel)
                # Only a suite that finished normally can be green on a
                # known-only failure set; a timeout is an incomplete run.
                known_only = (
                    suite_status == "failed"
                    and suite_reason and suite_reason[0] == "suite_failed"
                    and not _suite_timed_out(json_path)
                    and verdict["new"] == 0
                    and verdict["known"] > 0
                )
            if known_only:
                suite_status = "passed"
                suite_reason = None
                entry["status"] = "passed"
                known_failures_seen = True
        elif entry["tool"] == "xfstests":
            failed_cases, classification, source_failed, contexts = (
                _xfstests_evidence(json_path, suite))
            if failed_cases:
                entry["failed_cases"] = failed_cases[:200]
            if classification is not None:
                entry["classification"] = classification
            if source_failed is not None:
                counts["source_failed"] = source_failed
            context_rel = _write_error_context(
                suite_dir, suite_rel_dir, suite, contexts)
            if context_rel:
                extra_artifacts.append(context_rel)
        suites.append(entry)
        if suite_status != "passed":
            status = "aborted" if suite_reason[0] == "suite_aborted" else "failed"
            attribution = {"phase": "suite", "reason": suite_reason[0], "message": suite_reason[1]}

    if not keep_cluster:
        step = time.time()
        try:
            cleanup = lifecycle.down(data, log, topology)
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
    artifacts += extra_artifacts

    if status == "passed" and known_failures_seen:
        status = "known_failures"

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
    groups, risks = _attribution(suites)
    if groups:
        result["failure_groups"] = groups
    if risks:
        result["risks"] = risks
    provenance = _build_provenance(data)
    if provenance is not None:
        result["build"] = provenance
    atomic_write_json(os.path.join(run_dir, "run.json"), result)
    return exit_code(result), result, run_dir


def _attribution(suites):
    """Group every failed case under its suite so the public report can
    attribute it; ungrouped cases would fail the attribution gate."""
    groups = {}
    risks = []
    for entry in suites:
        failed_cases = entry.get("failed_cases") or []
        if not failed_cases:
            continue
        group_id = failed_cases[0].get("group")
        if not group_id:
            continue
        classification = entry.get("classification") or {}
        accepted = (classification.get("known", 0) > 0
                    and classification.get("new") == 0)
        groups[group_id] = {
            "id": group_id,
            "class": "pre_existing_failure" if accepted else "unknown_failure",
            "layer": "product",
            "confidence": "high" if accepted else "low",
            "hypothesis": evidence.safe_text(
                "%s reports %d failing cases %s"
                % (entry["suite"], len(failed_cases),
                   "listed in the known-failure baseline" if accepted
                   else "outside the known-failure baseline")
            ),
            "recommendation": evidence.safe_text(
                "keep the baseline entries until the fix lands" if accepted
                else "rerun the suite and inspect the failing cases in its run log"
            ),
            "cases": [case["case"] for case in failed_cases],
        }
        risk = evidence.safe_text(
            ("%s has %d accepted baseline failures"
             % (entry["suite"], len(failed_cases))) if accepted
            else ("%s still has %d failing cases in this environment"
                  % (entry["suite"], len(failed_cases))), 160
        )
        if risk:
            risks.append(risk)
    return list(groups.values())[:40], risks[:8]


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
    if result["status"] in ("passed", "known_failures"):
        return 0
    if result["status"] == "build_failed":
        return 1
    attribution = result.get("failure_attribution") or {}
    if result["status"] == "aborted" and attribution.get("reason") == "suite_aborted":
        return 2
    if result["status"] == "deploy_failed" and attribution.get("phase") == "preflight":
        return 2
    return 1
