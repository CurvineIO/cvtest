"""Split-host orchestration for the baseline topology.

The reference performance setup puts the Curvine server (master and worker on
one host) on the server machine and the FUSE client plus suites on the client
machine.  This module keeps the server role in a host-network container on the
server host and drives it over SSH from the client/control host; the client
role runs as an ordinary privileged container alongside the executor.

Split mode is mandatory for every deploy module: there is no single-container
all-role fallback, so a missing split environment is a configuration error.
"""

import dataclasses
import hashlib
import http.client
import json
import os
import re
import shlex
import socket
import stat
import subprocess
import threading
import time

SAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")

_RESERVED_LOCK = threading.Lock()
_RESERVED_PORTS = set()

_PORT_CHECK = (
    "import socket,sys\n"
    "host = sys.argv[1]\n"
    "for raw in sys.argv[2:]:\n"
    "    sock = socket.socket()\n"
    "    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)\n"
    "    try:\n"
    "        sock.bind((host, int(raw)))\n"
    "    except OSError:\n"
    "        sys.exit(3)\n"
    "    finally:\n"
    "        sock.close()\n"
)


class SplitError(Exception):
    pass


_IMAGE_RECOVERY_SCRIPT = r'''
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time

HEX64 = re.compile(r"^[0-9a-f]{64}$")
SAFE = re.compile(r"^[A-Za-z0-9_-]+$")


def docker(*args):
    proc = subprocess.run(
        ["docker"] + list(args),
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    return proc.returncode, proc.stdout.strip()


def fail(message):
    print(message)
    sys.exit(2)


def chain_ids(diff_ids):
    parent = ""
    out = []
    for raw in diff_ids:
        if not isinstance(raw, str) or not raw.startswith("sha256:"):
            fail("invalid image layer id")
        if not parent:
            cid = raw.split(":", 1)[1]
        else:
            cid = hashlib.sha256(
                ("sha256:" + parent + " " + raw).encode()).hexdigest()
        if not HEX64.match(cid):
            fail("invalid chain id")
        out.append(cid)
        parent = cid
    return out


def docker_root():
    rc, out = docker("info", "--format", "{{.DockerRootDir}}")
    if (rc != 0 or not out.startswith("/")
            or ".." in out.split("/")
            or not re.match(r"^/[A-Za-z0-9._/-]+$", out)):
        fail("cannot determine docker root: %s" % out)
    rc, driver = docker("info", "--format", "{{.Driver}}")
    if rc != 0 or driver != "overlay2":
        fail("unsupported docker storage driver: %s" % driver)
    return out.rstrip("/")


def validate_quarantine(root, path):
    prefix = root + "/cvtest-stale-layers/"
    if not path.startswith(prefix) or ".." in path.split("/"):
        fail("invalid quarantine path")


def referenced_chain_ids():
    rc, out = docker("image", "ls", "-aq", "--no-trunc")
    if rc != 0:
        fail("cannot list server images: %s" % out)
    used = set()
    for image_id in [line.strip() for line in out.splitlines() if line.strip()]:
        rc, layers = docker(
            "image", "inspect", "--format", "{{json .RootFS.Layers}}", image_id)
        if rc != 0:
            fail("cannot inspect server image %s: %s" % (image_id, layers))
        try:
            diff_ids = json.loads(layers)
        except ValueError:
            fail("invalid inspect output for server image %s" % image_id)
        used.update(chain_ids(diff_ids))
    return used


def recover(image, requested):
    if not requested or any(not HEX64.match(cid) for cid in requested):
        fail("invalid recovery layer list")
    rc, _ = docker("image", "inspect", image)
    if rc == 0:
        print("image already present")
        return 0
    rc, out = docker("ps", "-aq", "--no-trunc")
    if rc != 0:
        fail("cannot list server containers: %s" % out)
    if out:
        fail("refusing layer recovery: server host has containers")
    used = referenced_chain_ids()
    conflicts = [cid for cid in requested if cid in used]
    if conflicts:
        fail("refusing layer recovery: layers are referenced by server images: %s"
             % ", ".join(conflicts[:4]))
    root = docker_root()
    layer_root = root + "/image/overlay2/layerdb/sha256"
    cache_root = root + "/overlay2"
    link_root = cache_root + "/l"
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + "-%d" % os.getpid()
    quarantine = root + "/cvtest-stale-layers/" + stamp
    os.makedirs(quarantine, exist_ok=True)
    moves = []
    try:
        for cid in requested:
            layer_dir = os.path.join(layer_root, cid)
            if not os.path.isdir(layer_dir):
                continue
            cache_id = ""
            link_name = ""
            cache_file = os.path.join(layer_dir, "cache-id")
            if os.path.isfile(cache_file):
                cache_id = open(cache_file).read().strip()
            cache_dir = os.path.join(cache_root, cache_id)
            if cache_id and SAFE.match(cache_id) and os.path.isdir(cache_dir):
                link_file = os.path.join(cache_dir, "link")
                if os.path.isfile(link_file):
                    link_name = open(link_file).read().strip()
            target = os.path.join(quarantine, "layerdb", cid)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            os.rename(layer_dir, target)
            moves.append([layer_dir, target])
            if cache_id and SAFE.match(cache_id) and os.path.isdir(cache_dir):
                dst = os.path.join(quarantine, "cache", cache_id)
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                os.rename(cache_dir, dst)
                moves.append([cache_dir, dst])
                if link_name and SAFE.match(link_name):
                    link_path = os.path.join(link_root, link_name)
                    if os.path.islink(link_path):
                        link_dst = os.path.join(quarantine, "links", link_name)
                        os.makedirs(os.path.dirname(link_dst), exist_ok=True)
                        os.rename(link_path, link_dst)
                        moves.append([link_path, link_dst])
        if not moves:
            shutil.rmtree(quarantine, ignore_errors=True)
            fail("no conflicting layerdb entries found")
        with open(os.path.join(quarantine, "manifest.json"), "w") as handle:
            json.dump(moves, handle)
        print("CVTEST_LAYER_QUARANTINE=" + quarantine)
        return 0
    except Exception as exc:
        for src, dst in reversed(moves):
            try:
                os.makedirs(os.path.dirname(src), exist_ok=True)
                if os.path.lexists(dst) and not os.path.lexists(src):
                    os.rename(dst, src)
            except Exception:
                pass
        shutil.rmtree(quarantine, ignore_errors=True)
        fail("layer recovery failed: %s" % exc)


def restore(path):
    root = docker_root()
    validate_quarantine(root, path)
    manifest = os.path.join(path, "manifest.json")
    if not os.path.isfile(manifest):
        fail("quarantine manifest is missing")
    moves = json.load(open(manifest))
    for src, dst in reversed(moves):
        if os.path.lexists(dst) and not os.path.lexists(src):
            os.makedirs(os.path.dirname(src), exist_ok=True)
            os.rename(dst, src)
    shutil.rmtree(path, ignore_errors=True)
    print("restored")
    return 0


def delete(path):
    root = docker_root()
    validate_quarantine(root, path)
    shutil.rmtree(path, ignore_errors=True)
    print("deleted")
    return 0


mode = sys.argv[1] if len(sys.argv) > 1 else ""
if mode == "recover":
    sys.exit(recover(sys.argv[2], sys.argv[3:]))
elif mode == "restore" and len(sys.argv) == 3:
    sys.exit(restore(sys.argv[2]))
elif mode == "delete" and len(sys.argv) == 3:
    sys.exit(delete(sys.argv[2]))
else:
    fail("usage error")
'''


