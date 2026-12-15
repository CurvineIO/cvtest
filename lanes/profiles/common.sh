#!/usr/bin/env bash
# Shared build/deploy helpers for one full-chain profile container.
set -Eeuo pipefail

: "${PROFILE:?}" "${REPO_ROOT:?}" "${CVTEST_ROOT:?}" "${PROFILE_DIR:?}" "${IMAGE:?}"
: "${TOPOLOGY_ROLE:?}" "${TOPOLOGY_MASTER_HOST:?}" "${TOPOLOGY_WORKER_HOST:?}" "${TOPOLOGY_CLIENT_HOST:?}"

if [[ "$TOPOLOGY_ROLE" != "client" ]]; then
  echo "topology: profile workload must run as the client role, got $TOPOLOGY_ROLE" >&2
  exit 2
fi

TOPOLOGY_ARGS=(
  --role "$TOPOLOGY_ROLE"
  --master-host "$TOPOLOGY_MASTER_HOST"
  --worker-host "$TOPOLOGY_WORKER_HOST"
  --client-host "$TOPOLOGY_CLIENT_HOST"
)

INSTANCE_ID="${INSTANCE_ID:-p1-fullchain-${PROFILE}}"
MOUNT_PATH="${MOUNT_PATH:-/curvine-fuse}"
MANIFEST="${MANIFEST:-${PROFILE_DIR}/manifest.json}"
BUILD_LOG="${BUILD_LOG:-${PROFILE_DIR}/build.log}"
DEPLOY_LOG="${DEPLOY_LOG:-${PROFILE_DIR}/deploy.log}"
CARGO_BUILD_JOBS="${CARGO_BUILD_JOBS:-4}"
PROFILE_DEBUG="${PROFILE_DEBUG:-line-tables-only}"

export CARGO_BUILD_JOBS
export CARGO_PROFILE_DEV_DEBUG="$PROFILE_DEBUG"
export CARGO_PROFILE_TEST_DEBUG="$PROFILE_DEBUG"
export CARGO_INCREMENTAL=0

mkdir -p "$PROFILE_DIR"

build_core_fuse() {
  echo "profile ${PROFILE}: building core and fuse"
  make build ARGS='-p core -p fuse' 2>&1 | tee "$BUILD_LOG"
}

write_manifest() {
  python3 "$CVTEST_ROOT/lanes/profile_manifest.py" \
    --repo "$REPO_ROOT" \
    --image "$IMAGE" \
    --instance "$INSTANCE_ID" \
    --mount "$MOUNT_PATH" \
    --out "$MANIFEST"
}

deploy() {
  PYTHONPATH="$CVTEST_ROOT" python3 -m cvdeploy up \
    --manifest "$MANIFEST" \
    --log "$DEPLOY_LOG" \
    "${TOPOLOGY_ARGS[@]}"
}

teardown() {
  PYTHONPATH="$CVTEST_ROOT" python3 -m cvdeploy down \
    --manifest "$MANIFEST" \
    --log "$DEPLOY_LOG" \
    "${TOPOLOGY_ARGS[@]}" || true
}

with_cluster() {
  write_manifest
  deploy
  trap teardown EXIT
}

mount_path() {
  echo "$MOUNT_PATH"
}
