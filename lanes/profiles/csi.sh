#!/usr/bin/env bash
# CSI profile: the unit-test gate that upstream runs on curvine-csi changes.
set -Eeuo pipefail

cd "${REPO_ROOT:-/workspace}/curvine-csi"

unformatted="$(gofmt -l .)"
if [[ -n "$unformatted" ]]; then
  echo "gofmt required for:" >&2
  echo "$unformatted" >&2
  exit 1
fi

go test ./pkg/csi/...