_EVIDENCE_SCRIPT = (
    "import glob, os, shutil, sys\n"
    "job, out = sys.argv[1], sys.argv[2]\n"
    "shutil.rmtree(out, ignore_errors=True)\n"
    "os.makedirs(out)\n"
    "roles = os.path.join(job, 'roles', 'server')\n"
    "for name in ('deploy.log', 'teardown.log', 'chaos-control.log', 'chaos-events.jsonl'):\n"
    "    path = os.path.join(roles, name)\n"
    "    if os.path.isfile(path):\n"
    "        shutil.copy2(path, os.path.join(out, name))\n"
    "for inst_dir in glob.glob(os.path.join(roles, 'state', '*')):\n"
    "    if not os.path.isdir(inst_dir):\n"
    "        continue\n"
    "    inst = os.path.basename(inst_dir)\n"
    "    target = os.path.join(out, 'state', inst)\n"
    "    cluster = os.path.join(inst_dir, 'cluster.json')\n"
    "    if os.path.isfile(cluster):\n"
    "        os.makedirs(target, exist_ok=True)\n"
    "        shutil.copy2(cluster, os.path.join(target, 'cluster.json'))\n"
    "    logs = os.path.join(inst_dir, 'logs')\n"
    "    if os.path.isdir(logs):\n"
    "        os.makedirs(os.path.join(target, 'logs'), exist_ok=True)\n"
    "        for name in os.listdir(logs):\n"
    "            path = os.path.join(logs, name)\n"
    "            if os.path.isfile(path):\n"
    "                shutil.copy2(path, os.path.join(target, 'logs', name))\n"
)


