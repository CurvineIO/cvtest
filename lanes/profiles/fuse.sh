#!/usr/bin/env bash
# FUSE profile: functional suite plus FUSE hot reload and git clone workloads.
set -Eeuo pipefail

cd "${REPO_ROOT:-/workspace}"
# shellcheck source=common.sh
source "$CVTEST_ROOT/lanes/profiles/common.sh"

build_core_fuse
with_cluster

json="$PROFILE_DIR/fuse-test.json"
rc=0
bash "$REPO_ROOT/build/dist/tests/fuse-test.sh" \
  -t "$(mount_path)/fuse-test" \
  --extended 1 \
  --json-output "$json" || rc=$?

concurrent_log="$PROFILE_DIR/concurrent-io.log"
concurrent_rc=0
python3 "$REPO_ROOT/curvine-tests/regression/tests/test_concurrent_io.py" \
  --path "$(mount_path)/concurrent-io" \
  --rounds 1 \
  --strict > "$concurrent_log" 2>&1 || concurrent_rc=$?

summary_rc=0
python3 "$CVTEST_ROOT/lanes/profiles/fuse_summary.py" \
  --json "$json" \
  --out "$PROFILE_DIR/profile.json" \
  --exit-code "$rc" \
  --concurrent-rc "$concurrent_rc" \
  --concurrent-log "$concurrent_log" || summary_rc=$?
if [[ "$rc" -eq 0 ]]; then
  rc="$summary_rc"
fi
exit "$rc"
