#!/usr/bin/env bash
# LTP profile: the seven-suite campaign used by the historical full-chain reports.
set -Eeuo pipefail

cd "${REPO_ROOT:-/workspace}"
# shellcheck source=common.sh
source "$CVTEST_ROOT/lanes/profiles/common.sh"

build_core_fuse
with_cluster

rc=0
python3 "$CVTEST_ROOT/lanes/profiles/ltp_runner.py" \
  --mount "$(mount_path)" \
  --ltp "${LTP_ROOT:-/opt/ltp}" \
  --manifest "$CVTEST_ROOT/manifests/full-chain-profiles.json" \
  --out "$PROFILE_DIR/profile.json" || rc=$?
exit "$rc"
