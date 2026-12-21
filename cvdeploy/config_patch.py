"""Patch the extracted curvine-cluster.toml using only the whitelisted keys."""

import os
import re

from .contract import FAULT_PATCH_KEYS, PATCH_KEYS


class PatchError(Exception):
    def __init__(self, key, message):
        self.key = key
        super().__init__("%s: %s" % (key, message))


def _quote(value):
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _section_range(lines, name):
    header = "[%s]" % name
    start = None
    for index, line in enumerate(lines):
        if line.strip() == header:
            start = index
            break
    if start is None:
        return None
    end = len(lines)
    for index in range(start + 1, len(lines)):
        if re.match(r"^\s*\[", lines[index]):
            end = index
            break
    return start, end


def _set_scalar(lines, section, key, literal, errors):
    span = _section_range(lines, section)
    if span is None:
        errors.append((key, "section [%s] not found" % section))
        return
    start, end = span
    pattern = re.compile(r"^\s*" + re.escape(key) + r"\s*=")
    for index in range(start + 1, end):
        if pattern.match(lines[index]):
            lines[index] = "%s = %s\n" % (key, literal)
            return
    insert_at = end
    while insert_at - 1 > start and not lines[insert_at - 1].strip():
        insert_at -= 1
    lines.insert(insert_at, "%s = %s\n" % (key, literal))


def _set_inline_log_dir(lines, section, literal, errors):
    span = _section_range(lines, section)
    if span is None:
        errors.append(("%s.log.log_dir" % section, "section [%s] not found" % section))
        return
    start, end = span
    for index in range(start + 1, end):
        if re.match(r"^\s*log\s*=\s*\{", lines[index]):
            replaced, count = re.subn(
                r'log_dir\s*=\s*"[^"]*"', "log_dir = %s" % literal, lines[index], count=1
            )
            if count != 1:
                errors.append(("%s.log.log_dir" % section, "inline log table has no log_dir"))
            else:
                lines[index] = replaced
            return
    errors.append(("%s.log.log_dir" % section, "inline log table not found"))


def _replace_array(lines, section, key, literal, errors):
    span = _section_range(lines, section)
    if span is None:
        errors.append((key, "section [%s] not found" % section))
        return
    start, end = span
    pattern = re.compile(r"^\s*" + re.escape(key) + r"\s*=")
    for index in range(start + 1, end):
        if not pattern.match(lines[index]):
            continue
        if "]" in lines[index]:
            lines[index] = "%s = %s\n" % (key, literal)
            return
        closing = index + 1
        while closing < end and not re.match(r"^\s*\]", lines[closing]):
            closing += 1
        if closing >= end:
            errors.append((key, "unterminated array"))
            return
        lines[index : closing + 1] = ["%s = %s\n" % (key, literal)]
        return
    errors.append((key, "key not found in [%s]" % section))


def _set_section_scalar(lines, section, key, literal, errors):
    span = _section_range(lines, section)
    if span is None:
        if lines and lines[-1].strip():
            lines.append("\n")
        lines.append("[%s]\n" % section)
        lines.append("%s = %s\n" % (key, literal))
        return
    start, end = span
    pattern = re.compile(r"^\s*" + re.escape(key) + r"\s*=")
    for index in range(start + 1, end):
        if pattern.match(lines[index]):
            lines[index] = "%s = %s\n" % (key, literal)
            return
    insert_at = end
    while insert_at - 1 > start and not lines[insert_at - 1].strip():
        insert_at -= 1
    lines.insert(insert_at, "%s = %s\n" % (key, literal))


def _master_host(topology):
    if not isinstance(topology, dict) or not topology.get("master_host"):
        raise ValueError("split topology with master_host is required to patch config")
    return topology["master_host"]


