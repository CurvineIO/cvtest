#!/usr/bin/env bash
# Container half of the main lane: build build/dist, validate its provenance,
# then deploy and run one suite through cvdeploy.
set -Eeuo pipefail

: "${MANIFEST:?}" "${RUNS_DIR:?}" "${RUN_ID:?}" "${SUITE:?}" "${EXPECTED_COMMIT:?}" "${EXPECTED_VERSION:?}"
: "${TOPOLOGY_ROLE:?}" "${TOPOLOGY_MASTER_HOST:?}" "${TOPOLOGY_WORKER_HOST:?}" "${TOPOLOGY_CLIENT_HOST:?}"
if [[ "$TOPOLOGY_ROLE" != "client" ]]; then
  echo "topology: container workload must run as the client role, got $TOPOLOGY_ROLE" >&2
  exit 2
fi

cd /workspace
git config --global --add safe.directory /workspace

# LTP's syscalls suite probes interfaces the image cannot ship: the kernel
# config for tst_kconfig, loop devices for ioctl_loop*, and iproute2 for the
# net scripts. Supply them here so an environment gap does not read as a
# product failure. Every step is best effort; the suite still gets the
# evidence either way.
if [[ ! -e /proc/config.gz && ! -f "/boot/config-$(uname -r)" ]]; then
  echo "lane: no kernel config visible; tst_kconfig cases will skip" >&2
fi
# The container /dev is a tmpfs populated from host nodes at start and has no
# udev, so a loop node exists only if docker copied it. LTP probes many minors
# and TBROKs on one that loop-control reports free but /dev lacks, so create
# the whole range up front.
[[ -e /dev/loop-control ]] || mknod /dev/loop-control c 10 237 2>/dev/null || true
for minor in $(seq 0 255); do
  [[ -e "/dev/loop$minor" ]] || mknod "/dev/loop$minor" b 7 "$minor" 2>/dev/null || true
done
# LTP's tst_cgroup enables controllers from the cgroup-v2 root, which rejects
# that while a process (the container's PID 1) sits there. Evacuate PID 1 into
# a child so the suite can create and manage its own groups. Only touch the
# root of a private cgroup namespace; under the host namespace PID 1 is not
# ours to move.
if [[ -f /sys/fs/cgroup/cgroup.controllers \
      && "$(cut -d: -f3 /proc/self/cgroup)" == "/" ]]; then
  mkdir -p /sys/fs/cgroup/lane 2>/dev/null || true
  if echo 1 > /sys/fs/cgroup/lane/cgroup.procs 2>/dev/null; then
    echo "lane: moved pid 1 under /sys/fs/cgroup/lane for tst_cgroup" >&2
  fi
fi
if ! command -v ip >/dev/null 2>&1; then
  # A repo that hangs must not eat the suite budget: bound every attempt, and
  # escalate to SIGKILL because dnf/yum can ignore SIGTERM while a repo hangs.
  # Older lane images ship without iproute and their repos are often
  # unreachable, so keep a best-effort top-up for the few net tests that need ip.
  timeout -k 5 30 dnf -y -q install iproute >/dev/null 2>&1 \
    || timeout -k 5 30 microdnf -y install iproute >/dev/null 2>&1 \
    || timeout -k 5 30 yum -y -q install iproute >/dev/null 2>&1 \
    || echo "lane: iproute2 unavailable; net tests will fail on setup" >&2
fi

# xfstests needs a tree, xfs_io/bc/attr for the curated generic group, and a
# /sbin/mount.fuse.curvine helper (FSTYP=fuse mounts through it). The image
# ships none of them, so build them here; a gap then reads as an aborted
# suite in run.json instead of a product failure. Every step is best effort.
if [[ "$SUITE" == xfstests:* ]]; then
  if [[ ! -x /opt/xfstests/check ]]; then
    if command -v dnf >/dev/null 2>&1; then
      # dnf can ignore SIGTERM while a repo hangs; -k turns that into a kill.
      timeout -k 15 180 dnf -y -q install libacl-devel libtool xfsprogs xfsprogs-devel bc attr \
        >/dev/null 2>&1 \
        || echo "lane: cannot install xfstests build prerequisites" >&2
    fi
    # Cloning xfstests is the expensive part; keep it inside the suite budget.
    timeout -k 30 1200 bash /cvtest/tools/xfstests/install-xfstests.sh /opt/xfstests \
      || echo "lane: xfstests install failed; the suite will abort" >&2
  fi
  # xfstests mounts TEST_DIR/SCRATCH_MNT with `mount -t fuse.curvine`, which
  # execs this helper as `mount.fuse.curvine <dev> <dir> [-o opts]`. mount(8)
  # blocks until the helper exits, so the FUSE client must be detached after
  # the mount is visible; execing it directly deadlocks the first test. Source
  # and options are ignored: the deploy config already carries the defaults.
  cat > /sbin/mount.fuse.curvine <<'HELPER'
