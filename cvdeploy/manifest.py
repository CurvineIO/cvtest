"""Loader, validator and derivations for the deploy manifest (schema_version 1)."""

import json
import re

SCHEMA_VERSION = 1

_VERSION_RE = re.compile(
    r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    r"(-[0-9A-Za-z.-]+)?(\+[0-9A-Za-z.-]+)?$"
)
# Branch builds identify themselves as <branch>-<short commit>; only build_dir
# may use that form, and the commit suffix must match manifest.build.commit.
_BUILD_DIR_VERSION_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*-([0-9a-f]{7,40})$")
_COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
_IMAGE_RE = re.compile(r"^(?:[^@\s]+@sha256:[0-9a-f]{64}|sha256:[0-9a-f]{64})$")
_FORBIDDEN_VERSIONS = {"latest", "main", "master", "head"}
_FORBIDDEN_MOUNT_PREFIXES = ("--mnt-path", "--conf")


class ManifestError(Exception):
    def __init__(self, errors):
        self.errors = list(errors)
        super().__init__("; ".join(self.errors))


def _is_abs_path(value):
    return (
        isinstance(value, str)
        and value.startswith("/")
        and len(value) >= 2
        and not re.search(r"(^|/)\.\.(/|$)", value)
    )


def _check_keys(obj, where, required, optional=()):
    errors = []
    if not isinstance(obj, dict):
        return ["%s must be an object" % where]
    allowed = set(required) | set(optional)
    for key in required:
        if key not in obj:
            errors.append("%s.%s is required" % (where, key))
    for key in obj:
        if key not in allowed:
            errors.append("%s.%s is not allowed" % (where, key))
    return errors


def _check_abs(obj, where, key, errors):
    if key not in obj:
        return
    if not _is_abs_path(obj[key]):
        errors.append("%s.%s must be an absolute path without '..'" % (where, key))


def _check_port(obj, where, key, errors):
    if key not in obj:
        return
    value = obj[key]
    if not isinstance(value, int) or isinstance(value, bool) or not 1024 <= value <= 65535:
        errors.append("%s.%s must be an integer in 1024..65535" % (where, key))


