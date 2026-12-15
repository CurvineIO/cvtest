#!/usr/bin/env bash
# curvine-ci module: the fmt and clippy gates upstream build.yml runs, taken
# straight from the checkout. No cluster, no artifact; each gate keeps its own
# log and exit code so a formatting diff does not hide behind a clippy error.
set -Eeuo pipefail

: "${RUNS_DIR:?}" "${RUN_ID:?}" "${EXPECTED_COMMIT:?}" "${EXPECTED_VERSION:?}"

cd /workspace
git config --global --add safe.directory /workspace

run_dir="$RUNS_DIR/$RUN_ID"
suite_dir="$run_dir/suites/curvine-ci_gates"
mkdir -p "$suite_dir"
gates="$suite_dir/gates.tsv"
: > "$gates"

# Same shape as nextest: this module has no cvdeploy step, so seed the v3
# run.json shell and let the merge script add the suite entries. The seed says
# aborted so a container killed mid-gate is red instead of a clean pass.
python3 /cvtest/lanes/run_json_seed.py --out "$run_dir/run.json" --status aborted

jobs="${CI_JOBS:-4}"
gate_timeout="${CI_GATE_TIMEOUT:-3300}"

gate() {
  local name="$1"
  shift
  local started_ms rc duration_ms
  started_ms=$(date +%s%3N)
  echo "== $name: $*" | tee -a "$suite_dir/run.log"
  set +e
  timeout --signal=INT --kill-after=60s "$gate_timeout" "$@" \
    >>"$suite_dir/$name.log" 2>&1
  rc=$?
  set -e
  duration_ms=$(( $(date +%s%3N) - started_ms ))
  printf '%s\t%s\t%s\n' "$name" "$rc" "$duration_ms" >>"$gates"
  echo "== $name: exit $rc (${duration_ms}ms)" | tee -a "$suite_dir/run.log"
  return "$rc"
}

total_started_ms=$(date +%s%3N)
# Commands mirror .github/workflows/build.yml (meta and clippy jobs): fmt is
# workspace-wide; clippy covers default-members plus the etcd service
# discovery variant that the default feature set never compiles.
gate fmt cargo fmt --check || true
gate clippy cargo clippy --all-targets --jobs "$jobs" \
  -- --deny=warnings --allow clippy::uninlined-format-args || true
gate clippy-etcd cargo clippy -p curvine-service-discovery --features etcd \
  --tests --jobs "$jobs" \
  -- --deny=warnings --allow clippy::uninlined-format-args || true
total_ms=$(( $(date +%s%3N) - total_started_ms ))

set +e
python3 /cvtest/lanes/curvine_ci_merge.py \
  --suite-dir "$suite_dir" \
  --run-json "$run_dir/run.json" \
  --duration-ms "$total_ms"
merge_rc=$?
set -e

python3 - "$run_dir/run.json" <<'PY'
import json
import os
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
exit "$merge_rc"