def _tail(text, limit=800):
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[-limit:]


def _safe_name(value):
    return SAFE_RE.sub("-", str(value)).strip("-") or "job"


def _image_chain_ids(diff_ids):
    chain_ids = []
    parent = ""
    for raw in diff_ids:
        if not isinstance(raw, str) or not raw.startswith("sha256:"):
            raise ValueError("invalid image layer id: %r" % (raw,))
        if not parent:
            cid = raw.split(":", 1)[1]
        else:
            cid = hashlib.sha256(
                ("sha256:" + parent + " " + raw).encode()).hexdigest()
        if not HEX64_RE.match(cid):
            raise ValueError("invalid chain id for layer %r" % (raw,))
        chain_ids.append(cid)
        parent = cid
    return chain_ids


def _local_addresses():
    addresses = {"127.0.0.1", "localhost", "::1"}
    try:
        hostname = socket.gethostname()
        addresses.add(hostname)
        for info in socket.getaddrinfo(hostname, None):
            if info[4]:
                addresses.add(str(info[4][0]))
    except OSError:
        pass
    try:
        proc = subprocess.run(
            ["hostname", "-I"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, timeout=5,
        )
        if proc.returncode == 0:
            addresses.update(proc.stdout.split())
    except (OSError, subprocess.SubprocessError):
        pass
    return addresses


@dataclasses.dataclass
class SplitConfig:
    server_host: str
    client_host: str
    ssh_user: str = "root"
    ssh_port: int = 22
    ssh_key: str = ""
    remote_root: str = "/var/lib/cvtest-split"
    local_hosts: tuple = ()
    port_base: int = 21000

    @classmethod
    def from_env(cls, env=None):
        env = os.environ if env is None else env
        server = (env.get("CVTEST_SPLIT_SERVER_HOST") or "").strip()
        client = (env.get("CVTEST_SPLIT_CLIENT_HOST") or "").strip()
        if not server:
            raise ValueError(
                "CVTEST_SPLIT_SERVER_HOST is required for split topology")
        if not client:
            raise ValueError(
                "CVTEST_SPLIT_CLIENT_HOST is required for split topology")
        for label, value in (("server", server), ("client", client)):
            if (value.startswith("-")
                    or not re.match(r"^[A-Za-z0-9._:-]+$", value)):
                raise ValueError(
                    "CVTEST_SPLIT_%s_HOST must be a host name or address"
                    % label.upper())
        port_raw = (env.get("CVTEST_SPLIT_SSH_PORT") or "22").strip()
        try:
            ssh_port = int(port_raw)
        except ValueError:
            raise ValueError("CVTEST_SPLIT_SSH_PORT must be an integer, got %r" % port_raw)
        if not 1 <= ssh_port <= 65535:
            raise ValueError("CVTEST_SPLIT_SSH_PORT must be in 1..65535")
        base_raw = (env.get("CVTEST_SPLIT_PORT_BASE") or "21000").strip()
        try:
            port_base = int(base_raw)
        except ValueError:
            raise ValueError("CVTEST_SPLIT_PORT_BASE must be an integer, got %r" % base_raw)
        if port_base < 1024 or port_base > 60000:
            raise ValueError("CVTEST_SPLIT_PORT_BASE must be in 1024..60000")
        remote_root = (env.get("CVTEST_SPLIT_REMOTE_ROOT") or "/var/lib/cvtest-split").strip()
        remote_root = remote_root.rstrip("/")
        if (not remote_root.startswith("/") or remote_root == ""
                or not re.match(r"^/[A-Za-z0-9._/-]+$", remote_root)
                or ".." in remote_root.split("/")):
            raise ValueError("CVTEST_SPLIT_REMOTE_ROOT must be a safe absolute non-root path")
        ssh_user = (env.get("CVTEST_SPLIT_SSH_USER") or "root").strip() or "root"
        if not re.match(r"^[A-Za-z0-9._-]+$", ssh_user):
            raise ValueError("CVTEST_SPLIT_SSH_USER contains invalid characters")
        local_hosts = tuple(
            item.strip() for item in (env.get("CVTEST_SPLIT_LOCAL_HOSTS") or "").split(",")
            if item.strip()
        )
        return cls(
            server_host=server,
            client_host=client,
            ssh_user=ssh_user,
            ssh_port=ssh_port,
            ssh_key=(env.get("CVTEST_SPLIT_SSH_KEY") or "").strip(),
            remote_root=remote_root,
            local_hosts=local_hosts,
            port_base=port_base,
        )

    def topology(self, role="client"):
        if role not in ("server", "client"):
            raise ValueError("role must be server or client")
        return {
            "role": role,
            "master_host": self.server_host,
            "worker_host": self.server_host,
            "client_host": self.client_host,
        }

    def cli_args(self, role):
        if role not in ("server", "client"):
            raise ValueError("role must be server or client")
        return [
            "--role", role,
            "--master-host", self.server_host,
            "--worker-host", self.server_host,
            "--client-host", self.client_host,
        ]


class Host:
    """Run commands and synchronise files on the control or server host."""

    def __init__(self, name, local, config, log=None):
        self.name = name
        self.local = bool(local)
        self.remote = not self.local
        self.config = config
        self.log = log or (lambda _message: None)

    def ssh_options(self):
        options = ["ssh"]
        if self.config.ssh_port:
            options += ["-p", str(self.config.ssh_port)]
        if self.config.ssh_key:
            options += ["-i", self.config.ssh_key, "-o", "IdentitiesOnly=yes"]
        options += [
            "-o", "BatchMode=yes",
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", "ConnectTimeout=15",
            "-o", "ServerAliveInterval=30",
            "-o", "ServerAliveCountMax=6",
            "-o", "LogLevel=ERROR",
        ]
        return options

    def ssh_argv(self, argv):
        target = "%s@%s" % (self.config.ssh_user, self.name)
        joined = shlex.join([str(arg) for arg in argv])
        return self.ssh_options() + [target, joined]

    def command(self, argv):
        if self.local:
            return [str(arg) for arg in argv]
        return self.ssh_argv(argv)

    def run(self, argv, timeout=None, log_path=None, check=False):
        command = self.command(argv)
        try:
            proc = subprocess.run(
                command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, timeout=timeout,
            )
        except subprocess.TimeoutExpired as exc:
            output = exc.stdout or ""
            self._log(log_path, output)
            raise SplitError(
                "%s command timed out after %ss: %s"
                % (self.name, timeout, " ".join(str(a) for a in argv[:4])))
        except OSError as exc:
            raise SplitError("cannot run command on %s: %s" % (self.name, exc))
        output = proc.stdout or ""
        self._log(log_path, output)
        if check and proc.returncode != 0:
            raise SplitError(
                "%s command failed (%d): %s: %s"
                % (self.name, proc.returncode, " ".join(str(a) for a in argv[:4]),
                   _tail(output)))
        return proc.returncode, output

    @staticmethod
    def _log(log_path, output):
        if not log_path:
            return
        directory = os.path.dirname(log_path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        with open(log_path, "a", encoding="utf-8") as handle:
            handle.write(output)
            if output and not output.endswith("\n"):
                handle.write("\n")


@dataclasses.dataclass
class ServerHandle:
    container: str
    image: str
    job_dir: str
    job_host: str
    host: Host
    remote: bool
    code_host: str
    state_host: str
    dist_host: str
    work_host: str
    manifest: str = "/runs/work/manifest.json"
    stopped: bool = False


class SplitCluster:
    """Server-role container lifecycle on the server host for one cvtest run."""

    def __init__(self, config, cvtest, log=None):
        self.config = config
        self.cvtest = os.path.abspath(str(cvtest))
        self.log = log or (lambda _message: None)
        self._local_addrs = _local_addresses()
        self._local_hosts = set(config.local_hosts)
        if not self.is_local(config.client_host):
            raise SplitError(
                "client host %s is not this control host; split runs must be "
                "orchestrated from the client host" % config.client_host)
        self.client_local = True
        self.server_local = self.is_local(config.server_host)
        self.server = Host(config.server_host, self.server_local, config, self.log)
        self._ready_lock = threading.Lock()
        self._code_synced = False
        self._code_host = self.cvtest if self.server_local else ""
        self._images = set()

    def is_local(self, host):
        if host in self._local_hosts or host in self._local_addrs:
            return True
        try:
            for info in socket.getaddrinfo(host, None):
                if info[4] and str(info[4][0]) in self._local_addrs:
                    return True
        except OSError:
            pass
        return False

    # -- remote files ---------------------------------------------------

    def _rsync_to(self, source, dest, delete=False, timeout=900):
        ssh_command = shlex.join(self.server.ssh_options())
        argv = ["rsync", "-rlpt", "--no-owner", "--no-group"]
        if delete:
            argv.append("--delete")
            for pattern in (".git", "__pycache__", ".pytest_cache", "runs"):
                argv.append("--exclude=%s" % pattern)
        argv += [
            "-e", ssh_command,
            str(source).rstrip("/") + "/",
            "%s@%s:%s/" % (self.config.ssh_user, self.server.name, str(dest).rstrip("/")),
        ]
        try:
            proc = subprocess.run(
                argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            raise SplitError("rsync to %s timed out" % self.server.name)
        except OSError as exc:
            raise SplitError("cannot run rsync: %s" % exc)
        if proc.returncode != 0:
            raise SplitError(
                "rsync to %s failed (%d): %s"
                % (self.server.name, proc.returncode, _tail(proc.stdout)))

    def _rsync_from(self, source, dest, timeout=600):
        os.makedirs(dest, exist_ok=True)
        ssh_command = shlex.join(self.server.ssh_options())
        argv = [
            "rsync", "-rlpt", "--no-owner", "--no-group",
            "-e", ssh_command,
            "%s@%s:%s/" % (self.config.ssh_user, self.server.name, str(source).rstrip("/")),
            str(dest).rstrip("/") + "/",
        ]
        try:
            proc = subprocess.run(
                argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            raise SplitError("rsync from %s timed out" % self.server.name)
        except OSError as exc:
            raise SplitError("cannot run rsync: %s" % exc)
        if proc.returncode != 0:
            raise SplitError(
                "rsync from %s failed (%d): %s"
                % (self.server.name, proc.returncode, _tail(proc.stdout)))

    def _collect_remote_evidence(self, handle):
        staging = handle.job_host + ".evidence"
        rc, output = self.server.run(
            ["python3", "-c", _EVIDENCE_SCRIPT, handle.job_host, staging],
            timeout=180,
        )
        if rc != 0:
            raise SplitError(
                "cannot stage server evidence on %s: %s"
                % (self.server.name, _tail(output)))
        local_roles = os.path.join(handle.job_dir, "roles", "server")
        try:
            self._rsync_from(staging, local_roles)
        finally:
            self.server.run(["rm", "-rf", staging], timeout=60)

    def _remote_job_path(self, name):
        relative = "jobs/%s" % _safe_name(name)
        root = self.config.remote_root.rstrip("/")
        return "%s/%s" % (root, relative)

    # -- image/code transfer and ports ----------------------------------

    def ensure_ready(self, image):
        with self._ready_lock:
            if not self._code_synced:
                if self.server.remote:
                    self.server.run(
                        ["mkdir", "-p", self.config.remote_root + "/jobs"],
                        timeout=60, check=True,
                    )
                    remote_code = self.config.remote_root + "/code"
                    self.server.run(["mkdir", "-p", remote_code], timeout=60, check=True)
                    self.log("[cvtest] split: syncing cvtest code to %s" % self.server.name)
                    self._rsync_to(self.cvtest, remote_code, delete=True)
                    self._code_host = remote_code
                self._code_synced = True
            if image not in self._images:
                self._ensure_image(image)
                self._images.add(image)

    def _ensure_image(self, image):
        rc, _ = self.server.run(["docker", "image", "inspect", image], timeout=30)
        if rc == 0:
            return
        if self.server.local:
            raise SplitError(
                "image %s is not present on server host %s"
                % (image, self.server.name))
        local = subprocess.run(
            ["docker", "image", "inspect", image],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        if local.returncode != 0:
            raise SplitError(
                "image %s is missing on control host and server host %s"
                % (image, self.server.name))
        self.log("[cvtest] split: transferring %s to %s" % (image, self.server.name))
        save_rc, load_rc, output = self._transfer_image(image)
        if load_rc == 0 and save_rc == 0:
            return
        detail = (
            "image transfer to %s failed (save=%s load=%s): %s"
            % (self.server.name, save_rc, load_rc, _tail(output)))
        if not self._is_layer_conflict(load_rc, output):
            raise SplitError(detail)
        self.log(
            "[cvtest] split: recovering stale layer metadata on %s"
            % self.server.name)
        quarantine = self._recover_image_conflict(image)
        if quarantine == "":
            return
        self.log(
            "[cvtest] split: retrying image transfer to %s"
            % self.server.name)
        save_rc, load_rc, output = self._transfer_image(image)
        if load_rc == 0 and save_rc == 0:
            self._delete_quarantine(quarantine)
            return
        restore_note = self._restore_quarantine(quarantine)
        raise SplitError(
            "%s; retry after layer recovery failed (save=%s load=%s): %s%s"
            % (detail, save_rc, load_rc, _tail(output), restore_note))

    def _transfer_image(self, image):
        save = subprocess.Popen(
            ["docker", "save", image],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
        load = subprocess.Popen(
            self.server.ssh_argv(["docker", "load"]),
            stdin=save.stdout, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True,
        )
        if save.stdout is not None:
            save.stdout.close()
        try:
            output, _ = load.communicate(timeout=1800)
        except subprocess.TimeoutExpired:
            load.kill()
            save.kill()
            load.wait()
            save.wait()
            raise SplitError("image transfer to %s timed out" % self.server.name)
        finally:
            if save.poll() is None:
                try:
                    save.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    save.kill()
                    save.wait()
        return save.returncode, load.returncode, output or ""

    @staticmethod
    def _is_layer_conflict(load_rc, output):
        if load_rc == 0:
            return False
        text = output or ""
        return ("layerdb/tmp/" in text
                and "layerdb/sha256/" in text
                and "file exists" in text)

    def _local_image_chain_ids(self, image):
        proc = subprocess.run(
            ["docker", "image", "inspect",
             "--format", "{{json .RootFS.Layers}}", image],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        if proc.returncode != 0:
            raise SplitError(
                "cannot inspect local image %s: %s"
                % (image, _tail(proc.stderr)))
        try:
            diff_ids = json.loads(proc.stdout.strip() or "[]")
        except ValueError as exc:
            raise SplitError(
                "invalid local image inspect output for %s: %s"
                % (image, exc))
        if not isinstance(diff_ids, list) or not diff_ids:
            raise SplitError("local image %s has no layers" % image)
        try:
            return _image_chain_ids(diff_ids)
        except ValueError as exc:
            raise SplitError(
                "invalid layer metadata for local image %s: %s"
                % (image, exc))

    def _recover_image_conflict(self, image):
        chain_ids = self._local_image_chain_ids(image)
        argv = [
            "python3", "-c", _IMAGE_RECOVERY_SCRIPT, "recover", image,
        ] + chain_ids
        rc, output = self.server.run(argv, timeout=300)
        if rc != 0:
            raise SplitError(
                "cannot recover stale image layers on %s: %s"
                % (self.server.name, _tail(output)))
        for line in output.splitlines():
            if line.startswith("CVTEST_LAYER_QUARANTINE="):
                return line.split("=", 1)[1].strip()
        if "image already present" in output:
            return ""
        raise SplitError(
            "layer recovery on %s returned no quarantine path: %s"
            % (self.server.name, _tail(output)))

    def _delete_quarantine(self, path):
        rc, output = self.server.run(
            ["python3", "-c", _IMAGE_RECOVERY_SCRIPT, "delete", path],
            timeout=300)
        if rc != 0:
            self.log(
                "[cvtest] split: could not remove stale layer quarantine %s: %s"
                % (path, _tail(output)))

    def _restore_quarantine(self, path):
        rc, output = self.server.run(
            ["python3", "-c", _IMAGE_RECOVERY_SCRIPT, "restore", path],
            timeout=300)
        if rc == 0:
            return ""
        return ("; restore of %s failed: %s" % (path, _tail(output)))

    def _local_ports_free(self, ports):
        host = self.config.server_host
        for port in ports:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind((host, port))
            except OSError:
                return False
            finally:
                sock.close()
        return True

    def _ports_free(self, ports):
        if self.server.local:
            return self._local_ports_free(ports)
        argv = [
            "python3", "-c", _PORT_CHECK, self.config.server_host,
        ] + [str(port) for port in ports]
        rc, output = self.server.run(argv, timeout=30)
        if rc == 0:
            return True
        if rc == 3:
            return False
        raise SplitError(
            "cannot check ports on %s (rc %s): %s"
            % (self.server.name, rc, _tail(output)))

    def allocate_ports(self):
        """Reserve a 6-port block on the server host for one job.

        Layout matches the lifecycle contract: master_rpc=base, journal_rpc=
        base+1, master_web=base+2, worker_web=base+3, worker_rpc=base+4,
        chaos control=base+5.
        """
        start = self.config.port_base
        with _RESERVED_LOCK:
            for step in range(200):
                base = start + step * 10
                if base + 5 > 65535:
                    break
                key = (self.config.server_host, base)
                if key in _RESERVED_PORTS:
                    continue
                ports = {
                    "master_rpc": base,
                    "worker_rpc": base + 4,
                    "web": base + 2,
                }
                candidate = [base, base + 1, base + 2, base + 3, base + 4, base + 5]
                if self._ports_free(candidate):
                    _RESERVED_PORTS.add(key)
                    return ports, base
        raise SplitError(
            "no free port block on %s starting at %s"
            % (self.config.server_host, start))

    def release_ports(self, base):
        with _RESERVED_LOCK:
            _RESERVED_PORTS.discard((self.config.server_host, base))

    # -- server container lifecycle -------------------------------------

    def _server_paths(self, job_dir, name):
        job_dir = os.path.abspath(job_dir)
        local = {
            "job": job_dir,
            "work": os.path.join(job_dir, "work"),
            "state": os.path.join(job_dir, "roles", "server", "state"),
            "dist": os.path.join(job_dir, "roles", "server", "dist"),
        }
        if self.server.local:
            local.update({
                "job_host": job_dir,
                "work_host": local["work"],
                "state_host": local["state"],
                "dist_host": local["dist"],
                "code_host": self._code_host or self.cvtest,
                "remote": False,
            })
            return local
        job_host = self._remote_job_path(name)
        local.update({
            "job_host": job_host,
            "work_host": job_host + "/work",
            "state_host": job_host + "/roles/server/state",
            "dist_host": job_host + "/roles/server/dist",
            "code_host": self._code_host or (self.config.remote_root + "/code"),
            "remote": True,
        })
        return local

    def _prepare_server_dirs(self, handle):
        paths = handle.work_host
        if handle.remote:
            self.server.run(
                ["mkdir", "-p", os.path.dirname(handle.job_host)],
                timeout=60, check=True,
            )
            self.server.run(["rm", "-rf", handle.job_host], timeout=120, check=True)
            for path in (paths, handle.dist_host, handle.state_host,
                         os.path.dirname(handle.state_host)):
                self.server.run(["mkdir", "-p", path], timeout=60, check=True)
            self._rsync_to(os.path.join(handle.job_dir, "work"), handle.work_host)
            self._rsync_to(
                os.path.join(handle.job_dir, "roles", "server", "dist"),
                handle.dist_host,
            )
        else:
            os.makedirs(handle.state_host, exist_ok=True)
            os.makedirs(handle.work_host, exist_ok=True)

    def _container_name(self, name):
        return "%s-server" % _safe_name(name)

    def _docker_run(self, handle, limits):
        argv = [
            "docker", "run", "-d",
            "--name", handle.container,
            "--label", "curvine-lane=split-server",
            "--label", "cvtest-split-job=%s" % handle.container,
            "--network", "host",
        ]
        if limits.get("memory"):
            argv += ["--memory", str(limits["memory"])]
        if limits.get("cpus"):
            argv += ["--cpus", str(limits["cpus"])]
        mounts = [
            (handle.job_host, "/runs", False),
            (handle.state_host, "/var/lib/curvine-cvtest", False),
            (handle.dist_host, "/workspace/build/dist", False),
            (handle.code_host, "/cvtest", True),
        ]
        for source, target, readonly in mounts:
            argv += ["-v", "%s:%s%s" % (source, target, ":ro" if readonly else "")]
        argv += [
            "--entrypoint", "/bin/sh",
            handle.image,
            "-c", "exec sleep 2147483647",
        ]
        log_path = os.path.join(handle.job_dir, "work", "server-run.log")
        rc, output = self.server.run(argv, timeout=120, log_path=log_path)
        if rc != 0:
            raise SplitError(
                "could not start server container on %s: %s"
                % (self.server.name, _tail(output)))

    def _exec_cvdeploy(self, handle, action, manifest, topology, log_container,
                        timeout, log_name):
        argv = [
            "docker", "exec", handle.container,
            "env", "PYTHONPATH=/cvtest", "PYTHONDONTWRITEBYTECODE=1",
            "python3", "-m", "cvdeploy", action,
            "--manifest", manifest,
        ]
        argv += self.config.cli_args("server")
        argv += ["--log", log_container]
        log_path = os.path.join(handle.job_dir, "work", log_name)
        return self.server.run(argv, timeout=timeout, log_path=log_path)

    def server_up(self, name, job_dir, image, limits, manifest, topology, timeout=600):
        self.ensure_ready(image)
        paths = self._server_paths(job_dir, name)
        handle = ServerHandle(
            container=self._container_name(name),
            image=image,
            job_dir=os.path.abspath(job_dir),
            job_host=paths["job_host"],
            host=self.server,
            remote=paths["remote"],
            code_host=paths["code_host"],
            state_host=paths["state_host"],
            dist_host=paths["dist_host"],
            work_host=paths["work_host"],
            manifest=manifest,
        )
        try:
            self._prepare_server_dirs(handle)
            self._docker_run(handle, limits)
            rc, output = self._exec_cvdeploy(
                handle, "up", manifest, topology,
                "/runs/roles/server/deploy.log", timeout, "server-up.log",
            )
            if rc != 0:
                raise SplitError(
                    "cvdeploy up (server) failed (%d): %s"
                    % (rc, _tail(output)))
        except BaseException:
            try:
                self.server_down(handle, topology)
            except Exception as exc:  # keep the original failure visible
                self.log("[cvtest] split: server cleanup failed: %s" % exc)
            raise
        return handle

    def _container_running(self, handle):
        rc, output = self.server.run(
            ["docker", "inspect", "--format", "{{.State.Running}}", handle.container],
            timeout=30,
        )
        return rc == 0 and output.strip() == "true"

    def start_control(self, handle, port, token_path, timeout=120):
        """Start the authenticated chaos control helper inside the server container."""
        if not isinstance(port, int) or not 1024 <= port <= 65535:
            raise SplitError("invalid chaos control port: %r" % (port,))
        try:
            info = os.lstat(token_path)
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
                raise SplitError("chaos token path is not a regular file")
            if stat.S_IMODE(info.st_mode) & 0o077:
                raise SplitError("chaos token file permissions are too broad")
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(token_path, flags)
            try:
                opened = os.fstat(fd)
                if not stat.S_ISREG(opened.st_mode):
                    raise SplitError("chaos token path is not a regular file")
                if stat.S_IMODE(opened.st_mode) & 0o077:
                    raise SplitError("chaos token file permissions are too broad")
                raw = os.read(fd, 513)
            finally:
                os.close(fd)
            token = raw.decode("utf-8").strip()
        except SplitError:
            raise
        except (OSError, ValueError) as exc:
            raise SplitError("cannot read chaos token file: %s" % exc)
        if not token or len(token) > 512 or any(ch.isspace() for ch in token):
            raise SplitError("chaos token file is empty or malformed")
        argv = [
            "docker", "exec", "-d", handle.container,
            "env", "PYTHONPATH=/cvtest", "PYTHONDONTWRITEBYTECODE=1", "PYTHONUNBUFFERED=1",
            "python3", "-m", "tools.chaos.control",
            "--manifest", handle.manifest,
            "--port", str(port),
            "--log", "/runs/roles/server/chaos-control.log",
        ] + self.config.cli_args("server")
        log_path = os.path.join(handle.job_dir, "work", "chaos-control-start.log")
        rc, output = self.server.run(argv, timeout=60, log_path=log_path)
        if rc != 0:
            raise SplitError(
                "could not start chaos control helper on %s: %s"
                % (self.server.name, _tail(output)))
        host = "127.0.0.1" if self.server.local else self.config.server_host
        deadline = time.time() + timeout
        last_error = "not probed"
        while time.time() < deadline:
            conn = None
            try:
                conn = http.client.HTTPConnection(host, port, timeout=2)
                conn.request("GET", "/health", headers={"Authorization": "Bearer " + token})
                response = conn.getresponse()
                body = response.read(4096)
                if response.status == 200:
                    data = json.loads(body.decode("utf-8"))
                    if isinstance(data, dict) and data.get("ok") is True:
                        return
                last_error = "HTTP %s" % response.status
            except Exception as exc:  # noqa: BLE001 - retries until helper is ready
                last_error = str(exc)
            finally:
                if conn is not None:
                    conn.close()
            time.sleep(0.5)
        detail = ""
        try:
            rc, output = self.server.run(
                ["docker", "exec", handle.container, "tail", "-n", "80",
                 "/runs/roles/server/chaos-control.log"],
                timeout=30,
            )
            if rc == 0 and output.strip():
                detail = ": " + _tail(output)
        except Exception:
            pass
        raise SplitError(
            "chaos control helper was not ready on %s:%d within %ss (%s)%s"
            % (host, port, timeout, last_error, detail))

    def server_down(self, handle, topology):
        if handle.stopped:
            return
        handle.stopped = True
        try:
            if self._container_running(handle):
                rc, output = self._exec_cvdeploy(
                    handle, "down", handle.manifest, topology,
                    "/runs/roles/server/teardown.log", 180, "server-down.log",
                )
                if rc != 0:
                    self.log("[cvtest] split: cvdeploy down (server) exited %s: %s"
                             % (rc, _tail(output)))
        except Exception as exc:
            self.log("[cvtest] split: server down failed: %s" % exc)
        try:
            self.server.run(["docker", "rm", "-f", handle.container], timeout=60)
        except Exception as exc:
            self.log("[cvtest] split: server container removal failed: %s" % exc)
        if handle.remote:
            try:
                self._collect_remote_evidence(handle)
            except Exception as exc:
                self.log("[cvtest] split: could not collect server evidence: %s" % exc)
            try:
                self.server.run(["rm", "-rf", handle.job_host], timeout=120)
            except Exception as exc:
                self.log("[cvtest] split: could not remove remote job dir: %s" % exc)
