#!/usr/bin/env bash
# Lane B: self-contained deploy -> one cvtest suite -> teardown.
# Requires root (FUSE) and a filled-in manifest; see manifests/deploy-local.example.json
# and the schemas under schemas/.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
MANIFEST="${MANIFEST:-$HERE/manifests/deploy-local.json}"
SUITE="${SUITE:-ltp:posix-cv-smoke}"
CVTEST_BIN="${CVTEST_BIN:-$HERE/cvtest}"
RUNS_DIR="${RUNS_DIR:-$HERE/runs}"
PYTHON="${PYTHON:-python3}"
: "${TOPOLOGY_ROLE:?}" "${TOPOLOGY_MASTER_HOST:?}" "${TOPOLOGY_WORKER_HOST:?}" "${TOPOLOGY_CLIENT_HOST:?}"

if [[ ! -f "$MANIFEST" ]]; then
  echo "manifest not found: $MANIFEST" >&2
  exit 2
fi

export PYTHONPATH="$HERE${PYTHONPATH:+:$PYTHONPATH}"

exec "$PYTHON" -m cvdeploy run \
  --manifest "$MANIFEST" \
  --suite "$SUITE" \
  --cvtest-bin "$CVTEST_BIN" \
  --runs-dir "$RUNS_DIR" \
  --role "$TOPOLOGY_ROLE" \
  --master-host "$TOPOLOGY_MASTER_HOST" \
  --worker-host "$TOPOLOGY_WORKER_HOST" \
  --client-host "$TOPOLOGY_CLIENT_HOST" \
  "$@"
