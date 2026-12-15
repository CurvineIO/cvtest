#!/usr/bin/env bash
# Daily profile: the regression Portal one-shot path (unittest, coverage, FIO, FUSE).
set -Eeuo pipefail

cd "${REPO_ROOT:-/workspace}"
# shellcheck source=common.sh
source "$CVTEST_ROOT/lanes/profiles/common.sh"

build_core_fuse
with_cluster

results="$PROFILE_DIR/regression_result"
mkdir -p "$results"
rc=0
python3 curvine-tests/regression/build-server.py \
  --project-path "$REPO_ROOT" \
  --results-dir "$results" \
  --run-once \
  --nextest-profile "${NEXTEST_PROFILE:-ci-no-ufs}" \
  --summary-to-markdown "$PROFILE_DIR/summary.md" || rc=$?

summary_rc=0
python3 "$CVTEST_ROOT/lanes/profiles/daily_summary.py" \
  --results "$results" \
  --out "$PROFILE_DIR/profile.json" \
  --exit-code "$rc" || summary_rc=$?
if [[ "$rc" -eq 0 ]]; then
  rc="$summary_rc"
fi
exit "$rc"
