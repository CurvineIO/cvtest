#!/usr/bin/env bash
# nextest module: compile and run the workspace under cargo-nextest, classify
# every failure against the known-failure baseline, and write the run.json the
# lane aggregates. No cluster is deployed; this module only needs the checkout.
set -Eeuo pipefail

: "${RUNS_DIR:?}" "${RUN_ID:?}" "${EXPECTED_COMMIT:?}" "${EXPECTED_VERSION:?}" "${NEXTEST_CONFIG:?}" "${KNOWN_FAILURES:?}"

workspace="${WORKSPACE_DIR:-/workspace}"
cvtest="${CVTEST_DIR:-/cvtest}"

cd "$workspace"
git config --global --add safe.directory "$workspace"

run_dir="$RUNS_DIR/$RUN_ID"
suite_dir="$run_dir/suites/nextest_${NEXTEST_PROFILE:-ci-no-ufs}"
mkdir -p "$suite_dir"
junit_src="$workspace/target/nextest/${NEXTEST_PROFILE:-ci-no-ufs}/junit.xml"
# A stale JUnit must not stand in for this run's result.
rm -f "$junit_src"

# cvdeploy writes run.json when it deploys; this module has no cluster, so it
# seeds the same v3 shape and nextest_merge.py updates status/suites/attribution.
# Seeded aborted, not passed: a container killed mid-run leaves this file behind
# and must read as red, not as a clean run.
python3 "$cvtest/lanes/run_json_seed.py" --out "$run_dir/run.json" --status aborted

features_args=()
if [[ -n "${NEXTEST_FEATURES:-}" ]]; then
  features_args=(--features "$NEXTEST_FEATURES")
fi
# Flaky timing tests stay out of the known-failure baseline; a retry absorbs
# them while a deterministic failure still reds both attempts.
retries="${NEXTEST_RETRIES:-0}"
if [[ ! "$retries" =~ ^[0-9]+$ ]]; then
  echo "NEXTEST_RETRIES must be a non-negative integer, got: $retries" >&2
  exit 2
fi
retries_args=()
if (( retries > 0 )); then
  retries_args=(--retries "$retries")
fi
# Stale test-side cases are kept out of the nightly set until their fix lands
# upstream. nextest's emulated --skip only filters the positional test-name
# filters passed after `--`, so with no positive filter it discards nothing;
# a filterset exclusion is the form that actually skips. It is intersected
# with the profile's default filter like any command-line filterset.
skip_terms=()
skips_file="${NEXTEST_SKIPS:-}"
if [[ -n "$skips_file" && -f "$skips_file" ]]; then
  while IFS= read -r pattern; do
    pattern="${pattern%%#*}"
    pattern="${pattern#"${pattern%%[![:space:]]*}"}"
    pattern="${pattern%"${pattern##*[![:space:]]}"}"
    [[ -z "$pattern" ]] && continue
    # Each entry is binary_id::test_name, where binary_id is package::target.
    binary="${pattern%::*}"
    name="${pattern##*::}"
    if [[ "$binary" == "$name" ]]; then
      skip_terms+=( "test(=$name)" )
    else
      skip_terms+=( "(binary_id(=$binary) & test(=$name))" )
    fi
  done < "$skips_file"
fi
skip_args=()
if (( ${#skip_terms[@]} > 0 )); then
  skip_expr="not ("
  for term in "${skip_terms[@]}"; do
    if [[ "$skip_expr" != "not (" ]]; then
      skip_expr+=" | "
    fi
    skip_expr+="$term"
  done
  skip_expr+=")"
  skip_args=(-E "$skip_expr")
fi
started_ms=$(date +%s%3N)
set +e
timeout --signal=INT --kill-after=60s "${NEXTEST_TIMEOUT:-7200}" \
  cargo nextest run \
    --config-file "$NEXTEST_CONFIG" \
    --workspace \
    --profile "${NEXTEST_PROFILE:-ci-no-ufs}" \
    "${features_args[@]}" \
    "${retries_args[@]}" \
    --no-fail-fast \
    --final-status-level=skip \
    "${skip_args[@]}" \
  2>&1 | tee "$suite_dir/run.log"
test_rc=${PIPESTATUS[0]}
set -e
duration_ms=$(( $(date +%s%3N) - started_ms ))

if [[ -f "$junit_src" ]]; then
  cp "$junit_src" "$suite_dir/junit.xml"
  python3 "$workspace/curvine-tests/regression/nextest_junit_to_summary.py" \
    "$suite_dir" --junit "$suite_dir/junit.xml" \
    >>"$suite_dir/convert.log" 2>&1 || true
fi
if [[ -f "$suite_dir/test_summary.json" ]]; then
  python3 "$cvtest/tools/known_failures.py" \
    --summary "$suite_dir/test_summary.json" \
    --baseline "$KNOWN_FAILURES" \
    --output "$suite_dir/known_failures.json" \
    >>"$suite_dir/classify.log" 2>&1 || true
fi

set +e
python3 "$cvtest/lanes/nextest_merge.py" \
  --nextest-dir "$suite_dir" \
  --run-json "$run_dir/run.json" \
  --duration-ms "$duration_ms" \
  --test-rc "$test_rc" \
  --profile "${NEXTEST_PROFILE:-ci-no-ufs}"
merge_rc=$?
set -e

python3 - "$run_dir/run.json" "$cvtest" <<'PY'
import json
import os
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
