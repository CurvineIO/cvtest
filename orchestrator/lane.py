"""Aggregate per-suite `run.json` evidence into one `lane.json`.

The per-suite contract does not change: cvdeploy keeps writing run.json. This
only rolls the jobs up so the scheduler, the Step Summary and the agent see one
verdict without re-reading every log.
"""

import json
from pathlib import Path

SCHEMA_VERSION = 1
GREEN = ("completed", "known_failures")


def find_runs(root):
    return sorted(Path(root).glob("**/run.json"))


def aggregate(paths):
    jobs = []
    for path in paths:
        path = Path(path)
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        job = {
            "name": path.parent.name,
            "status": str(data.get("status") or "unknown"),
        }
        for key in ("tool", "suite", "passed_count", "failed_count", "total_count"):
            if key in data:
                job[key] = data[key]
        jobs.append(job)
    statuses = [job["status"] for job in jobs]
    if not jobs:
        status = "empty"
    elif all(status in GREEN for status in statuses):
        status = "known_failures" if "known_failures" in statuses else "completed"
    else:
        status = "failed"
    return {"schema_version": SCHEMA_VERSION, "status": status, "jobs": jobs}
