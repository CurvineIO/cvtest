#!/usr/bin/env bash
# Run the repository unit tests without installing the package.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export PYTHONPATH="$(dirname "$HERE")${PYTHONPATH:+:$PYTHONPATH}"
exec python3 -m unittest discover -s "$HERE" -p 'test_*.py' -v
