#!/usr/bin/env bash
# chaos module: deploy this job's own cluster from the shared build artifact,
# run one fault-injection scenario, and merge its report-only evidence block
# into run.json. Any scenario oracle failure stays inside the chaos block; a
# harness, deploy, or cleanup failure turns the lane red.
set -Eeuo pipefail

: "${RUNS_DIR:?}" "${RUN_ID:?}" "${EXPECTED_COMMIT:?}" "${EXPECTED_VERSION:?}" "${IMAGE:?}"
: "${TOPOLOGY_ROLE:?}" "${TOPOLOGY_MASTER_HOST:?}" "${TOPOLOGY_WORKER_HOST:?}" "${TOPOLOGY_CLIENT_HOST:?}"
: "${CHAOS_MANIFEST:?}" "${CHAOS_SCENARIO:?}" "${CHAOS_SCENARIO_ID:?}" "${CHAOS_SCENARIO_TIMEOUT:?}"
if [[ "$TOPOLOGY_ROLE" != "client" ]]; then
  echo "topology: chaos workload must run as the client role, got $TOPOLOGY_ROLE" >&2
  exit 2
fi

cd /workspace
git config --global --add safe.directory /workspace

run_dir="$RUNS_DIR/$RUN_ID"
# A rerun must not inherit stale scenario evidence. The container runs as root,
# so the user-owned job directory cannot be cleared from outside.
rm -rf "$run_dir"
chaos_dir="$run_dir/chaos"
mkdir -p "$chaos_dir"

# Seeded aborted: a container killed during deploy or scenario execution reads
# as red until the fragment is merged over it.
python3 /cvtest/lanes/run_json_seed.py --out "$run_dir/run.json" --status aborted

manifest="$chaos_dir/manifest.json"
cp "$CHAOS_MANIFEST" "$manifest"

topology_args=(
  --role "$TOPOLOGY_ROLE"
  --master-host "$TOPOLOGY_MASTER_HOST"
  --worker-host "$TOPOLOGY_WORKER_HOST"
  --client-host "$TOPOLOGY_CLIENT_HOST"
)

teardown() {
  PYTHONPATH=/cvtest python3 -m cvdeploy down \
    --manifest "$manifest" \
    --log "$chaos_dir/teardown.log" \
    "${topology_args[@]}" || true
}
trap teardown EXIT

if ! PYTHONPATH=/cvtest python3 -m cvdeploy up \
    --manifest "$manifest" \
    --log "$chaos_dir/deploy.log" \
    "${topology_args[@]}"; then
  python3 /cvtest/lanes/run_json_seed.py --out "$run_dir/run.json" \
    --status deploy_failed --message "cvdeploy up failed"
  exit 1
fi

set +e
timeout --signal=TERM --kill-after=30s "$CHAOS_SCENARIO_TIMEOUT" \
  python3 /cvtest/lanes/chaos_runner.py \
  2>&1 | tee "$chaos_dir/chaos.log"
runner_rc=${PIPESTATUS[0]}
set -e
echo "chaos: runner exit $runner_rc"

if [[ ! -f "$chaos_dir/scenario.json" ]]; then
  python3 /cvtest/lanes/run_json_seed.py --out "$run_dir/run.json" \
    --status failed --message "chaos runner produced no scenario (exit $runner_rc)"
  exit 1
fi

if ! python3 /cvtest/lanes/chaos_merge.py \
    --fragment "$chaos_dir/scenario.json" \
    --run-json "$run_dir/run.json" \
    --chaos-dir "$chaos_dir"; then
  python3 /cvtest/lanes/run_json_seed.py --out "$run_dir/run.json" \
    --status failed --message "chaos fragment could not be merged"
  exit 1
fi

python3 - "$run_dir/run.json" <<'PY'
import json
import sys

sys.path.insert(0, "/cvtest")
from cvdeploy.result import now_iso

path = sys.argv[1]
with open(path, "r", encoding="utf-8") as handle:
    run = json.load(handle)
run["finished_at"] = now_iso()
with open(path, "w", encoding="utf-8") as handle:
    json.dump(run, handle, indent=2)
    handle.write("\n")
PY

if [[ -n "${HOST_UID:-}" ]]; then
  chown -R "$HOST_UID:${HOST_GID:-$HOST_UID}" "$RUNS_DIR" 2>/dev/null || true
fi
exit 0
