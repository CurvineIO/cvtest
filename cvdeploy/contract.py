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
]

DENY_MOUNT_PATHS = {"/", "/proc", "/sys", "/dev", "/boot", "/etc"}
