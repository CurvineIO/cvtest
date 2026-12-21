"""Shared contract constants for the staged deploy implementation (schema v1)."""

DEFAULT_STATE_ROOT = "/var/lib/curvine-cvtest"
STATE_TRANSITION_CAP = 200

PHASES = ["preflight", "build", "artifact", "deploy", "readiness", "suite", "teardown"]
DEPLOY_PHASES = ["preflight", "artifact", "deploy", "readiness", "teardown"]

REASONS = [
    "host_unsupported",
    "fuse_unavailable",
    "permission_denied",
    "port_conflict",
    "mount_busy",
    "state_conflict",
    "build_failed",
    "build_dir_missing",
    "build_version_unreadable",
    "artifact_download_failed",
    "artifact_checksum_mismatch",
    "artifact_arch_mismatch",
    "artifact_extract_failed",
    "artifact_version_mismatch",
    "config_patch_failed",
    "process_start_failed",
    "startup_timeout",
    "readiness_timeout",
    "mount_not_ready",
    "data_path_unavailable",
    "suite_failed",
    "suite_aborted",
    "stop_timeout",
    "umount_failed",
    "cleanup_incomplete",
    "fault_not_reached",
    "oracle_safety_violation",
    "oracle_liveness_timeout",
    "recovery_failed",
    "environment_unsupported",
    "external_interference",
    "harness_error",
    "cleanup_failed",
    "scenario_aborted",
]

PATCH_KEYS = [
    "master.meta_dir",
    "master.rpc_port",
    "master.web_port",
    "master.log.log_dir",
    "journal.journal_dir",
    "journal.rpc_port",
    "journal.journal_addrs",
    "worker.rpc_port",
    "worker.web_port",
    "worker.data_dir",
    "worker.log.log_dir",
    "fuse.log.log_dir",
    "log.log_dir",
    "client.master_addrs",
    "client.short_circuit",
]

FAULT_PATCH_KEYS = [
    "fault_injection.enabled",
    "fault_injection.auth_token_env",
]

DENY_MOUNT_PATHS = {"/", "/proc", "/sys", "/dev", "/boot", "/etc"}

# Baseline role split: master and worker share the server host; FUSE and the
# test workload run on the client host. There is no single-host all-role mode.
ROLES = ("server", "client")


def normalize_topology(role=None, master_host=None, worker_host=None,
                       client_host=None, server_host=None):
    """Validate the mandatory split-host topology passed to the CLI."""
    if not role:
        raise ValueError("role is required and must be one of %s" % ", ".join(ROLES))
    if role not in ROLES:
        raise ValueError("role must be one of %s" % ", ".join(ROLES))
    if server_host:
        if master_host and master_host != server_host:
            raise ValueError("master_host conflicts with server_host")
        if worker_host and worker_host != server_host:
            raise ValueError("worker_host conflicts with server_host")
        master_host = master_host or server_host
        worker_host = worker_host or server_host
    topology = {
        "role": role,
        "master_host": master_host,
        "worker_host": worker_host,
        "client_host": client_host,
    }
    missing = [key for key in ("master_host", "worker_host", "client_host") if not topology[key]]
    if missing:
        raise ValueError("%s required for split topology" % ", ".join(missing))
    for key in ("master_host", "worker_host", "client_host"):
        value = topology[key]
        if not isinstance(value, str) or not value or any(ch.isspace() for ch in value):
            raise ValueError("%s must be a non-empty host name or address" % key)
    if role == "server" and topology["master_host"] != topology["worker_host"]:
        raise ValueError(
            "role server runs master and worker on one host; "
            "master_host and worker_host must match")
    return topology


def role_ports(ports, role):
    """Ports a role binds on its own host.

    The server role (master and worker) binds all five ports on the server
    host; the client role consumes the remote endpoints and binds none.
    """
    if role == "server":
        return {
            name: ports[name]
            for name in ("master_rpc", "journal_rpc", "master_web",
                         "worker_rpc", "worker_web")
        }
    if role == "client":
        return {}
    raise ValueError("role must be one of %s" % ", ".join(ROLES))