#!/bin/sh
log=/tmp/mount.fuse.curvine.log
# xfstests remounts TEST_DIR even when deploy already mounted it; mounting a
# second daemon over a live mount would stack filesystems, so reuse the one
# that is there. A mount whose daemon died answers ENOTCONN, so probe it
# before trusting /proc/mounts and clear the stale entry.
if awk -v mnt="$2" '$2 == mnt && $3 ~ /^fuse/ { found = 1 } END { exit !found }' /proc/mounts; then
  stat "$2" >/dev/null 2>&1 && exit 0
  umount -l "$2" 2>/dev/null || true
fi
# TEST_DIR/SCRATCH_MNT are directories inside the deploy mount. xfstests
# treats them as filesystems: init_rc and _check_mounted_on require each to be
# a mount point, and tests umount/mount them across cycles. A second daemon
# over a namespace subdirectory would expose the root again and re-alias the
# two trees, so bind the directory onto itself: same tree, same fuse type, and
# a real mount point the umount/mount cycles can restore.
if findmnt -rn -o FSTYPE -T "$2" 2>/dev/null | grep -q '^fuse'; then
  mount --bind "$2" "$2" >"$log" 2>&1 && exit 0
  echo "mount.fuse.curvine: cannot bind $2" >&2
  cat "$log" >&2
  exit 1
fi
# A daemon started seconds after deploy readiness can exit before the master
# answers its registration; that transient must not abort the whole suite.
attempt=0
while [ "$attempt" -lt 3 ]; do
  /workspace/build/dist/lib/curvine-fuse \
    --conf /workspace/build/dist/conf/curvine-cluster.toml \
    --mnt-path "$2" >"$log" 2>&1 &
  pid=$!
  i=0
  while [ "$i" -lt 150 ]; do
    if grep -qs " $2 fuse" /proc/mounts; then
      exit 0
    fi
    kill -0 "$pid" 2>/dev/null || break
    i=$((i + 1))
    sleep 0.2
  done
  if kill -0 "$pid" 2>/dev/null; then
    echo "mount.fuse.curvine: mount at $2 did not appear" >&2
    kill "$pid" 2>/dev/null || true
    cat "$log" >&2
    exit 1
  fi
  attempt=$((attempt + 1))
  # check captures the helper's stderr into the test's output, so a retry
  # that succeeds must stay quiet; only total failure explains itself.
  [ "$attempt" -lt 3 ] && sleep 1
done
echo "mount.fuse.curvine: fuse exited before mounting $2" >&2
cat "$log" >&2
exit 1
HELPER
  chmod 0755 /sbin/mount.fuse.curvine
fi

work="$RUNS_DIR/work"
build_version="/workspace/build/dist/build-version"
mkdir -p "$work"
started=$(date -u +%Y-%m-%dT%H:%M:%SZ)
started_epoch=$(date +%s)

record_failure() {
  local reason=$1
  local message=$2
  local code=$3
  local args=(
    --manifest "$MANIFEST"
    --run-dir "$RUNS_DIR/build-failure"
    --reason "$reason"
    --message "$message"
    --build-exit-code "$code"
    --started-at "$started"
    --finished-at "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    --cvtest-bin /cvtest/cvtest
  )
  if [[ -f "$work/build.log" ]]; then
    args+=(--build-log "$work/build.log")
  fi
  if [[ -f "$build_version" ]]; then
    args+=(--build-version "$build_version")
  fi
  PYTHONPATH=/cvtest python3 -m cvdeploy record-build-failure "${args[@]}" || true
}