def _verify(conf_path, manifest, ports, topology):
    with open(conf_path, "r", encoding="utf-8") as handle:
        text = handle.read()
    dirs = manifest["dirs"]
    journal_host = master_host = _master_host(topology)
    checks = [
        ("master.meta_dir", 'meta_dir = %s' % _quote(dirs["meta"])),
        ("master.rpc_port", "rpc_port = %d" % ports["master_rpc"]),
        ("master.web_port", "web_port = %d" % ports["master_web"]),
        ("journal.journal_dir", 'journal_dir = %s' % _quote(dirs["journal"])),
        ("journal.rpc_port", "rpc_port = %d" % ports["journal_rpc"]),
        (
            "journal.journal_addrs",
            'journal_addrs = [{id = 1, hostname = %s, port = %d}]'
            % (_quote(journal_host), ports["journal_rpc"]),
        ),
        ("worker.rpc_port", "rpc_port = %d" % ports["worker_rpc"]),
        ("worker.web_port", "web_port = %d" % ports["worker_web"]),
        (
            "worker.data_dir",
            "data_dir = [%s]" % _quote("[DISK]" + dirs["worker_data"][0]),
        ),
        ("log.log_dir", "log_dir = %s" % _quote(dirs["logs"])),
        (
            "client.master_addrs",
            'master_addrs = [{hostname = %s, port = %d}]'
            % (_quote(master_host), ports["master_rpc"]),
        ),
        ("client.short_circuit", "short_circuit = false"),
    ]
    fault = manifest.get("fault_injection") or {}
    if isinstance(fault, dict) and fault.get("enabled") is True:
        checks += [
            ("fault_injection.enabled", "enabled = true"),
            (
                "fault_injection.auth_token_env",
                "auth_token_env = %s" % _quote(fault["auth_token_env"]),
            ),
        ]
    for key, needle in checks:
        if needle not in text:
            raise PatchError(key, "verification failed after write")
    if text.count("log_dir = %s" % _quote(dirs["logs"])) < 4:
        raise PatchError("log.log_dir", "expected at least four log_dir patches")

    try:
        import tomllib  # Python 3.11+
    except ImportError:
        return
    try:
        with open(conf_path, "rb") as handle:
            tomllib.load(handle)
    except Exception as exc:  # noqa: BLE001 - any parse error means a broken patch
        raise PatchError("config", "patched TOML does not parse: %s" % exc)


def patch(conf_path, manifest, ports, topology):
    """Rewrite the whitelisted keys in place and return the audited key list."""
    with open(conf_path, "r", encoding="utf-8") as handle:
        lines = handle.readlines()

    dirs = manifest["dirs"]
    logs_literal = _quote(dirs["logs"])
    journal_host = master_host = _master_host(topology)
    errors = []

    _set_scalar(lines, "master", "meta_dir", _quote(dirs["meta"]), errors)
    _set_scalar(lines, "master", "rpc_port", str(ports["master_rpc"]), errors)
    _set_scalar(lines, "master", "web_port", str(ports["master_web"]), errors)
    _set_inline_log_dir(lines, "master", logs_literal, errors)

    _set_scalar(lines, "journal", "journal_dir", _quote(dirs["journal"]), errors)
    _set_scalar(lines, "journal", "rpc_port", str(ports["journal_rpc"]), errors)
    _replace_array(
        lines,
        "journal",
        "journal_addrs",
        '[{id = 1, hostname = %s, port = %d}]'
        % (_quote(journal_host), ports["journal_rpc"]),
        errors,
    )

    _set_scalar(lines, "worker", "rpc_port", str(ports["worker_rpc"]), errors)
    _set_scalar(lines, "worker", "web_port", str(ports["worker_web"]), errors)
    _replace_array(
        lines,
        "worker",
        "data_dir",
        "[%s]" % _quote("[DISK]" + dirs["worker_data"][0]),
        errors,
    )
    _set_inline_log_dir(lines, "worker", logs_literal, errors)

    _set_inline_log_dir(lines, "fuse", logs_literal, errors)
    _set_scalar(lines, "log", "log_dir", logs_literal, errors)
    _set_scalar(
        lines,
        "client",
        "master_addrs",
        '[{hostname = %s, port = %d}]' % (_quote(master_host), ports["master_rpc"]),
        errors,
    )
    # The client and server roles run in separate containers, so an apparent
    # hostname match with the worker does not mean the worker data dir is
    # reachable from FUSE.
    _set_scalar(lines, "client", "short_circuit", "false", errors)

    fault = manifest.get("fault_injection") or {}
    fault_enabled = isinstance(fault, dict) and fault.get("enabled") is True
    if fault_enabled:
        token_env = fault.get("auth_token_env")
        if not isinstance(token_env, str) or not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", token_env):
            raise PatchError("fault_injection.auth_token_env",
                             "auth_token_env is missing or invalid")
        _set_section_scalar(lines, "fault_injection", "enabled", "true", errors)
        _set_section_scalar(
            lines, "fault_injection", "auth_token_env",
            _quote(token_env), errors,
        )

    if errors:
        key, message = errors[0]
        raise PatchError(key, message)

    text = "".join(lines)
    tmp = conf_path + ".cvdeploy.tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    os.chmod(tmp, 0o644)
    os.replace(tmp, conf_path)

    _verify(conf_path, manifest, ports, topology)
    return list(PATCH_KEYS) + (list(FAULT_PATCH_KEYS) if fault_enabled else [])