def validate(data):
    """Return a list of human-readable errors; empty means valid."""
    errors = _check_keys(
        data,
        "manifest",
        ["schema_version", "instance", "artifact", "ports", "dirs", "fuse", "timeouts"],
        ["env", "build", "fault_injection"],
    )
    if errors:
        return errors

    if data.get("schema_version") != SCHEMA_VERSION:
        errors.append("schema_version must be %d" % SCHEMA_VERSION)

    inst = data.get("instance")
    errors += _check_keys(
        inst, "instance", ["id", "work_dir", "mount_path", "worker_count", "reset_policy"]
    )
    if isinstance(inst, dict):
        inst_id = inst.get("id")
        if not isinstance(inst_id, str) or not re.match(r"^[a-z0-9-]{1,32}$", inst_id or ""):
            errors.append("instance.id must match [a-z0-9-]{1,32}")
        _check_abs(inst, "instance", "work_dir", errors)
        _check_abs(inst, "instance", "mount_path", errors)
        if inst.get("worker_count") != 1:
            errors.append("instance.worker_count must be 1 in P1")
        if inst.get("reset_policy") not in ("reuse", "restart", "clean"):
            errors.append("instance.reset_policy must be reuse|restart|clean")

    art = data.get("artifact")
    errors += _check_keys(
        art, "artifact", ["source", "version", "arch"], ["url", "path", "sha256"]
    )
    if isinstance(art, dict):
        source = art.get("source")
        version = art.get("version")
        if source not in ("release_url", "file", "build_dir"):
            errors.append("artifact.source must be release_url|file|build_dir")
        version_ok = False
        if isinstance(version, str) and version.lower() not in _FORBIDDEN_VERSIONS:
            version_ok = bool(_VERSION_RE.match(version))
            if not version_ok and source == "build_dir":
                version_ok = bool(_BUILD_DIR_VERSION_RE.match(version))
        if not version_ok:
            errors.append(
                "artifact.version must be an explicit semver version "
                "(or <branch>-<commit> when source=build_dir; latest/main rejected)"
            )
        sha = art.get("sha256")
        if source == "build_dir":
            if "sha256" in art:
                errors.append("artifact.sha256 is not allowed when source=build_dir")
        elif not isinstance(sha, str) or not re.match(r"^[a-f0-9]{64}$", sha or ""):
            errors.append("artifact.sha256 must be 64 lowercase hex characters")
        if art.get("arch") != "x86_64":
            errors.append("artifact.arch must be x86_64")
        if source == "release_url":
            if "path" in art:
                errors.append("artifact.path is not allowed when source=release_url")
            url = art.get("url")
            if not isinstance(url, str) or not url.startswith("https://"):
                errors.append("artifact.url must be an https URL when source=release_url")
        elif source in ("file", "build_dir"):
            if "url" in art:
                errors.append("artifact.url is not allowed when source=%s" % source)
            _check_abs(art, "artifact", "path", errors)
            if "path" not in art:
                errors.append("artifact.path is required when source=%s" % source)

    build = data.get("build")
    if isinstance(art, dict) and art.get("source") == "build_dir":
        if build is None:
            errors.append("manifest.build is required when artifact.source=build_dir")
    elif build is not None:
        errors.append("manifest.build is only allowed when artifact.source=build_dir")
    if build is not None and not isinstance(build, dict):
        errors.append("manifest.build must be an object")
    if isinstance(build, dict):
        errors += _check_keys(build, "build", ["commit", "image", "toolchain", "dirty"])
        commit = build.get("commit")
        if not isinstance(commit, str) or not _COMMIT_RE.match(commit):
            errors.append("build.commit must be 40 lowercase hex characters")
        image = build.get("image")
        if not isinstance(image, str) or not _IMAGE_RE.match(image):
            errors.append("build.image must be <ref>@sha256:<64 lowercase hex> or sha256:<64 lowercase hex>")
        toolchain = build.get("toolchain")
        if not isinstance(toolchain, str) or not toolchain.strip():
            errors.append("build.toolchain must be a non-empty string")
        dirty = build.get("dirty")
        if not isinstance(dirty, bool):
            errors.append("build.dirty must be a boolean")
        elif dirty:
            errors.append("build.dirty must be false; nightly builds require a clean tree")
        if isinstance(art, dict) and isinstance(art.get("version"), str) and isinstance(commit, str):
            version = art["version"]
            match = None if _VERSION_RE.match(version) else _BUILD_DIR_VERSION_RE.match(version)
            if match and not commit.startswith(match.group(1)):
                errors.append(
                    "artifact.version commit suffix must match build.commit"
                )

    ports = data.get("ports")
    errors += _check_keys(ports, "ports", ["master_rpc", "worker_rpc", "web"])
    if isinstance(ports, dict):
        for key in ("master_rpc", "worker_rpc", "web"):
            _check_port(ports, "ports", key, errors)

    dirs = data.get("dirs")
    errors += _check_keys(dirs, "dirs", ["meta", "journal", "worker_data", "logs"])
    if isinstance(dirs, dict):
        for key in ("meta", "journal", "logs"):
            _check_abs(dirs, "dirs", key, errors)
        worker_data = dirs.get("worker_data")
        if not isinstance(worker_data, list) or len(worker_data) != 1:
            errors.append("dirs.worker_data must contain exactly one path in P1")
        else:
            for idx, entry in enumerate(worker_data):
                if not _is_abs_path(entry):
                    errors.append("dirs.worker_data[%d] must be an absolute path without '..'" % idx)

    if isinstance(inst, dict) and isinstance(dirs, dict):
        work = inst.get("work_dir")
        if _is_abs_path(work):
            prefix = work.rstrip("/") + "/"
            entries = [(key, dirs.get(key)) for key in ("meta", "journal", "logs")]
            worker_data = dirs.get("worker_data")
            if isinstance(worker_data, list):
                entries += [
                    ("worker_data[%d]" % idx, entry)
                    for idx, entry in enumerate(worker_data)
                ]
            for key, value in entries:
                if _is_abs_path(value) and not value.startswith(prefix):
                    errors.append("dirs.%s must be under instance.work_dir" % key)

    fuse = data.get("fuse")
    errors += _check_keys(fuse, "fuse", ["enabled"], ["mount_options"])
    if isinstance(fuse, dict):
        if not isinstance(fuse.get("enabled"), bool):
            errors.append("fuse.enabled must be a boolean")
        options = fuse.get("mount_options")
        if options is not None:
            if not isinstance(options, list) or len(options) > 16:
                errors.append("fuse.mount_options must be a list of at most 16 strings")
            else:
                for idx, option in enumerate(options):
                    if not isinstance(option, str) or not option:
                        errors.append("fuse.mount_options[%d] must be a non-empty string" % idx)
                    elif option.startswith(_FORBIDDEN_MOUNT_PREFIXES) or option == "-c" or option.startswith("-c="):
                        errors.append(
                            "fuse.mount_options[%d] may not override --mnt-path/--conf/-c" % idx
                        )

    timeouts = data.get("timeouts")
    errors += _check_keys(timeouts, "timeouts", ["startup", "readiness", "teardown"])
    if isinstance(timeouts, dict):
        limits = {"startup": (10, 3600), "readiness": (10, 3600), "teardown": (5, 600)}
        for key, (low, high) in limits.items():
            value = timeouts.get(key)
            if not isinstance(value, int) or isinstance(value, bool) or not low <= value <= high:
                errors.append("timeouts.%s must be an integer in %d..%d" % (key, low, high))

    fault = data.get("fault_injection")
    if fault is not None:
        errors += _check_keys(
            fault, "fault_injection", ["enabled", "auth_token_env"],
            ["token_file", "control_port"],
        )
        if isinstance(fault, dict):
            if not isinstance(fault.get("enabled"), bool):
                errors.append("fault_injection.enabled must be a boolean")
            token_env = fault.get("auth_token_env")
            if not isinstance(token_env, str) or not re.match(
                    r"^[A-Za-z_][A-Za-z0-9_]{0,63}$", token_env or ""):
                errors.append(
                    "fault_injection.auth_token_env must be an environment variable name"
                )
            token_file = fault.get("token_file")
            if fault.get("enabled") is True:
                if not isinstance(token_file, str) or not token_file.startswith("/runs/") \
                        or not _is_abs_path(token_file):
                    errors.append(
                        "fault_injection.token_file must be an absolute path under /runs"
                    )
            elif token_file is not None:
                if not isinstance(token_file, str) or not token_file.startswith("/runs/") \
                        or not _is_abs_path(token_file):
                    errors.append(
                        "fault_injection.token_file must be an absolute path under /runs"
                    )
            if fault.get("control_port") is not None:
                _check_port(fault, "fault_injection", "control_port", errors)

    env = data.get("env")
    if env is not None:
        errors += _check_keys(env, "env", [], ["RUST_LOG", "RUST_BACKTRACE", "TZ"])
        if isinstance(env, dict):
            if "RUST_LOG" in env and not isinstance(env["RUST_LOG"], str):
                errors.append("env.RUST_LOG must be a string")
            if "RUST_BACKTRACE" in env and env["RUST_BACKTRACE"] not in ("0", "1", "full"):
                errors.append("env.RUST_BACKTRACE must be 0|1|full")
            if "TZ" in env and not isinstance(env["TZ"], str):
                errors.append("env.TZ must be a string")

    return errors


