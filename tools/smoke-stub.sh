#!/usr/bin/env bash
# No-LTP deploy smoke: deploy -> stub cvtest suite -> teardown -> run.json.
#
# Runs as a normal user with fuse.enabled=false. A generated stub cvtest emits
# the cvtest v1 JSON contract, so the real LTP install and a mount are not
# needed. Evidence goes to a temporary directory and is removed on success.
#
# Required:
#   SMOKE_ARTIFACT=/path/to/curvine-<version>.tar.gz
# Optional:
#   SMOKE_VERSION=<package_version>   default: read from build-version in the tarball
#   SMOKE_SHA256=<64 hex>             default: sha256 of SMOKE_ARTIFACT
#   SMOKE_KEEP=1                      keep the temporary evidence directory
#   TMPDIR=<dir>                      parent for the temporary directory (/tmp)
set -euo pipefail

usage() {
  sed -n '2,14p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

if [[ "${1:-}" == "-h" || "${1:-}" == "--help" ]]; then
  usage
  exit 0
fi

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ARTIFACT="${SMOKE_ARTIFACT:-}"
PYTHON="${PYTHON:-python3}"

fail_usage() {
  echo "smoke: $*" >&2
  echo "smoke: run tools/smoke-stub.sh --help for usage" >&2
  exit 2
}

[[ -n "$ARTIFACT" ]] || fail_usage "SMOKE_ARTIFACT is required"
[[ -r "$ARTIFACT" ]] || fail_usage "cannot read SMOKE_ARTIFACT: $ARTIFACT"
command -v "$PYTHON" >/dev/null 2>&1 || fail_usage "python3 not found"
[[ -x "$REPO/legacy/lane-b.sh" ]] || fail_usage "missing $REPO/legacy/lane-b.sh"

if [[ -z "${SMOKE_VERSION:-}" ]]; then
  member="$(tar -tzf "$ARTIFACT" | awk '/^([^/]+\/)?build-version$/ {print; exit}')"
  [[ -n "$member" ]] || fail_usage "build-version not found in $ARTIFACT"
  SMOKE_VERSION="$(tar -xzOf "$ARTIFACT" "$member" | awk -F= '$1=="package_version" {print $2}')"
  [[ -n "$SMOKE_VERSION" ]] || fail_usage "package_version not found in $member"
fi

if [[ -z "${SMOKE_SHA256:-}" ]]; then
  SMOKE_SHA256="$(sha256sum "$ARTIFACT" | awk '{print $1}')"
fi
[[ "$SMOKE_SHA256" =~ ^[a-f0-9]{64}$ ]] || fail_usage "SMOKE_SHA256 must be 64 lowercase hex"

TMP="$(mktemp -d "${TMPDIR:-/tmp}/cvtest-smoke.XXXXXX")"
PASSED=0
KEEP="${SMOKE_KEEP:-0}"
cleanup() {
  if [[ "$PASSED" -eq 1 && "$KEEP" != 1 ]]; then
    rm -rf "$TMP"
  else
    echo "smoke: evidence kept at $TMP"
  fi
}
trap cleanup EXIT

echo "smoke: version=$SMOKE_VERSION sha256=${SMOKE_SHA256:0:12} artifact=$ARTIFACT"
echo "smoke: workdir=$TMP"

# Pick five free, distinct ports: master, master+1 (journal), worker, web, web+1.
read -r MASTER WORKER WEB < <("$PYTHON" - <<'PY'
import socket

def free(port):
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        sock.close()

for base in range(20000, 30000, 5):
    master, worker, web = base, base + 2, base + 4
    if all(free(port) for port in (master, master + 1, worker, web, web + 1)):
        print(master, worker, web)
        raise SystemExit(0)
raise SystemExit("no free port block in 20000..30000")
PY
) || fail_usage "cannot allocate ports"
echo "smoke: ports master_rpc=$MASTER worker_rpc=$WORKER web=$WEB"

STATE="$TMP/state"
RUNS="$TMP/runs"
MANIFEST="$TMP/manifest.json"
INVOCATIONS="$TMP/invocations.jsonl"
mkdir -p "$STATE" "$RUNS"

"$PYTHON" - "$MANIFEST" "$STATE" "$ARTIFACT" "$SMOKE_VERSION" "$SMOKE_SHA256" \
  "$MASTER" "$WORKER" "$WEB" <<'PY'
import json
import os
import sys

path, state, artifact, version, sha, master, worker, web = sys.argv[1:]
work = os.path.join(state, "p1-smoke")
manifest = {
    "schema_version": 1,
    "instance": {
        "id": "p1-smoke",
        "work_dir": work,
        "mount_path": os.path.join(work, "mnt"),
        "worker_count": 1,
        "reset_policy": "clean",
    },
    "artifact": {
        "source": "file",
        "version": version,
        "path": artifact,
        "sha256": sha,
        "arch": "x86_64",
    },
    "ports": {
        "master_rpc": int(master),
        "worker_rpc": int(worker),
        "web": int(web),
    },
    "dirs": {
        "meta": os.path.join(work, "meta"),
        "journal": os.path.join(work, "journal"),
        "worker_data": [os.path.join(work, "data")],
        "logs": os.path.join(work, "logs"),
    },
    "fuse": {"enabled": False, "mount_options": []},
    "timeouts": {"startup": 180, "readiness": 120, "teardown": 60},
}
with open(path, "w", encoding="utf-8") as handle:
    json.dump(manifest, handle, indent=2)
    handle.write("\n")
PY

cat >"$TMP/stub-cvtest" <<'PY'
#!/usr/bin/env python3
import json
import os
import sys

args = sys.argv[1:]
if args == ["--version"]:
    print("cvtest smoke-stub")
    sys.exit(0)
if not args or args[0] != "run":
    sys.exit(2)

opts = {}
index = 1
while index < len(args):
    opts[args[index].lstrip("-")] = args[index + 1] if index + 1 < len(args) else ""
    index += 2

suite = opts.get("suite", "")
tool, _, name = suite.partition(":")
with open(os.environ["STUB_INVOCATION_LOG"], "a", encoding="utf-8") as handle:
    handle.write(json.dumps({"argv": args, "cwd": os.getcwd()}) + "\n")

log_path = opts.get("log")
if log_path:
    with open(log_path, "w", encoding="utf-8") as handle:
        handle.write("stub harness ran %s\n" % suite)

json_path = opts.get("json")
if json_path:
    cases = [{"name": "stub-open", "status": "PASSED"},
             {"name": "stub-rename", "status": "PASSED"},
             {"name": "stub-stat", "status": "PASSED"}]
    payload = {
        "tool": tool,
        "suite": name,
        "status": "completed",
        "return_code": 0,
        "log_file": log_path,
        "passed_count": len(cases),
        "failed_count": 0,
        "total_count": len(cases),
        "success_rate": 100.0,
        "test_cases": cases,
    }
    with open(json_path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2)
        handle.write("\n")
sys.exit(0)
PY
chmod +x "$TMP/stub-cvtest"

echo "smoke: running lane-b.sh (deploy -> stub suite -> teardown)"
set +e
MANIFEST="$MANIFEST" \
SUITE=ltp:posix-cv-smoke \
CVTEST_BIN="$TMP/stub-cvtest" \
RUNS_DIR="$RUNS" \
CVDEPLOY_STATE_ROOT="$STATE" \
TOPOLOGY_ROLE=server \
TOPOLOGY_MASTER_HOST=127.0.0.1 \
TOPOLOGY_WORKER_HOST=127.0.0.1 \
TOPOLOGY_CLIENT_HOST=127.0.0.1 \
STUB_INVOCATION_LOG="$INVOCATIONS" \
  "$REPO/legacy/lane-b.sh" 2>&1 | tee "$TMP/lane-b.out"
RC=${PIPESTATUS[0]}
set -e

RUN_JSON="$(find "$RUNS" -mindepth 2 -maxdepth 2 -name run.json | sort | tail -1)"
if [[ -z "$RUN_JSON" ]]; then
  echo "smoke: lane-b.sh exit $RC and no run.json was written" >&2
  exit ${RC:-1}
fi
if [[ "$RC" -ne 0 ]]; then
  echo "smoke: lane-b.sh exited $RC; inspect $RUN_JSON" >&2
  exit "$RC"
fi

"$PYTHON" - "$RUN_JSON" "$INVOCATIONS" <<'PY'
import json
import os
import sys

run_json, invocations = sys.argv[1:]
run_dir = os.path.dirname(run_json)


def die(message):
    print("smoke: FAILED: %s" % message, file=sys.stderr)
    raise SystemExit(1)


with open(run_json, "r", encoding="utf-8") as handle:
    run = json.load(handle)
if run.get("status") != "passed":
    die("run status is %r" % run.get("status"))
if run.get("failure_attribution") is not None:
    die("unexpected attribution %r" % run["failure_attribution"])
cleanup = run.get("cleanup") or {}
if cleanup.get("processes_left") != 0 or cleanup.get("mounts_left") != 0:
    die("cleanup left %r" % cleanup)
for stage in run.get("deploy", []):
    if stage.get("status") != "passed":
        die("deploy stage %s is %s" % (stage.get("name"), stage.get("status")))
suites = run.get("suites") or []
if len(suites) != 1:
    die("expected one suite, found %d" % len(suites))
suite = suites[0]
if suite.get("suite") != "ltp:posix-cv-smoke" or suite.get("status") != "passed":
    die("unexpected suite result %r" % suite)
counts = suite.get("counts") or {}
if counts != {"total": 3, "passed": 3, "failed": 0, "skipped": 0}:
    die("unexpected counts %r" % counts)
if suite.get("success_rate") != 1.0:
    die("unexpected success_rate %r" % suite.get("success_rate"))
for artifact in run.get("artifacts", []):
    if not os.path.exists(os.path.join(run_dir, artifact)):
        die("missing artifact %s" % artifact)
artifacts = run.get("artifacts") or []
if "logs/deploy.log" not in artifacts:
    die("logs/deploy.log is not listed in artifacts")
service_prefix = os.path.join("logs", "services") + os.sep
if not any(path.startswith(service_prefix) for path in artifacts):
    die("no service logs were archived under logs/services")

with open(os.path.join(run_dir, "cluster.json"), "r", encoding="utf-8") as handle:
    cluster = json.load(handle)
if cluster.get("state") != "stopped":
    die("cluster state is %r" % cluster.get("state"))
for proc in cluster.get("processes", []):
    pid = proc["pid"]
    if os.path.exists("/proc/%d" % pid):
        try:
            state = open("/proc/%d/stat" % pid, "r", encoding="utf-8").read().rsplit(")", 1)[1].split()[0]
        except (OSError, IndexError):
            state = ""
        if state and state != "Z":
            die("pid %d (%s) still alive" % (pid, proc.get("name")))

with open(invocations, "r", encoding="utf-8") as handle:
    calls = [json.loads(line) for line in handle if line.strip()]
suite_calls = [call for call in calls if call["argv"][:1] == ["run"]]
if len(suite_calls) != 1:
    die("expected one suite invocation, found %d" % len(suite_calls))
argv = suite_calls[0]["argv"]
if "--suite" not in argv or argv[argv.index("--suite") + 1] != "ltp:posix-cv-smoke":
    die("stub was not invoked with the expected suite: %r" % argv)
if "--mount" in argv:
    die("--mount must be omitted when fuse is disabled")

print("smoke: status=passed")
print("smoke: suite=%s %d/%d, success_rate=%.1f" % (
    suite["suite"], counts["passed"], counts["total"], suite["success_rate"]))
print("smoke: cleanup processes_left=0 mounts_left=0")
print("smoke: cluster transitions=%s" % " -> ".join(
    transition["to"] for transition in cluster.get("transitions", [])))
PY

PASSED=1
echo "smoke: PASS"
