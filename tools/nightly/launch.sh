#!/usr/bin/env bash
# Enter the docker group for the lane and run the deterministic nightly.
# systemd user managers often predate the docker group, so sg applies it here.
set -euo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
exec /usr/bin/sg docker -c "exec /usr/bin/python3 '$REPO/tools/nightly/run.py'"