if [[ -n "${BUILD_VERSION:-}" ]]; then
  record_failure build_failed "BUILD_VERSION must be unset; the git identity must drive package_version" 1
  exit 1
fi

if [[ "${SKIP_BUILD:-0}" == "1" ]]; then
  # Phase 2: the lane built once and mounted a private copy of the cached
  # artifact; only its provenance is checked below.
  echo "lane: SKIP_BUILD=1, using the mounted build/dist" >&2
else
  # Build only what deploy and the FUSE suite need. Full `make build` runs
  # `npm install` in curvine-web/webui, rewriting package-lock.json and leaving
  # the checkout dirty for the next run.
  set +e
  make build ARGS='-p core -p fuse' 2>&1 | tee "$work/build.log"
  build_rc=${PIPESTATUS[0]}
  set -e
  if [[ "$build_rc" -ne 0 ]]; then
    record_failure build_failed "make build exited $build_rc" "$build_rc"
    exit 1
  fi

  if [[ -n "$(git status --porcelain -uno)" ]]; then
    record_failure build_failed "make build modified tracked files" 0
    exit 1
  fi
fi

if [[ ! -f "$build_version" ]]; then
  record_failure build_dir_missing "missing $build_version in the build dist" 0
  exit 1
fi

package_version=$(sed -n 's/^package_version=//p' "$build_version" | head -n 1)
commit=$(sed -n 's/^commit=//p' "$build_version" | head -n 1)
if [[ "$package_version" != "$EXPECTED_VERSION" ]]; then
  record_failure build_version_unreadable \
    "package_version ${package_version:-<empty>} != expected $EXPECTED_VERSION" 0
  exit 1
fi
if [[ ! "$commit" =~ ^[0-9a-f]{7,40}$ ]]; then
  record_failure build_version_unreadable "build-version commit is invalid: ${commit:-<empty>}" 0
  exit 1
fi
case "$EXPECTED_COMMIT" in
  "$commit"*) ;;
  *)
    record_failure build_version_unreadable \
      "build-version commit $commit is not a prefix of $EXPECTED_COMMIT" 0
    exit 1
    ;;
esac

python3 - "$MANIFEST" <<'PY'
import json
import os
import subprocess
import sys

path = sys.argv[1]
if os.environ.get("SKIP_BUILD") == "1":
    # The build job already recorded the toolchain; probing it here makes
    # every suite container reinstall rustup for a value nobody reads.
    toolchain = "prebuilt"
else:
    lines = subprocess.run(
        ["rustc", "-Vv"], stdout=subprocess.PIPE, text=True, check=False
    ).stdout.splitlines()
    toolchain = lines[0].strip() if lines else "unknown"
with open(path, "r", encoding="utf-8") as handle:
    manifest = json.load(handle)
manifest["build"]["toolchain"] = toolchain
with open(path, "w", encoding="utf-8") as handle:
    json.dump(manifest, handle, indent=2)
    handle.write("\n")
PY

# The suite budget starts when cvdeploy starts: a cold build must not eat the
# suite's own cap. The container budget still bounds everything from container
# start (build included), and 120 s cover the kill, teardown and run.json.
suite_deadline=0
if [[ "${SUITE_BUDGET:-0}" -gt 0 ]]; then
  suite_deadline=$(( $(date +%s) + SUITE_BUDGET - 120 ))
  if [[ "${CONTAINER_BUDGET:-0}" -gt 0 ]]; then
    outer_deadline=$(( started_epoch + CONTAINER_BUDGET - 120 ))
    if (( outer_deadline < suite_deadline )); then
      suite_deadline=$outer_deadline
    fi
  fi
fi

topology_args=(
  --role "$TOPOLOGY_ROLE"
  --master-host "$TOPOLOGY_MASTER_HOST"
  --worker-host "$TOPOLOGY_WORKER_HOST"
  --client-host "$TOPOLOGY_CLIENT_HOST"
)