def derive_ports(data):
    """Expand the three declared ports into the full set and lint conflicts."""
    ports = data["ports"]
    derived = {
        "master_rpc": ports["master_rpc"],
        "journal_rpc": ports["master_rpc"] + 1,
        "worker_rpc": ports["worker_rpc"],
        "master_web": ports["web"],
        "worker_web": ports["web"] + 1,
    }
    errors = []
    for name, value in derived.items():
        if not 1024 <= value <= 65535:
            errors.append("derived port %s=%d is out of range" % (name, value))
    values = list(derived.values())
    if len(set(values)) != len(values):
        errors.append("derived ports conflict: %s" % derived)
    fault = data.get("fault_injection") or {}
    control_port = fault.get("control_port") if isinstance(fault, dict) else None
    if control_port is not None:
        if control_port in values:
            errors.append(
                "fault_injection.control_port=%d conflicts with service ports" % control_port
            )
    return derived, errors


def load(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except OSError as exc:
        raise ManifestError(["cannot read manifest %s: %s" % (path, exc)])
    except ValueError as exc:
        raise ManifestError(["manifest %s is not valid JSON: %s" % (path, exc)])
    errors = validate(data)
    if errors:
        raise ManifestError(errors)
    derived, port_errors = derive_ports(data)
    if port_errors:
        raise ManifestError(port_errors)
    return data, derived
