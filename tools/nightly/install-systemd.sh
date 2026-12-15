#!/usr/bin/env bash
# Install the local nightly as a systemd user timer.
#
# The timer runs the deterministic half only: plan -> lane -> sanitized report
# draft. It never publishes. Nothing is enabled unless --enable is passed, so
# the first install can be reviewed before it starts a multi-hour lane.
#
# Usage: tools/nightly/install-systemd.sh [--enable] [--calendar '*-*-* 02:30:00']
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
ENV_DIR="$HOME/.config/cvtest"
ENV_FILE="$ENV_DIR/nightly.env"
CALENDAR="*-*-* 02:30:00"
ENABLE=0

while [ $# -gt 0 ]; do
    case "$1" in
        --enable) ENABLE=1 ;;
        --calendar) CALENDAR="$2"; shift ;;
        *) echo "install-systemd: unknown argument $1" >&2; exit 2 ;;
    esac
    shift
done

install -d "$UNIT_DIR" "$ENV_DIR"
if [ ! -f "$ENV_FILE" ]; then
    cat > "$ENV_FILE" <<EOF
# cvtest local nightly. Edit scope here; the installer never overwrites it.
# REPO_DIR must be a dedicated clone: FETCH=1 moves it to REMOTE/BRANCH and
# refuses to run if the clone has local commits or a dirty tree.
REPO_DIR=/data/curvine-nightly
FETCH=1
REMOTE=origin
BRANCH=main
# Provide an image carrying /opt/xfstests: the default scope includes
# xfstests:generic. Empty SUITES keeps the built-in scope.
IMAGE=curvine/curvine-tests@sha256:7f756193ea488421699421eaaae451210f20cbb06a6ef6f17d6628f241d7a892
SUITES=
RUN_NEXTEST=1
RUN_PERF=1
CONCURRENCY=1
RUNS_ROOT=/data/cvtest-nightly-runs
EOF
    chmod 600 "$ENV_FILE"
    echo ">> wrote $ENV_FILE (review the scope)"
fi

cat > "$UNIT_DIR/cvtest-nightly.service" <<EOF
[Unit]
Description=cvtest local nightly container lane
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
WorkingDirectory=$REPO
EnvironmentFile=$ENV_FILE
# The user manager may predate the docker group; launch.sh applies it via sg.
ExecStart=$REPO/tools/nightly/launch.sh
TimeoutStartSec=8h
Nice=5
EOF

cat > "$UNIT_DIR/cvtest-nightly.timer" <<EOF
[Unit]
Description=Run the cvtest local nightly

[Timer]
OnCalendar=$CALENDAR
Persistent=true
RandomizedDelaySec=10m

[Install]
WantedBy=timers.target
EOF

systemctl --user daemon-reload
echo ">> installed $UNIT_DIR/cvtest-nightly.{service,timer}"
echo ">> calendar: $CALENDAR"
if [ "$ENABLE" = 1 ]; then
    systemctl --user enable --now cvtest-nightly.timer
    systemctl --user list-timers cvtest-nightly.timer --no-pager
else
    echo ">> not enabled; review $ENV_FILE, then run:"
    echo "   systemctl --user enable --now cvtest-nightly.timer"
fi
