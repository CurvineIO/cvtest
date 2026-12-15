#!/usr/bin/env bash
# Integration profile: real master/worker paths from the upstream merge gate.
set -Eeuo pipefail

cd "${REPO_ROOT:-/workspace}"
jobs="${CARGO_BUILD_JOBS:-4}"

cargo test -p curvine-server --test follower_runtime_test \
  --jobs "$jobs" -- --test-threads=1
cargo test -p curvine-server --test journal_consistency_test \
  --jobs "$jobs" -- --test-threads=1
cargo test -p curvine-tests --features fault-injection --test replication_test \
  --jobs "$jobs" -- --test-threads=1
