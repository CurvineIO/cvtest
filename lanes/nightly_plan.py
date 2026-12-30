#!/usr/bin/env python3
"""Build the nightly lane plan from the scheduler's env contract.

The phase-1 lane handed a suite list to lanes/main_lane.py. The phase-2 plan
runner needs the same scope expressed as a deterministic plan.json: the commit
from the curvine checkout, a digest image, the suite ids (default: the built-in
LTP suites plus xfstests:generic), plus the optional nextest, perf and
curvine-ci modules. This entry point is
scheduler-agnostic: a local systemd timer or the internal scheduler passes the
same variables; nothing here depends on GitHub Actions.

Usage:
    COMMIT=<40-hex> IMAGE=<digest> SUITES=ltp:fsx,ltp:io \
    RUN_NEXTEST=1 RUN_PERF=1 RUN_CURVINE_CI=1 RUN_CSI=1 CONCURRENCY=2 \
    python3 lanes/nightly_plan.py --out runs/plan.json
"""

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# `python3 lanes/nightly_plan.py` puts lanes/ first on sys.path; make the repo
# root importable explicitly so a timer can call the script by path.
sys.path.insert(0, str(ROOT))

from orchestrator import modules as registry_mod
from orchestrator import plan as lane_plan

DEFAULT_SUITES = (
    "ltp:posix-cv-smoke",
    "ltp:fs_perms_simple",
    "ltp:fsx",
    "ltp:fs_bind",
    "ltp:smoketest",
    "ltp:io",
    "ltp:fs-jfs",
    "ltp:syscalls-jfs",
    "xfstests:generic",
)
TOGGLE_MODULES = ("nextest", "perf", "curvine-ci", "csi", "chaos")
# Fault injection stays opt-in during the phase-1 report-only rollout.
TOGGLE_DEFAULTS = {"chaos": False}
# Module ids are not env-safe as-is (curvine-ci would read RUN_CURVINE-CI).
TOGGLE_ENV = {
    "nextest": "RUN_NEXTEST",
    "perf": "RUN_PERF",
    "curvine-ci": "RUN_CURVINE_CI",
    "csi": "RUN_CSI",
    "chaos": "RUN_CHAOS",
}


class PlanError(Exception):
    pass


def toggle_env(module):
    return TOGGLE_ENV.get(module) or "RUN_" + module.upper().replace("-", "_")


def enabled(env, name, default=True):
    value = env.get(name)
    if value is None:
        return default
    return value.strip().lower() not in ("", "0", "false", "no")


def suites(env):
    raw = (env.get("SUITES") or "").strip()
    if not raw:
        return list(DEFAULT_SUITES)
    chosen = []
    for item in raw.split(","):
        item = item.strip()
        if item and item not in chosen:
            chosen.append(item)
    if not chosen:
        raise PlanError("SUITES resolved to an empty list")
    return chosen


def scenarios(env):
    raw = (env.get("CHAOS_SCENARIOS") or "").strip()
    if not raw:
        return []
    chosen = []
    for item in raw.split(","):
        item = item.strip()
        if item and item not in chosen:
            chosen.append(item)
    return chosen


def module_ids(chosen, env):
    ids = []
    for suite in chosen:
        module = suite.split(":", 1)[0]
        if module not in ids:
            ids.append(module)
    for module in TOGGLE_MODULES:
        default = TOGGLE_DEFAULTS.get(module, True)
        if enabled(env, toggle_env(module), default) and module not in ids:
            ids.append(module)
    return ids


def build(env, registry):
    commit = (env.get("COMMIT") or "").strip()
    image = (env.get("IMAGE") or "").strip()
    if not commit:
        raise PlanError("COMMIT is required")
    if not image:
        raise PlanError("IMAGE is required")
    try:
        concurrency = int((env.get("CONCURRENCY") or "2").strip())
    except ValueError:
        raise PlanError("CONCURRENCY must be an integer")
    chosen = suites(env)
    selected_scenarios = scenarios(env)
    modules = module_ids(chosen, env)
    if selected_scenarios and "chaos" not in modules:
        raise PlanError("CHAOS_SCENARIOS requires RUN_CHAOS=1")
    try:
        data = lane_plan.build_plan(
            registry, modules, chosen, commit,
            repo=(env.get("REPO") or "CurvineIO/curvine").strip(),
            image=image, concurrency=concurrency,
            scenarios=selected_scenarios or None)
    except registry_mod.ContractError as exc:
        raise PlanError(str(exc))
    errors = lane_plan.validate(data, registry)
    if errors:
        raise PlanError("; ".join(errors))
    return data


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", required=True)
    args = parser.parse_args(argv)
    env = dict(os.environ)
    try:
        registry = registry_mod.load_registry(ROOT)
        data = build(env, registry)
    except (registry_mod.ContractError, PlanError) as exc:
        print("nightly-plan: %s" % exc, file=sys.stderr)
        return 2
    text = lane_plan.dumps(data)
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(text)
    print("[nightly-plan] jobs=%d digest=%s"
          % (len(data["jobs"]), lane_plan.digest(data)), file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
