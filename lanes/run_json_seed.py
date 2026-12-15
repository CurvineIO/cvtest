#!/usr/bin/env python3
"""Seed the v3 run.json shell for modules that do not use cvdeploy's suite path.

nextest has no cluster and perf deploys through a profile manifest, so neither
gets a run.json from `cvdeploy run`. The lane aggregates run.json files, and
the module merge scripts update the same v3 shape, so this seeds the shell
(suites, cleanup, host) before the module appends its evidence.
"""

import argparse
import json
import os
import sys

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from cvdeploy.result import now_iso  # noqa: E402
from cvdeploy.runner import host_info  # noqa: E402

STATUSES = ("passed", "known_failures", "failed", "deploy_failed",
            "build_failed", "aborted")
# failure_attribution.reason is a closed enum in the run schema; these are the
# generic values that match each seeded failure status.
REASONS = {
    "deploy_failed": "process_start_failed",
    "build_failed": "build_failed",
    "aborted": "suite_aborted",
    "failed": "suite_failed",
}


def build(run_id, commit, image, version, started=None, status="passed",
          message=None):
    started = started or now_iso()
    data = {
        "schema_version": 3,
        "run_id": run_id,
        "started_at": started,
        "finished_at": started,
        "status": status,
        "host": host_info(os.path.join(REPO_ROOT, "cvtest")),
        "build": {
            "commit": commit,
            "image": image,
            "image_kind": "local" if image.startswith("sha256:") else "digest",
            "toolchain": "prebuilt",
            "package_version": version,
        },
        "deploy": [],
        "suites": [],
        "failure_attribution": None,
        "cleanup": {
            "processes_left": 0,
            "mounts_left": 0,
            "state_removed": False,
            "verified_at": started,
        },
        "artifacts": [],
    }
    if status != "passed":
        data["failure_attribution"] = {
            "phase": "deploy" if status == "deploy_failed" else "suite",
            "reason": REASONS.get(status, "suite_failed"),
            "message": message or status,
        }
    return data


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True)
    parser.add_argument("--status", default="passed", choices=STATUSES)
    parser.add_argument("--message")
    args = parser.parse_args(argv)
    env = os.environ
    for name in ("RUN_ID", "EXPECTED_COMMIT", "EXPECTED_VERSION"):
        if not env.get(name):
            print("run_json_seed: %s is required" % name, file=sys.stderr)
            return 2
    data = build(env["RUN_ID"], env["EXPECTED_COMMIT"],
                 env.get("IMAGE", ""), env["EXPECTED_VERSION"],
                 status=args.status, message=args.message)
    with open(args.out, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2)
        handle.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
