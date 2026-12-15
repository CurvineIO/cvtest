#!/usr/bin/env bash
# perf module: deploy this job's own cluster from the shared build artifact and
# run the metadata + FIO benchmarks. The benchmark stays report-only (phase 1
# contract): measurements land in run.json's performance block, and a failed
# row does not turn the lane red. A job that cannot deploy or measure at all
# does fail, because there is nothing to report.
set -Eeuo pipefail

: "${RUNS_DIR:?}" "${RUN_ID:?}" "${EXPECTED_COMMIT:?}" "${EXPECTED_VERSION:?}" "${IMAGE:?}"
: "${TOPOLOGY_ROLE:?}" "${TOPOLOGY_MASTER_HOST:?}" "${TOPOLOGY_WORKER_HOST:?}" "${TOPOLOGY_CLIENT_HOST:?}"
if [[ "$TOPOLOGY_ROLE" != "client" ]]; then
  echo "topology: container workload must run as the client role, got $TOPOLOGY_ROLE" >&2
  exit 2
fi

cd /workspace
git config --global --add safe.directory /workspace

run_dir="$RUNS_DIR/$RUN_ID"
# A rerun must not inherit a previous measurement. The executor cannot clear
# this directory itself: the container runs as root, so the files it left are
# not removable from the user-owned job directory.
rm -rf "$run_dir"
perf_dir="$run_dir/perf"
mkdir -p "$perf_dir"

# Seeded aborted, not passed: a container killed during deploy or measurement
# leaves this file behind and must read as red. perf_merge.py replaces it with
# the job verdict once the measurement has been merged.
python3 /cvtest/lanes/run_json_seed.py --out "$run_dir/run.json" --status aborted

manifest="$perf_dir/manifest.json"
if [[ -n "${PERF_MANIFEST:-}" ]]; then
  cp "$PERF_MANIFEST" "$manifest"
else
  python3 /cvtest/lanes/profile_manifest.py \
    --repo /workspace \
    --image "$IMAGE" \
    --instance "p2-perf-${RUN_ID}" \
    --mount /curvine-fuse \
    --out "$manifest" >/dev/null
fi

topology_args=(
  --role "$TOPOLOGY_ROLE"
  --master-host "$TOPOLOGY_MASTER_HOST"
  --worker-host "$TOPOLOGY_WORKER_HOST"
  --client-host "$TOPOLOGY_CLIENT_HOST"
)

teardown() {
  PYTHONPATH=/cvtest python3 -m cvdeploy down \
    --manifest "$manifest" \
    --log "$perf_dir/teardown.log" \
    "${topology_args[@]}" || true
}
trap teardown EXIT

if ! PYTHONPATH=/cvtest python3 -m cvdeploy up \
    --manifest "$manifest" \
    --log "$perf_dir/deploy.log" \
    "${topology_args[@]}"; then
  python3 /cvtest/lanes/run_json_seed.py --out "$run_dir/run.json" \
    --status deploy_failed --message "cvdeploy up failed"
  exit 1
fi

set +e
fio_args=()
[[ -n "${PERF_FIO_FILE_SIZE:-}" ]] && fio_args+=(--fio-file-size "$PERF_FIO_FILE_SIZE")
[[ -n "${PERF_FIO_THREADS:-}" ]] && fio_args+=(--fio-threads "$PERF_FIO_THREADS")
[[ -n "${PERF_FIO_TIMEOUT:-}" ]] && fio_args+=(--fio-timeout "$PERF_FIO_TIMEOUT")
timeout --signal=TERM --kill-after=30s "${PERF_TIMEOUT:-2100}" \
  python3 /cvtest/lanes/profiles/perf_runner.py \
    --repo /workspace \
    --mount /curvine-fuse \
    --conf /workspace/build/dist/conf/curvine-cluster.toml \
    --baseline /cvtest/config/full-chain-perf-baseline.json \
    --small-file-count "${PERF_SMALL_FILE_COUNT:-5000}" \
    --threads "${PERF_THREADS:-40}" \
    --out "$perf_dir/profile.json" \
    "${fio_args[@]}" \
  2>&1 | tee "$perf_dir/perf.log"
perf_rc=${PIPESTATUS[0]}
set -e
echo "perf: runner exit $perf_rc"

if [[ ! -f "$perf_dir/profile.json" ]]; then
  python3 /cvtest/lanes/run_json_seed.py --out "$run_dir/run.json" \
    --status failed --message "perf runner produced no profile (exit $perf_rc)"
  exit 1
fi

# A profile with both tables empty means nothing was measured: the runner
# still wrote the fragment, so the existence check above cannot catch it.
if ! python3 - "$perf_dir/profile.json" <<'PY'
import json, sys
with open(sys.argv[1], encoding="utf-8") as handle:
    perf = json.load(handle).get("performance") or {}
sys.exit(0 if perf.get("metadata") or perf.get("fio") else 1)
PY
then
  python3 /cvtest/lanes/run_json_seed.py --out "$run_dir/run.json" \
    --status failed --message "perf runner produced no measurements (exit $perf_rc)"
  exit 1
fi

if ! python3 /cvtest/lanes/perf_merge.py \
    --profile-json "$perf_dir/profile.json" \
    --run-json "$run_dir/run.json" \
    --perf-dir "$perf_dir"; then
  python3 /cvtest/lanes/run_json_seed.py --out "$run_dir/run.json" \
    --status failed --message "perf fragment could not be merged"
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
