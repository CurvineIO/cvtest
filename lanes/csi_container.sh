#!/usr/bin/env bash
# csi module: upstream curvine-csi gates taken from the checkout. No cluster,
# no Rust artifact; each gate keeps its own log and exit code.
set -Eeuo pipefail

: "${RUNS_DIR:?}" "${RUN_ID:?}" "${EXPECTED_COMMIT:?}" "${EXPECTED_VERSION:?}"

workspace="${WORKSPACE_DIR:-/workspace}"
cvtest="${CVTEST_DIR:-/cvtest}"
cd "$workspace/curvine-csi"

export PATH="${PATH}:/usr/local/go/bin"
export GOTOOLCHAIN="${CSI_GOTOOLCHAIN:-auto}"
export GOPROXY="${CSI_GOPROXY:-https://proxy.golang.org,direct}"
export GOMODCACHE="${GOMODCACHE:-/go/pkg/mod}"
export GOCACHE="${GOCACHE:-/root/.cache/go-build}"

race="${CSI_RACE:-0}"
case "$race" in
  0|1) ;;
  *) echo "CSI_RACE must be 0 or 1, got: $race" >&2; exit 2 ;;
esac

run_dir="$RUNS_DIR/$RUN_ID"
suite_dir="$run_dir/suites/csi_gates"
mkdir -p "$suite_dir"
gates="$suite_dir/gates.tsv"
: > "$gates"

python3 "$cvtest/lanes/run_json_seed.py" --out "$run_dir/run.json" --status aborted

gate_timeout="${CSI_GATE_TIMEOUT:-480}"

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
  printf '%s\t%s\t%s\n' "$name" "$rc" "$duration_ms" >> "$gates"
  echo "== $name: exit $rc (${duration_ms}ms)" | tee -a "$suite_dir/run.log"
  return "$rc"
}

fmt_gate() {
  local out
  if ! out=$(gofmt -l .); then
    return 1
  fi
  if [[ -n "$out" ]]; then
    printf 'These files are not gofmt-formatted:\n%s\n' "$out"
    return 1
  fi
  return 0
}
export -f fmt_gate

total_started_ms=$(date +%s%3N)
gate fmt bash -c fmt_gate || true
gate vet go vet ./... || true
gate unit go test ./pkg/csi/... -count=1 -json || true
if [[ "$race" == "1" ]]; then
  gate race go test -race ./pkg/csi/... -count=1 -json || true
fi
total_ms=$(( $(date +%s%3N) - total_started_ms ))

set +e
python3 "$cvtest/lanes/csi_merge.py" \
  --suite-dir "$suite_dir" \
  --run-json "$run_dir/run.json" \
  --duration-ms "$total_ms" \
  --race "$race"
merge_rc=$?
set -e

python3 - "$run_dir/run.json" "$cvtest" <<'PY'
import json
import sys

sys.path.insert(0, sys.argv[2])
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
