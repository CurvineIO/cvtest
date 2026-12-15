#!/usr/bin/env bash
# Performance profile: metadata and FIO benchmarks, report only.
set -Eeuo pipefail

cd "${REPO_ROOT:-/workspace}"
# shellcheck source=common.sh
source "$CVTEST_ROOT/lanes/profiles/common.sh"

build_core_fuse
with_cluster

rc=0
python3 "$CVTEST_ROOT/lanes/profiles/perf_runner.py" \
  --repo "$REPO_ROOT" \
  --mount "$(mount_path)" \
  --baseline "$CVTEST_ROOT/config/full-chain-perf-baseline.json" \
  --out "$PROFILE_DIR/profile.json" || rc=$?
exit "$rc"