set +e
if [[ "${KEEP_CLUSTER:-0}" == "1" ]]; then
  PYTHONPATH=/cvtest python3 -m cvdeploy run \
    --manifest "$MANIFEST" \
    --suite "$SUITE" \
    --cvtest-bin /cvtest/cvtest \
    --runs-dir "$RUNS_DIR" \
    --run-id "$RUN_ID" \
    --suite-deadline "$suite_deadline" \
    "${topology_args[@]}" \
    --keep-cluster
else
  PYTHONPATH=/cvtest python3 -m cvdeploy run \
    --manifest "$MANIFEST" \
    --suite "$SUITE" \
    --cvtest-bin /cvtest/cvtest \
    --runs-dir "$RUNS_DIR" \
    --run-id "$RUN_ID" \
    --suite-deadline "$suite_deadline" \
    "${topology_args[@]}"
fi
rc=$?
set -e
lane_rc="$rc"

# cvdeploy writes straight into $RUNS_DIR/$RUN_ID, the directory the host
# wrapper already named, so no evidence tree has to be hoisted afterwards.

# Source-level suite. It runs after deploy/teardown so cluster resources are
# already released, and a failure here does not erase the deploy evidence.
nextest_failed=0
if [[ "${RUN_NEXTEST:-1}" == "1" ]]; then
  nextest_dir="$RUNS_DIR/$RUN_ID/suites/nextest_${NEXTEST_PROFILE}"
  mkdir -p "$nextest_dir"
  junit_src="/workspace/target/nextest/$NEXTEST_PROFILE/junit.xml"
  # A stale JUnit must not stand in for this run's result.
  rm -f "$junit_src"
  features_args=()
  if [[ -n "${NEXTEST_FEATURES:-}" ]]; then
    features_args=(--features "$NEXTEST_FEATURES")
  fi
  started_ms=$(date +%s%3N)
  set +e
  timeout --signal=INT --kill-after=60s "${NEXTEST_TIMEOUT:-7200}" \
    cargo nextest run \
      --config-file "$NEXTEST_CONFIG" \
      --workspace \
      --profile "$NEXTEST_PROFILE" \
      "${features_args[@]}" \
      --no-fail-fast \
      --final-status-level=skip \
    2>&1 | tee "$nextest_dir/run.log"
  test_rc=${PIPESTATUS[0]}
  set -e
  duration_ms=$(( $(date +%s%3N) - started_ms ))
  if [[ -f "$junit_src" ]]; then
    cp "$junit_src" "$nextest_dir/junit.xml"
    python3 /workspace/curvine-tests/regression/nextest_junit_to_summary.py \
      "$nextest_dir" --junit "$nextest_dir/junit.xml" \
      >>"$nextest_dir/convert.log" 2>&1 || true
  fi
  if [[ -f "$nextest_dir/test_summary.json" ]]; then
    python3 /cvtest/tools/known_failures.py \
      --summary "$nextest_dir/test_summary.json" \
      --baseline "$KNOWN_FAILURES" \
      --output "$nextest_dir/known_failures.json" \
      >>"$nextest_dir/classify.log" 2>&1 || true
  fi
  # Merge + vote live in lanes/nextest_merge.py: known-only failures keep the
  # lane green (status known_failures), new or unclassified ones turn it red
  # with a phase=tests attribution. The exit code is the suite verdict.
  set +e
  python3 /cvtest/lanes/nextest_merge.py \
    --nextest-dir "$nextest_dir" \
    --run-json "$RUNS_DIR/$RUN_ID/run.json" \
    --duration-ms "$duration_ms" \
    --test-rc "$test_rc" \
    --profile "$NEXTEST_PROFILE"
  merge_rc=$?
  set -e
  if [[ "$merge_rc" -ne 0 ]]; then
    nextest_failed=1
  fi
  if [[ "$lane_rc" -eq 0 && "$nextest_failed" -eq 1 ]]; then
    lane_rc=1
  fi
fi

# cvdeploy runs as root, so the host wrapper could not archive build evidence
# into the run dir. Hand the evidence tree back to the invoking user.
if [[ -n "${HOST_UID:-}" ]]; then
  chown -R "$HOST_UID:${HOST_GID:-$HOST_UID}" "$RUNS_DIR" 2>/dev/null || true
fi
exit "$lane_rc"
