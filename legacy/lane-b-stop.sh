#!/usr/bin/env bash
# Best-effort teardown for the Lane B oneshot unit (systemd ExecStopPost).
# Covers cancellations, timeout kills and failures that end the unit before
# lane-b.sh reached its own teardown; down on a stopped cluster is a no-op.
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
MANIFEST="${MANIFEST:-$HERE/manifests/deploy-local.json}"
PYTHON="${PYTHON:-python3}"
: "${TOPOLOGY_ROLE:?}" "${TOPOLOGY_MASTER_HOST:?}" "${TOPOLOGY_WORKER_HOST:?}" "${TOPOLOGY_CLIENT_HOST:?}"

if [[ ! -f "$MANIFEST" ]]; then
  echo "manifest not found: $MANIFEST; nothing to tear down" >&2
  exit 0
fi

export PYTHONPATH="$HERE${PYTHONPATH:+:$PYTHONPATH}"

exec "$PYTHON" -m cvdeploy down \
  --manifest "$MANIFEST" \
  --role "$TOPOLOGY_ROLE" \
  --master-host "$TOPOLOGY_MASTER_HOST" \
  --worker-host "$TOPOLOGY_WORKER_HOST" \
  --client-host "$TOPOLOGY_CLIENT_HOST"
