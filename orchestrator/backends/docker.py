"""Docker adapter: build the `docker run` argv and stream it.

The argv keeps the flags `container_command` in lanes/main_lane.py proved in
phase 1: the three IPv6 sysctls (the image resolves localhost to ::1 while the
clients probe 127.0.0.1), /dev/fuse only where the spec asks for it, and a
host-side timeout that bounds the container. Tool-specific extras (boot,
cgroup, cargo caches) stay out of the contract.
"""

import subprocess
import sys

from .base import Backend, JobResult

SYSCTLS = (
    "net.ipv6.conf.all.disable_ipv6=1",
    "net.ipv6.conf.default.disable_ipv6=1",
    "net.ipv6.conf.lo.disable_ipv6=1",
)
# FUSE client containers open many short-lived worker connections; the
# default 28k ephemeral ports exhaust under fs-jfs/xfstests churn.
CLIENT_NET_SYSCTLS = (
    "net.ipv4.ip_local_port_range=10000 65535",
    "net.ipv4.tcp_tw_reuse=1",
)
LABEL = "curvine-lane=main"
DEFAULT_NAME = "cvtest-job"


def argv(spec):
    """The docker run argv for one JobSpec, timeout wrapper included."""
    cmd = []
    if spec.timeout:
        cmd += ["timeout", "--signal=TERM", "--kill-after=30s", str(int(spec.timeout))]
    cmd += ["docker", "run", "--name", spec.name or DEFAULT_NAME, "--label", LABEL]
    if spec.privileged:
        cmd.append("--privileged")
    if spec.fuse:
        cmd += ["--device", "/dev/fuse"]
    if spec.memory:
        cmd += ["--memory", spec.memory]
    if spec.cpus:
        cmd += ["--cpus", spec.cpus]
    for sysctl in SYSCTLS:
        cmd += ["--sysctl", sysctl]
    if spec.fuse:
        for sysctl in CLIENT_NET_SYSCTLS:
            cmd += ["--sysctl", sysctl]
    for source, target, readonly in spec.mounts:
        cmd += ["-v", "%s:%s%s" % (source, target, ":ro" if readonly else "")]
    for key in sorted(spec.env):
        cmd += ["-e", "%s=%s" % (key, spec.env[key])]
    cmd += ["-w", spec.workdir, spec.image]
    cmd += list(spec.command)
    return cmd


class DockerBackend(Backend):
    """Run specs with docker; report exit, timeout and OOMKilled."""

    def run(self, spec, log_path=None):
        name = spec.name or DEFAULT_NAME
        code = None
        timed_out = False
        oom = False
        # A cancelled lane leaves its container behind; the deterministic name
        # would otherwise make every rerun fail with "name already in use".
        subprocess.run(
            ["docker", "rm", "-f", name],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        log = open(log_path, "w", encoding="utf-8") if log_path else None
        try:
            proc = subprocess.Popen(
                argv(spec),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )
            try:
                for line in proc.stdout:
                    sys.stdout.write(line)
                    sys.stdout.flush()
                    if log:
                        log.write(line)
                        log.flush()
                code = proc.wait()
            except BaseException:
                proc.kill()
                proc.wait()
                raise
            timed_out = code in (124, 137)
            state = subprocess.run(
                ["docker", "inspect", "--format",
                 "{{.State.OOMKilled}} {{.State.ExitCode}}", name],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
            ).stdout.split()
            if len(state) == 2:
                oom = state[0] == "true"
        finally:
            if log:
                log.close()
            # main_lane.py leaves the container around for inspection and
            # removes it here; a stale name would block the next run.
            subprocess.run(
                ["docker", "rm", "-f", name],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        return JobResult(exit=code, timed_out=timed_out, oom=oom)
