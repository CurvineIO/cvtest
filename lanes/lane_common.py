"""Shared host/container lane semantics: run evidence lookup and exit codes.

Kept in one place so the host wrapper and the container-side merge cannot drift
on what a status means or which run.json belongs to the run.
"""

import os


def find_run_json(run_root):
    """Return the run.json for `run_root`, preferring build-failure evidence."""
    preferred = os.path.join(run_root, "build-failure", "run.json")
    if os.path.isfile(preferred):
        return preferred
    direct = os.path.join(run_root, "run.json")
    if os.path.isfile(direct):
        return direct
    candidates = []
    for dirpath, dirnames, filenames in os.walk(run_root):
        dirnames[:] = [name for name in dirnames if name not in ("work", "build-failure")]
        if "run.json" in filenames:
            candidates.append(os.path.join(dirpath, "run.json"))
    if not candidates:
        return None
    return max(candidates, key=os.path.getmtime)


def result_exit_code(data):
    """Map a run.json status to the lane exit code (0/1/2 only)."""
    status = data.get("status")
    if status in ("passed", "known_failures"):
        return 0
    attribution = data.get("failure_attribution") or {}
    if status == "aborted" and attribution.get("reason") == "suite_aborted":
        return 2
    if status == "deploy_failed" and attribution.get("phase") == "preflight":
        return 2
    return 1
