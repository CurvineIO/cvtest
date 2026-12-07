#!/usr/bin/env bash
# Lane B: self-contained deploy -> one cvtest suite -> teardown.
# Requires root (FUSE) and a filled-in manifest; see manifests/deploy-local.example.json
# and docs/deploy-contract.md.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
MANIFEST="${MANIFEST:-$HERE/manifests/deploy-local.json}"
SUITE="${SUITE:-ltp:posix-cv-smoke}"
CVTEST_BIN="${CVTEST_BIN:-$HERE/cvtest}"
RUNS_DIR="${RUNS_DIR:-$HERE/runs}"
PYTHON="${PYTHON:-python3}"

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
  "$@"
