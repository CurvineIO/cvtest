"""Cluster lifecycle: doctor/up/status/down/clean for the staged P1 deploy."""

import hashlib
import json
import os
import shutil
import signal
import socket
import stat
import subprocess
import tarfile
import time

from . import config_patch
from .contract import (
    DEFAULT_STATE_ROOT,
    DENY_MOUNT_PATHS,
    REASONS,
    STATE_TRANSITION_CAP,
    normalize_topology,
    role_ports,
)
from .result import atomic_write_json, now_iso

_CHILDREN = {}


class DeployFailure(Exception):
    def __init__(self, phase, reason, message):
        if reason not in REASONS:
            raise ValueError("unknown failure reason: %s" % reason)
        self.phase = phase
        self.reason = reason
        self.message = message
        super().__init__("%s/%s: %s" % (phase, reason, message))


class _Log:
    def __init__(self, path=None):
        self.path = path

    def __call__(self, message):
        line = "%s %s\n" % (now_iso(), message)
        if self.path:
            directory = os.path.dirname(self.path)
            if directory:
                os.makedirs(directory, exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as handle:
                handle.write(line)


def state_root():
    return os.environ.get("CVDEPLOY_STATE_ROOT", DEFAULT_STATE_ROOT)


def instance_paths(manifest):
    work = manifest["instance"]["work_dir"]
    artifact = manifest.get("artifact") or {}
    if artifact.get("source") == "build_dir" and artifact.get("path"):
        install = artifact["path"]
    else:
        install = os.path.join(work, "install")
    return {
        "work_dir": work,
        "install": install,
        "conf": os.path.join(install, "conf", "curvine-cluster.toml"),
        "logs": manifest["dirs"]["logs"],
        "cluster": os.path.join(work, "cluster.json"),
    }


# ---------------------------------------------------------------------------
# Small OS helpers
# ---------------------------------------------------------------------------


def _unescape(field):
    for escaped, real in (("\\040", " "), ("\\011", "\t"), ("\\012", "\n"), ("\\134", "\\")):
        field = field.replace(escaped, real)
    return field


def mount_entry(path):
    target = os.path.abspath(path)
    try:
        handle = open("/proc/self/mountinfo", "r", encoding="utf-8")
    except OSError:
        return None
    with handle:
        for line in handle:
            parts = line.rstrip("\n").split(" ")
            if len(parts) < 5:
                continue
            if _unescape(parts[4]) != target:
                continue
            rest = line.split(" - ", 1)
            fstype = rest[1].split(" ")[0] if len(rest) == 2 else ""
            return {"mount_point": target, "fstype": fstype, "raw": line.strip()}
    return None


def _proc_state(pid):
    try:
        with open("/proc/%d/stat" % pid, "r", encoding="utf-8") as handle:
            data = handle.read()
        return data.rsplit(")", 1)[1].split()[0]
    except (OSError, IndexError):
        return ""


def _alive(pid):
    state = _proc_state(pid)
    return bool(state) and state != "Z"


def _comm(pid):
    try:
        with open("/proc/%d/comm" % pid, "r", encoding="utf-8") as handle:
            return handle.read().strip()
    except OSError:
        return ""


def _port_free(port, host="127.0.0.1"):
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    # SO_REUSEADDR so leftover TIME_WAIT sockets do not count as a conflict;
    # binding still fails while another socket is listening (no SO_REUSEPORT).
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind((host, port))
        return True
    except OSError:
        return False
    finally:
        sock.close()


def _connect(host, port, timeout=1.0):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _lock(path):
    import fcntl

    os.makedirs(os.path.dirname(path), exist_ok=True)
    handle = open(path, "a")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle


def _unlock(handle):
    if handle is None:
        return
    try:
        import fcntl

        fcntl.flock(handle, fcntl.LOCK_UN)
    finally:
        handle.close()


# ---------------------------------------------------------------------------
# cluster.json handling
# ---------------------------------------------------------------------------


def read_cluster(paths):
    try:
        with open(paths["cluster"], "r", encoding="utf-8") as handle:
            return json.load(handle)
    except FileNotFoundError:
        return None


def _transition(cluster, new_state, reason=None, log=None):
    old = cluster.get("state")
    cluster["state"] = new_state
    cluster["timestamps"]["updated_at"] = now_iso()
    if new_state == "ready":
        cluster["timestamps"]["ready_at"] = now_iso()
    if new_state == "stopped":
        cluster["timestamps"]["stopped_at"] = now_iso()
    entry = {"at": now_iso(), "from": old, "to": new_state}
    if reason:
        entry["reason"] = reason
    transitions = cluster.setdefault("transitions", [])
    transitions.append(entry)
    if len(transitions) > STATE_TRANSITION_CAP:
        del transitions[: len(transitions) - STATE_TRANSITION_CAP]
    if log:
        log("state %s -> %s%s" % (old, new_state, "" if not reason else " (%s)" % reason))


def _write_cluster(paths, cluster, log=None):
    atomic_write_json(paths["cluster"], cluster)
    if log:
        log("wrote %s" % paths["cluster"])


def _fail(paths, cluster, phase, reason, message, log=None):
    if cluster is not None:
        cluster["failure"] = {"phase": phase, "reason": reason, "message": message}
        cluster["phase"] = phase
        _transition(cluster, "failed", reason=reason, log=log)
        _write_cluster(paths, cluster, log=log)
    if log:
        log("FAILED %s/%s: %s" % (phase, reason, message))


def _require_topology(topology):
    if not isinstance(topology, dict):
        raise ValueError(
            "split topology is required: role server or client with "
            "master_host, worker_host and client_host")
    return normalize_topology(
        role=topology.get("role"),
        master_host=topology.get("master_host"),
        worker_host=topology.get("worker_host"),
        client_host=topology.get("client_host"),
    )


def _endpoint_hosts(topology):
    topology = _require_topology(topology)
    return {
        "master": topology["master_host"],
        "worker": topology["worker_host"],
    }


def _ensure_endpoints(cluster, manifest, topology):
    if "endpoints" in cluster:
        return
    ports = manifest["ports"]
    hosts = _endpoint_hosts(topology)
    cluster["endpoints"] = {
        "master_rpc": {"host": hosts["master"], "port": ports["master_rpc"]},
        "worker_rpc": {"host": hosts["worker"], "port": ports["worker_rpc"]},
        "web": {"host": hosts["master"], "port": ports["web"]},
        "mount_path": manifest["instance"]["mount_path"],
    }


def _new_cluster(manifest, paths):
    stamp = now_iso()
    artifact = {"version": manifest["artifact"]["version"], "build_version": ""}
    if "sha256" in manifest["artifact"]:
        artifact["sha256"] = manifest["artifact"]["sha256"]
    if manifest.get("build"):
        artifact["build"] = dict(manifest["build"])
    return {
        "schema_version": 1,
        "instance_id": manifest["instance"]["id"],
        "state": "starting",
        "artifact": artifact,
        "config": {"path": paths["conf"], "patched_keys": []},
        "processes": [],
        "readiness": {
            name: {"ok": False, "last_error": None, "checked_at": stamp}
            for name in ("process", "endpoint", "mount", "data_path")
        },
        "logs": {"out_dir": paths["logs"], "service_log_dir": paths["logs"]},
        "transitions": [{"at": stamp, "from": None, "to": "starting"}],
        "timestamps": {"created_at": stamp, "updated_at": stamp, "ready_at": None, "stopped_at": None},
    }


# ---------------------------------------------------------------------------
# Host checks
# ---------------------------------------------------------------------------


def _os_release():
    data = {}
    try:
        with open("/etc/os-release", "r", encoding="utf-8") as handle:
            for line in handle:
                key, _, value = line.strip().partition("=")
                data[key] = value.strip('"')
    except OSError:
        pass
    return data


def _version_tuple(value):
    parts = []
    for chunk in (value or "").split("."):
        try:
            parts.append(int(chunk))
        except ValueError:
            break
    return tuple(parts)


# Host distribution floor. The real requirement is a modern glibc plus fuse3,
# so the digest-pinned Rocky 9 test image (glibc 2.34) is as valid as Ubuntu.
SUPPORTED_OS = {"ubuntu": (22, 4), "rocky": (9, 0)}


def host_checks(manifest, ports, topology=None):
    """Return (ok, reason, message) for the first blocking problem."""
    topology = _require_topology(topology)
    role = topology["role"]
    needs_fuse = role == "client"
    try:
        machine = os.uname().machine
    except AttributeError:
        machine = "unknown"
    if machine != "x86_64":
        return False, "host_unsupported", "arch is %s, expected x86_64" % machine

    release = _os_release()
    os_id = release.get("ID", "unknown")
    minimum = SUPPORTED_OS.get(os_id)
    if minimum is None:
        return False, "host_unsupported", "os is %s, expected ubuntu>=22.04 or rocky>=9" % os_id
    if _version_tuple(release.get("VERSION_ID")) < minimum:
        return False, "host_unsupported", "%s %s < %d.%d" % (
            os_id,
            release.get("VERSION_ID", "unknown"),
            minimum[0],
            minimum[1],
        )

    try:
        glibc = subprocess.run(
            ["getconf", "GNU_LIBC_VERSION"], capture_output=True, text=True, timeout=10
        ).stdout.split()
        glibc_version = glibc[-1] if glibc else ""
    except (OSError, subprocess.SubprocessError):
        glibc_version = ""
    if _version_tuple(glibc_version) < (2, 34):
        return False, "host_unsupported", "glibc %s < 2.34" % (glibc_version or "unknown")

    if needs_fuse:
        if not (os.path.exists("/dev/fuse") and shutil.which("fusermount3")):
            return False, "fuse_unavailable", "/dev/fuse or fusermount3 missing"
        if hasattr(os, "geteuid") and os.geteuid() != 0:
            return False, "permission_denied", "FUSE mount requires root"

    if role == "client":
        mount_path = os.path.abspath(manifest["instance"]["mount_path"])
        if mount_path in DENY_MOUNT_PATHS:
            return False, "mount_busy", "mount_path %s is a protected path" % mount_path
        if mount_entry(mount_path) is not None:
            return False, "mount_busy", "%s is already mounted" % mount_path

    root = os.path.realpath(state_root())
    work = os.path.realpath(manifest["instance"]["work_dir"])
    if work == root or not work.startswith(root + os.sep):
        return False, "state_conflict", "work_dir %s is not under %s" % (work, root)

    bound_ports = dict(role_ports(ports, role))
    fault = manifest.get("fault_injection") or {}
    if (role == "server" and isinstance(fault, dict)
            and fault.get("enabled") is True and fault.get("control_port")):
        bound_ports["chaos_control"] = fault["control_port"]
    for name, port in bound_ports.items():
        if not _port_free(port, topology["master_host"]):
            return False, "port_conflict", "port %s=%d is in use" % (name, port)
    return True, None, ""


# ---------------------------------------------------------------------------
# Artifact handling
# ---------------------------------------------------------------------------


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _download(url, dest):
    import urllib.request

    os.makedirs(os.path.dirname(dest), exist_ok=True)
    tmp = dest + ".part"
    try:
        with urllib.request.urlopen(url, timeout=120) as response, open(tmp, "wb") as out:
            shutil.copyfileobj(response, out)
        os.replace(tmp, dest)
    except Exception as exc:  # noqa: BLE001 - every network error maps to one reason
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise DeployFailure("artifact", "artifact_download_failed", "%s: %s" % (url, exc))


def _extract(tarball, dest):
    os.makedirs(dest, exist_ok=True)
    root = os.path.realpath(dest)
    try:
        with tarfile.open(tarball, "r:gz") as archive:
            for member in archive.getmembers():
                if member.issym() or member.islnk():
                    raise DeployFailure(
                        "artifact", "artifact_extract_failed", "links are not allowed: %s" % member.name
                    )
                target = os.path.realpath(os.path.join(dest, member.name))
                if os.path.commonpath([root, target]) != root:
                    raise DeployFailure(
                        "artifact", "artifact_extract_failed", "unsafe path: %s" % member.name
                    )
            archive.extractall(dest)
    except DeployFailure:
        raise
    except (tarfile.TarError, OSError) as exc:
        raise DeployFailure("artifact", "artifact_extract_failed", str(exc))


def _build_version(install):
    path = os.path.join(install, "build-version")
    data = {}
    try:
        with open(path, "r", encoding="utf-8") as handle:
            for line in handle:
                key, _, value = line.partition("=")
                data[key.strip()] = value.strip()
    except OSError as exc:
        raise DeployFailure("artifact", "artifact_extract_failed", "build-version missing: %s" % exc)
    return data


def _install_ready(install):
    needed = [
        os.path.join(install, "build-version"),
        os.path.join(install, "lib", "curvine-server"),
        os.path.join(install, "conf", "curvine-cluster.toml"),
    ]
    return all(os.path.exists(path) for path in needed)


ARTIFACT_MARKER = ".artifact.sha256"


def _recorded_artifact(install):
    try:
        with open(os.path.join(install, ARTIFACT_MARKER), "r", encoding="utf-8") as handle:
            return handle.read().strip()
    except OSError:
        return None


def _mark_artifact(install, sha256):
    with open(os.path.join(install, ARTIFACT_MARKER), "w", encoding="utf-8") as handle:
        handle.write(sha256 + "\n")


def _prepare_build_dir(manifest, paths, log):
    artifact = manifest["artifact"]
    dist = artifact["path"]
    if not os.path.isdir(dist):
        raise DeployFailure("build", "build_dir_missing", "build dir not found: %s" % dist)
    try:
        build = _build_version(dist)
    except DeployFailure as exc:
        raise DeployFailure("build", "build_version_unreadable", str(exc))
    package_version = build.get("package_version")
    if package_version != artifact["version"]:
        raise DeployFailure(
            "build",
            "build_version_unreadable",
            "manifest %s != package_version %s" % (artifact["version"], package_version),
        )
    expected = manifest["build"]["commit"]
    recorded = build.get("commit") or ""
    if len(recorded) < 7 or not expected.startswith(recorded):
        raise DeployFailure(
            "build",
            "build_version_unreadable",
            "build-version commit %s does not match build.commit %s" % (recorded or "?", expected),
        )
    if not _install_ready(dist):
        raise DeployFailure("artifact", "artifact_extract_failed", "build dir layout incomplete")
    if manifest["fuse"]["enabled"] and not os.path.exists(
        os.path.join(dist, "lib", "curvine-fuse")
    ):
        raise DeployFailure(
            "artifact", "artifact_extract_failed", "curvine-fuse missing from build dir"
        )
    # build_dir is used in place: nothing is extracted or copied, and teardown
    # must never delete the caller's build output.
    paths["install"] = dist
    paths["conf"] = os.path.join(dist, "conf", "curvine-cluster.toml")
    log("using build dir %s (package %s)" % (dist, package_version))
    result = {"version": artifact["version"], "build_version": build.get("version", "")}
    if manifest.get("build"):
        result["build"] = dict(manifest["build"])
    return result


def prepare_artifact(manifest, paths, log):
    artifact = manifest["artifact"]
    if artifact["source"] == "build_dir":
        return _prepare_build_dir(manifest, paths, log)
    if artifact["source"] == "file":
        tarball = artifact["path"]
    else:
        cache_dir = os.path.join(state_root(), "artifacts", artifact["version"], artifact["sha256"])
        tarball = os.path.join(cache_dir, "curvine.tar.gz")
        if not os.path.exists(tarball):
            log("downloading %s" % artifact["url"])
            _download(artifact["url"], tarball)

    try:
        actual = _sha256(tarball)
    except OSError as exc:
        raise DeployFailure("artifact", "artifact_download_failed", "cannot read %s: %s" % (tarball, exc))
    if actual != artifact["sha256"]:
        raise DeployFailure(
            "artifact",
            "artifact_checksum_mismatch",
            "expected %s, got %s" % (artifact["sha256"], actual),
        )

    recorded = _recorded_artifact(paths["install"])
    if _install_ready(paths["install"]) and recorded == artifact["sha256"]:
        log("install matches artifact %s" % artifact["sha256"][:12])
    else:
        if os.path.isdir(paths["install"]):
            log("replacing install (artifact %s)" % (recorded or "unrecorded"))
        shutil.rmtree(paths["install"], ignore_errors=True)
        log("extracting %s" % tarball)
        _extract(tarball, paths["install"])
        _mark_artifact(paths["install"], artifact["sha256"])

    build = _build_version(paths["install"])
    if build.get("package_version") != artifact["version"]:
        raise DeployFailure(
            "artifact",
            "artifact_version_mismatch",
            "manifest %s != package_version %s"
            % (artifact["version"], build.get("package_version")),
        )
    if not _install_ready(paths["install"]):
        raise DeployFailure("artifact", "artifact_extract_failed", "install layout incomplete")
    if manifest["fuse"]["enabled"] and not os.path.exists(
        os.path.join(paths["install"], "lib", "curvine-fuse")
    ):
        raise DeployFailure(
            "artifact", "artifact_extract_failed", "curvine-fuse missing from artifact"
        )
    return {"version": artifact["version"], "sha256": artifact["sha256"], "build_version": build.get("version", "")}


# ---------------------------------------------------------------------------
# Fault-injection token handling
# ---------------------------------------------------------------------------


def _fault_token(manifest):
    fault = manifest.get("fault_injection") or {}
    if not isinstance(fault, dict) or fault.get("enabled") is not True:
        return None
    path = fault.get("token_file")
    if not isinstance(path, str) or not path.startswith("/runs/"):
        raise ValueError("fault_injection.token_file is missing")
    try:
        info = os.lstat(path)
    except OSError as exc:
        raise ValueError("fault token file is unavailable: %s" % exc.strerror)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise ValueError("fault token file must be a regular file")
    if stat.S_IMODE(info.st_mode) & 0o077:
        raise ValueError("fault token file must not be accessible by group or others")
    try:
        with open(path, "r", encoding="utf-8") as handle:
            token = handle.read(513)
    except OSError as exc:
        raise ValueError("cannot read fault token file: %s" % exc.strerror)
    token = token.strip()
    if not token or len(token) > 512 or any(ch.isspace() for ch in token):
        raise ValueError("fault token is empty or malformed")
    return token


def _apply_fault_env(manifest, env):
    fault = manifest.get("fault_injection") or {}
    if isinstance(fault, dict) and fault.get("enabled") is True:
        env[fault["auth_token_env"]] = _fault_token(manifest)
    return env


# ---------------------------------------------------------------------------
# Process control
# ---------------------------------------------------------------------------


def _start(name, argv, cwd, out_path, env):
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    stream = open(out_path, "ab", buffering=0)
    try:
        popen = subprocess.Popen(
            argv,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=stream,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            env=env,
            close_fds=True,
        )
    finally:
        stream.close()
    _CHILDREN[popen.pid] = popen
    return {"name": name, "pid": popen.pid, "pgid": popen.pid, "started_at": now_iso()}, popen


def _stop_group(pgid, timeout, log, expected_comm=None):
    if not pgid:
        return True
    # cluster.json survives reboots; after a restart the pgid may belong to an
    # unrelated process group. Only signal it when the leader's comm still
    # matches the recorded service, otherwise report incomplete cleanup.
    leader_comm = _comm(pgid)
    if expected_comm and leader_comm and leader_comm != expected_comm:
        log(
            "pgid %s belongs to %s, expected %s; refusing to signal"
            % (pgid, leader_comm, expected_comm)
        )
        return False
    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        _reap(pgid)
        return True
    except PermissionError:
        log("cannot signal pgid %s: permission denied" % pgid)
        return False
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not _group_alive(pgid):
            _reap(pgid)
            return True
        time.sleep(0.3)
    try:
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        _reap(pgid)
        return True
    time.sleep(0.5)
    alive = _group_alive(pgid)
    _reap(pgid)
    return not alive


def _reap(pgid):
    popen = _CHILDREN.pop(pgid, None)
    if popen is None:
        return
    try:
        popen.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


def _group_alive(pgid):
    # A terminated but unreaped leader still answers killpg(0) and would keep
    # teardown "alive" forever, so count only non-zombie members instead.
    try:
        entries = os.listdir("/proc")
    except OSError:
        return False
    for entry in entries:
        if not entry.isdigit():
            continue
        try:
            with open("/proc/%s/stat" % entry, "r", encoding="utf-8") as handle:
                fields = handle.read().rsplit(")", 1)[1].split()
            state, pgrp = fields[0], int(fields[2])
        except (OSError, IndexError, ValueError):
            continue
        if pgrp == pgid and state != "Z":
            return True
    return False


def _umount(path, timeout, log):
    entry = mount_entry(path)
    if entry is None:
        return True
    if entry["fstype"] not in ("fuse", "fuse.curvine", "fuse.curvinefs"):
        log("refusing to umount %s: fstype=%s" % (path, entry["fstype"]))
        return False
    for attempt in range(2):
        try:
            subprocess.run(["umount", path], check=True, capture_output=True, timeout=timeout)
        except (OSError, subprocess.SubprocessError) as exc:
            log("umount attempt %d failed: %s" % (attempt + 1, exc))
            time.sleep(1)
            continue
        if mount_entry(path) is None:
            return True
    try:
        subprocess.run(["umount", "-l", path], check=True, capture_output=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        log("lazy umount failed: %s" % exc)
        return False
    time.sleep(1)
    return mount_entry(path) is None


# ---------------------------------------------------------------------------
# Readiness
# ---------------------------------------------------------------------------


def _wait_endpoint(name, popen, host, port, deadline):
    while time.time() < deadline:
        if popen is not None and popen.poll() is not None:
            raise DeployFailure(
                "deploy",
                "process_start_failed",
                "%s exited with code %s" % (name, popen.returncode),
            )
        if _connect(host, port):
            return True
        time.sleep(0.5)
    return False


def _probe_data_path(path):
    name = os.path.join(path, ".cvdeploy-probe-%d" % os.getpid())
    payload = os.urandom(64 * 1024)
    try:
        with open(name, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        with open(name, "rb") as handle:
            if handle.read() != payload:
                return False, "read-back mismatch"
        os.unlink(name)
        return True, ""
    except OSError as exc:
        try:
            os.unlink(name)
        except OSError:
            pass
        return False, "%s (errno %d)" % (exc.strerror or str(exc), exc.errno or 0)


# ---------------------------------------------------------------------------
# up / down / status / clean
# ---------------------------------------------------------------------------


def _stage(stages, name, status, duration, reason=None):
    stages[name] = {"status": status, "duration_ms": int(duration * 1000), "reason": reason}


def up(manifest, ports, log=None, stages=None, topology=None):
    log = log or _Log()
    stages = stages if stages is not None else {}
    topology = _require_topology(topology)
    role = topology["role"]
    hosts = _endpoint_hosts(topology)
    start_master = role == "server"
    start_worker = role == "server"
    start_fuse = role == "client" and manifest["fuse"]["enabled"]
    paths = instance_paths(manifest)
    try:
        os.makedirs(paths["work_dir"], exist_ok=True)
        os.makedirs(paths["logs"], exist_ok=True)
        lock = _lock(os.path.join(state_root(), "deploy.lock"))
    except OSError as exc:
        raise DeployFailure("preflight", "permission_denied", "cannot prepare state dirs: %s" % exc)
    if lock is None:
        raise DeployFailure("preflight", "state_conflict", "another deploy holds the lock")
    try:
        existing = read_cluster(paths)
        reset = manifest["instance"]["reset_policy"]
        if existing is not None:
            old_artifact = existing.get("artifact", {})
            new_artifact = manifest["artifact"]
            same = old_artifact.get("version") == new_artifact["version"]
            if new_artifact["source"] == "build_dir":
                old_build = old_artifact.get("build", {})
                new_build = manifest.get("build", {})
                same = same and old_build.get("commit") == new_build.get("commit")
                same = same and old_build.get("image") == new_build.get("image")
            else:
                same = same and old_artifact.get("sha256") == new_artifact.get("sha256")
            if reset == "reuse" and existing.get("state") == "ready" and same:
                alive = all(_alive(proc["pid"]) for proc in existing.get("processes", []))
                reachable = (
                    _connect(hosts["master"], ports["master_rpc"])
                    and _connect(hosts["worker"], ports["worker_rpc"])
                )
                if alive and reachable:
                    log("reusing ready cluster")
                    _stage(stages, "preflight", "passed", 0)
                    for name in ("artifact", "deploy", "readiness"):
                        _stage(stages, name, "passed", 0)
                    return existing
            if reset == "reuse" and not same:
                _fail(paths, existing, "preflight", "state_conflict", "manifest changed under reuse", log)
                raise DeployFailure("preflight", "state_conflict", "manifest changed under reuse")
            cleanup = _down_internal(manifest, paths, existing, log, topology)
            if cleanup["processes_left"] or cleanup["mounts_left"]:
                # Redeploying would drop the only pgid records for live processes.
                _stage(stages, "preflight", "failed", 0, "cleanup_incomplete")
                raise DeployFailure(
                    "teardown",
                    "cleanup_incomplete",
                    "previous instance left %d processes, %d mounts"
                    % (cleanup["processes_left"], cleanup["mounts_left"]),
                )

        cluster = _new_cluster(manifest, paths)

        start = time.time()
        ok, reason, message = host_checks(manifest, ports, topology)
        if not ok:
            _stage(stages, "preflight", "failed", time.time() - start, reason)
            _fail(paths, cluster, "preflight", reason, message, log)
            raise DeployFailure("preflight", reason, message)
        _stage(stages, "preflight", "passed", time.time() - start)
        _write_cluster(paths, cluster, log)

        start = time.time()
        try:
            artifact = prepare_artifact(manifest, paths, log)
        except DeployFailure as exc:
            _stage(stages, "artifact", "failed", time.time() - start, exc.reason)
            _fail(paths, cluster, exc.phase, exc.reason, exc.message, log)
            raise
        cluster["artifact"] = artifact
        cluster["config"]["path"] = paths["conf"]
        _stage(stages, "artifact", "passed", time.time() - start)

        start = time.time()
        try:
            if reset == "clean":
                for name in ("meta", "journal", "logs"):
                    shutil.rmtree(manifest["dirs"][name], ignore_errors=True)
                for entry in manifest["dirs"]["worker_data"]:
                    shutil.rmtree(entry, ignore_errors=True)
            for name in ("meta", "journal", "logs"):
                os.makedirs(manifest["dirs"][name], exist_ok=True)
            for entry in manifest["dirs"]["worker_data"]:
                os.makedirs(entry, exist_ok=True)
            patched = config_patch.patch(paths["conf"], manifest, ports, topology)
        except config_patch.PatchError as exc:
            _stage(stages, "deploy", "failed", time.time() - start, "config_patch_failed")
            _fail(paths, cluster, "deploy", "config_patch_failed", str(exc), log)
            raise DeployFailure("deploy", "config_patch_failed", str(exc))
        except OSError as exc:
            _stage(stages, "deploy", "failed", time.time() - start, "permission_denied")
            _fail(paths, cluster, "deploy", "permission_denied", str(exc), log)
            raise DeployFailure("deploy", "permission_denied", str(exc))
        cluster["config"]["patched_keys"] = patched

        env = os.environ.copy()
        for key, value in (manifest.get("env") or {}).items():
            env[key] = value
        env["CURVINE_MASTER_HOSTNAME"] = topology["master_host"]
        env["CURVINE_WORKER_HOSTNAME"] = topology["worker_host"]
        env["CURVINE_CLIENT_HOSTNAME"] = topology["client_host"]
        try:
            _apply_fault_env(manifest, env)
        except ValueError as exc:
            _stage(stages, "deploy", "failed", 0, "config_patch_failed")
            _fail(paths, cluster, "deploy", "config_patch_failed", str(exc), log)
            raise DeployFailure("deploy", "config_patch_failed", str(exc))
        server = os.path.join(paths["install"], "lib", "curvine-server")
        fuse_bin = os.path.join(paths["install"], "lib", "curvine-fuse")
        conf = paths["conf"]

        master_popen = None
        worker_popen = None
        fuse_popen = None
        try:
            if start_master:
                master, master_popen = _start(
                    "master", [server, "--service", "master", "--conf", conf],
                    paths["work_dir"], os.path.join(paths["logs"], "master.out"), env,
                )
                cluster["processes"].append(master)
            if start_worker:
                worker, worker_popen = _start(
                    "worker", [server, "--service", "worker", "--conf", conf],
                    paths["work_dir"], os.path.join(paths["logs"], "worker.out"), env,
                )
                cluster["processes"].append(worker)
            if start_fuse:
                os.makedirs(manifest["instance"]["mount_path"], exist_ok=True)
                fuse_argv = [fuse_bin, "--conf", conf, "--mnt-path", manifest["instance"]["mount_path"]]
                fuse_argv += list(manifest["fuse"].get("mount_options") or [])
                fuse_proc, fuse_popen = _start(
                    "fuse", fuse_argv, paths["work_dir"],
                    os.path.join(paths["logs"], "fuse.out"), env,
                )
                cluster["processes"].append(fuse_proc)
        except OSError as exc:
            _stage(stages, "deploy", "failed", time.time() - start, "process_start_failed")
            _fail(paths, cluster, "deploy", "process_start_failed", str(exc), log)
            _down_internal(manifest, paths, cluster, log, topology)
            raise DeployFailure("deploy", "process_start_failed", str(exc))
        _write_cluster(paths, cluster, log)
        _stage(stages, "deploy", "passed", time.time() - start)

        start = time.time()
        startup_deadline = start + manifest["timeouts"]["startup"]
        try:
            master_ok = _wait_endpoint(
                "master", master_popen, hosts["master"], ports["master_rpc"], startup_deadline
            )
            worker_ok = _wait_endpoint(
                "worker", worker_popen, hosts["worker"], ports["worker_rpc"], startup_deadline
            )
        except DeployFailure as exc:
            _stage(stages, "readiness", "failed", time.time() - start, exc.reason)
            _fail(paths, cluster, exc.phase, exc.reason, exc.message, log)
            _down_internal(manifest, paths, cluster, log, topology)
            raise
        if not master_ok:
            _stage(stages, "readiness", "failed", time.time() - start, "startup_timeout")
            _fail(paths, cluster, "readiness", "startup_timeout", "master endpoint not ready", log)
            _down_internal(manifest, paths, cluster, log, topology)
            raise DeployFailure("readiness", "startup_timeout", "master endpoint not ready")
        if not worker_ok:
            _stage(stages, "readiness", "failed", time.time() - start, "startup_timeout")
            _fail(paths, cluster, "readiness", "startup_timeout", "worker endpoint not ready", log)
            _down_internal(manifest, paths, cluster, log, topology)
            raise DeployFailure("readiness", "startup_timeout", "worker endpoint not ready")

        mount_ok = True
        probe_ok = True
        probe_error = ""
        probe_target = manifest["instance"]["mount_path"]
        if start_fuse:
            readiness_deadline = time.time() + manifest["timeouts"]["readiness"]
            mount_ok = False
            while time.time() < readiness_deadline:
                if fuse_popen is not None and fuse_popen.poll() is not None:
                    break
                if mount_entry(manifest["instance"]["mount_path"]) is not None:
                    mount_ok = True
                    break
                time.sleep(0.5)
        elif role == "server":
            probe_target = manifest["dirs"]["worker_data"][0]
        if mount_ok:
            probe_deadline = time.time() + manifest["timeouts"]["readiness"]
            while True:
                probe_ok, probe_error = _probe_data_path(probe_target)
                if probe_ok or time.time() >= probe_deadline:
                    break
                time.sleep(1)

        cluster["readiness"]["process"] = {
            "ok": all(_alive(proc["pid"]) for proc in cluster["processes"]),
            "last_error": None,
            "checked_at": now_iso(),
        }
        cluster["readiness"]["endpoint"] = {"ok": True, "last_error": None, "checked_at": now_iso()}
        cluster["readiness"]["mount"] = {
            "ok": mount_ok,
            "last_error": None if mount_ok else "mount not ready",
            "checked_at": now_iso(),
        }
        cluster["readiness"]["data_path"] = {
            "ok": probe_ok,
            "last_error": None if probe_ok else (probe_error or "probe failed"),
            "checked_at": now_iso(),
        }
        if not mount_ok:
            _stage(stages, "readiness", "failed", time.time() - start, "mount_not_ready")
            _fail(paths, cluster, "readiness", "mount_not_ready", "mount did not appear", log)
            _down_internal(manifest, paths, cluster, log, topology)
            raise DeployFailure("readiness", "mount_not_ready", "mount did not appear")
        if not probe_ok:
            _stage(stages, "readiness", "failed", time.time() - start, "data_path_unavailable")
            _fail(paths, cluster, "readiness", "data_path_unavailable", probe_error, log)
            _down_internal(manifest, paths, cluster, log, topology)
            raise DeployFailure("readiness", "data_path_unavailable", probe_error)

        cluster["endpoints"] = {
            "master_rpc": {"host": hosts["master"], "port": ports["master_rpc"]},
            "worker_rpc": {"host": hosts["worker"], "port": ports["worker_rpc"]},
            "web": {"host": hosts["master"], "port": ports["master_web"]},
            "mount_path": manifest["instance"]["mount_path"],
        }
        _transition(cluster, "ready", log=log)
        _write_cluster(paths, cluster, log)
        _stage(stages, "readiness", "passed", time.time() - start)
        return cluster
    finally:
        _unlock(lock)


RESTART_ENV_KEYS = (
    "CURVINE_FAULT_CRASH_POINT",
    "CURVINE_FAULT_CRASH_AFTER",
    "CURVINE_FAULT_CRASH_HITS",
)


def restart_service(manifest, ports, service, topology=None, extra_env=None, log=None):
    """Restart one server service in place and wait for its RPC endpoint."""
    log = log or _Log()
    topology = _require_topology(topology)
    if topology["role"] != "server":
        raise DeployFailure("deploy", "config_patch_failed", "restart requires the server role")
    if service not in ("master", "worker"):
        raise DeployFailure("deploy", "config_patch_failed", "unknown service %s" % service)
    extra = dict(extra_env or {})
    unknown = sorted(set(extra) - set(RESTART_ENV_KEYS))
    if unknown:
        raise DeployFailure(
            "deploy", "config_patch_failed", "unsupported restart env keys: %s" % ",".join(unknown)
        )
    paths = instance_paths(manifest)
    lock = _lock(os.path.join(state_root(), "deploy.lock"))
    if lock is None:
        raise DeployFailure("preflight", "state_conflict", "another deploy holds the lock")
    try:
        cluster = read_cluster(paths)
        if cluster is None or cluster.get("state") != "ready":
            raise DeployFailure("preflight", "state_conflict", "cluster is not ready")
        processes = cluster.get("processes", [])
        index = None
        old = None
        for position, proc in enumerate(processes):
            if proc.get("name") == service:
                index = position
                old = proc
                break
        if old is None:
            raise DeployFailure("preflight", "state_conflict", "%s process not recorded" % service)
        if not _stop_group(
            old.get("pgid"), manifest["timeouts"]["teardown"], log, "curvine-server"
        ):
            raise DeployFailure("teardown", "stop_timeout", "%s did not stop" % service)

        env = os.environ.copy()
        for key, value in (manifest.get("env") or {}).items():
            env[key] = value
        env["CURVINE_MASTER_HOSTNAME"] = topology["master_host"]
        env["CURVINE_WORKER_HOSTNAME"] = topology["worker_host"]
        env["CURVINE_CLIENT_HOSTNAME"] = topology["client_host"]
        try:
            _apply_fault_env(manifest, env)
        except ValueError as exc:
            _fail(paths, cluster, "deploy", "config_patch_failed", str(exc), log)
            raise DeployFailure("deploy", "config_patch_failed", str(exc))
        for key, value in extra.items():
            env[key] = str(value)

        server = os.path.join(paths["install"], "lib", "curvine-server")
        conf = paths["conf"]
        try:
            new_proc, popen = _start(
                service,
                [server, "--service", service, "--conf", conf],
                paths["work_dir"],
                os.path.join(paths["logs"], "%s.out" % service),
                env,
            )
        except OSError as exc:
            _fail(paths, cluster, "deploy", "process_start_failed", str(exc), log)
            raise DeployFailure("deploy", "process_start_failed", str(exc))
        processes[index] = new_proc
        cluster.setdefault("restarts", []).append(
            {
                "at": now_iso(),
                "service": service,
                "old_pid": old.get("pid"),
                "new_pid": new_proc["pid"],
                "env_keys": sorted(extra),
            }
        )
        if len(cluster["restarts"]) > 100:
            del cluster["restarts"][:-100]
        _write_cluster(paths, cluster, log)

        host = topology["master_host"] if service == "master" else topology["worker_host"]
        port = ports["master_rpc"] if service == "master" else ports["worker_rpc"]
        deadline = time.time() + manifest["timeouts"]["startup"]
        try:
            ready = _wait_endpoint(service, popen, host, port, deadline)
        except DeployFailure as exc:
            _stop_group(
                new_proc["pgid"], manifest["timeouts"]["teardown"], log, "curvine-server"
            )
            _fail(paths, cluster, exc.phase, exc.reason, exc.message, log)
            raise
        if not ready:
            _stop_group(
                new_proc["pgid"], manifest["timeouts"]["teardown"], log, "curvine-server"
            )
            message = "%s endpoint not ready" % service
            _fail(paths, cluster, "readiness", "startup_timeout", message, log)
            raise DeployFailure("readiness", "startup_timeout", message)
        cluster["readiness"]["process"] = {
            "ok": all(_alive(proc["pid"]) for proc in cluster["processes"]),
            "last_error": None,
            "checked_at": now_iso(),
        }
        _write_cluster(paths, cluster, log)
        return {"service": service, "process": new_proc, "old_pid": old.get("pid")}
    finally:
        _unlock(lock)


def restart_fuse(manifest, ports, topology=None, log=None):
    """Restart the FUSE client process and wait for mount and data-path readiness."""
    log = log or _Log()
    topology = _require_topology(topology)
    if topology["role"] != "client":
        raise DeployFailure("deploy", "config_patch_failed", "restart fuse requires the client role")
    paths = instance_paths(manifest)
    lock = _lock(os.path.join(state_root(), "deploy.lock"))
    if lock is None:
        raise DeployFailure("preflight", "state_conflict", "another deploy holds the lock")
    try:
        cluster = read_cluster(paths)
        if cluster is None or cluster.get("state") != "ready":
            raise DeployFailure("preflight", "state_conflict", "cluster is not ready")
        processes = cluster.get("processes", [])
        index = None
        old = None
        for position, proc in enumerate(processes):
            if proc.get("name") == "fuse":
                index = position
                old = proc
                break
        if old is None:
            raise DeployFailure("preflight", "state_conflict", "fuse process not recorded")
        if not _stop_group(
            old.get("pgid"), manifest["timeouts"]["teardown"], log, "curvine-fuse"
        ):
            raise DeployFailure("teardown", "stop_timeout", "fuse did not stop")
        mount_path = manifest["instance"]["mount_path"]
        if not _umount(mount_path, manifest["timeouts"]["teardown"], log):
            _fail(paths, cluster, "teardown", "umount_failed", "could not unmount fuse", log)
            raise DeployFailure("teardown", "umount_failed", "could not unmount fuse")

        env = os.environ.copy()
        for key, value in (manifest.get("env") or {}).items():
            env[key] = value
        env["CURVINE_MASTER_HOSTNAME"] = topology["master_host"]
        env["CURVINE_WORKER_HOSTNAME"] = topology["worker_host"]
        env["CURVINE_CLIENT_HOSTNAME"] = topology["client_host"]
        try:
            _apply_fault_env(manifest, env)
        except ValueError as exc:
            _fail(paths, cluster, "deploy", "config_patch_failed", str(exc), log)
            raise DeployFailure("deploy", "config_patch_failed", str(exc))
        fuse_bin = os.path.join(paths["install"], "lib", "curvine-fuse")
        fuse_argv = [fuse_bin, "--conf", paths["conf"], "--mnt-path", mount_path]
        fuse_argv += list(manifest["fuse"].get("mount_options") or [])
        try:
            os.makedirs(mount_path, exist_ok=True)
            new_proc, popen = _start(
                "fuse", fuse_argv, paths["work_dir"],
                os.path.join(paths["logs"], "fuse.out"), env,
            )
        except OSError as exc:
            _fail(paths, cluster, "deploy", "process_start_failed", str(exc), log)
            raise DeployFailure("deploy", "process_start_failed", str(exc))
        processes[index] = new_proc
        cluster.setdefault("restarts", []).append(
            {
                "at": now_iso(),
                "service": "fuse",
                "old_pid": old.get("pid"),
                "new_pid": new_proc["pid"],
                "env_keys": [],
            }
        )
        if len(cluster["restarts"]) > 100:
            del cluster["restarts"][:-100]
        _write_cluster(paths, cluster, log)

        deadline = time.time() + manifest["timeouts"]["readiness"]
        mount_ok = False
        while time.time() < deadline:
            if popen.poll() is not None:
                _fail(
                    paths, cluster, "deploy", "process_start_failed",
                    "fuse exited with code %s" % popen.returncode, log,
                )
                raise DeployFailure(
                    "deploy", "process_start_failed",
                    "fuse exited with code %s" % popen.returncode,
                )
            if mount_entry(mount_path) is not None:
                mount_ok = True
                break
            time.sleep(0.5)
        if not mount_ok:
            _stop_group(new_proc["pgid"], manifest["timeouts"]["teardown"], log, "curvine-fuse")
            _fail(paths, cluster, "readiness", "mount_not_ready", "mount did not appear", log)
            raise DeployFailure("readiness", "mount_not_ready", "mount did not appear")
        probe_ok, probe_error = _probe_data_path(mount_path)
        if not probe_ok:
            _stop_group(new_proc["pgid"], manifest["timeouts"]["teardown"], log, "curvine-fuse")
            _fail(paths, cluster, "readiness", "data_path_unavailable", probe_error, log)
            raise DeployFailure("readiness", "data_path_unavailable", probe_error)
        stamp = now_iso()
        cluster["readiness"]["process"] = {
            "ok": all(_alive(proc["pid"]) for proc in cluster["processes"]),
            "last_error": None,
            "checked_at": stamp,
        }
        cluster["readiness"]["mount"] = {"ok": True, "last_error": None, "checked_at": stamp}
        cluster["readiness"]["data_path"] = {"ok": True, "last_error": None, "checked_at": stamp}
        _write_cluster(paths, cluster, log)
        return {"service": "fuse", "process": new_proc, "old_pid": old.get("pid")}
    finally:
        _unlock(lock)


def _down_internal(manifest, paths, cluster, log, topology):
    topology = _require_topology(topology)
    timeout = manifest["timeouts"]["teardown"]
    if cluster is None:
        # Without a state file there is no proof that a mount at this path was
        # created by this instance, so it is never unmounted or counted.
        if mount_entry(manifest["instance"]["mount_path"]) is not None:
            log("mount at %s exists but is not owned by this instance" % manifest["instance"]["mount_path"])
        return {
            "processes_left": 0,
            "mounts_left": 0,
            "state_removed": False,
            "verified_at": now_iso(),
        }
    # A failed deploy is torn down so resources are released, but its original
    # failure attribution must survive: teardown does not overwrite it.
    already_failed = cluster.get("state") == "failed"
    if not already_failed and cluster.get("state") != "stopped":
        _ensure_endpoints(cluster, manifest, topology)
        _transition(cluster, "stopping", log=log)
        _write_cluster(paths, cluster, log)

    processes = {proc["name"]: proc for proc in cluster.get("processes", [])}
    first_reason = None

    fuse_proc = processes.get("fuse")
    owns_mount = fuse_proc is not None
    if fuse_proc and not _stop_group(fuse_proc.get("pgid"), timeout, log, "curvine-fuse"):
        first_reason = first_reason or ("stop_timeout", "fuse did not stop")

    if owns_mount and not _umount(manifest["instance"]["mount_path"], timeout, log):
        first_reason = first_reason or ("umount_failed", "could not unmount")

    for name in ("worker", "master"):
        proc = processes.get(name)
        if proc and not _stop_group(proc.get("pgid"), timeout, log, "curvine-server"):
            first_reason = first_reason or ("stop_timeout", "%s did not stop" % name)

    left = [proc for proc in cluster.get("processes", []) if _alive(proc["pid"])]
    mounts_left = 1 if owns_mount and mount_entry(manifest["instance"]["mount_path"]) is not None else 0
    cleanup = {
        "processes_left": len(left),
        "mounts_left": mounts_left,
        "state_removed": False,
        "verified_at": now_iso(),
    }
    if first_reason is not None or left or mounts_left:
        if already_failed:
            log("teardown incomplete after failure: %d processes, %d mounts left" % (len(left), mounts_left))
        else:
            reason, message = first_reason or (
                "cleanup_incomplete",
                "%d processes, %d mounts left" % (len(left), mounts_left),
            )
            _fail(paths, cluster, "teardown", reason, message, log)
    elif not already_failed:
        cluster.pop("failure", None)
        # down on an already stopped instance is a no-op, not a self-transition.
        if cluster.get("state") != "stopped":
            _transition(cluster, "stopped", log=log)
        _write_cluster(paths, cluster, log)
    else:
        _write_cluster(paths, cluster, log)
    return cleanup


def down(manifest, log=None, topology=None):
    topology = _require_topology(topology)
    log = log or _Log()
    paths = instance_paths(manifest)
    lock = _lock(os.path.join(state_root(), "deploy.lock"))
    if lock is None:
        raise DeployFailure("teardown", "state_conflict", "another deploy holds the lock")
    try:
        cluster = read_cluster(paths)
        return _down_internal(manifest, paths, cluster, log, topology)
    finally:
        _unlock(lock)


def clean(manifest, log=None, topology=None):
    topology = _require_topology(topology)
    log = log or _Log()
    paths = instance_paths(manifest)
    cleanup = down(manifest, log, topology)
    if cleanup["processes_left"] or cleanup["mounts_left"]:
        raise DeployFailure(
            "teardown",
            "cleanup_incomplete",
            "%d processes, %d mounts left" % (cleanup["processes_left"], cleanup["mounts_left"]),
        )
    root = os.path.realpath(state_root())
    work = os.path.realpath(paths["work_dir"])
    if work == root or not work.startswith(root + os.sep):
        raise DeployFailure("teardown", "cleanup_incomplete", "refusing to remove %s" % work)
    shutil.rmtree(work, ignore_errors=True)
    cleanup["state_removed"] = not os.path.exists(work)
    if not cleanup["state_removed"]:
        raise DeployFailure("teardown", "cleanup_incomplete", "work_dir still exists")
    cleanup["verified_at"] = now_iso()
    return cleanup


def status(manifest, ports, topology=None):
    paths = instance_paths(manifest)
    cluster = read_cluster(paths)
    hosts = _endpoint_hosts(topology)
    observed = {
        "checked_at": now_iso(),
        "processes": [],
        "endpoints": {},
        "mount": mount_entry(manifest["instance"]["mount_path"]) is not None,
    }
    if cluster:
        for proc in cluster.get("processes", []):
            observed["processes"].append(
                {"name": proc["name"], "pid": proc["pid"], "alive": _alive(proc["pid"]), "comm": _comm(proc["pid"])}
            )
    endpoint_hosts = {
        "master_rpc": hosts["master"],
        "worker_rpc": hosts["worker"],
        "master_web": hosts["master"],
    }
    for name in ("master_rpc", "worker_rpc", "master_web"):
        observed["endpoints"][name] = _connect(endpoint_hosts[name], ports[name])
    return {"recorded": cluster, "observed": observed}
