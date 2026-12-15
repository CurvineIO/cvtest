#!/usr/bin/env python3
"""Run the metadata and FIO benchmark suites and write the perf fragment.

The historical full-chain performance tables are reproduced from two sources:
curvine-cli bench --json for metadata and build/tests/fio-bench.py --json for
FIO. The gate stays report-only; status labels only mark rows for humans.
"""

import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

ITEM_RE = re.compile(r"^[A-Z][A-Za-z0-9 .-]{1,63}$")


def _write(path, data):
    tmp = str(path) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2)
        handle.write("\n")
    os.replace(tmp, path)


def _number(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value
    return None


def _int(value):
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _metadata_rows(payload):
    rows = []
    for result in payload.get("results") or []:
        if not isinstance(result, dict):
            continue
        item = result.get("item")
        if not isinstance(item, str) or not ITEM_RE.match(item):
            continue
        value = _number(result.get("value"))
        rows.append({
            "item": item,
            "value": value,
            "value_unit": "ops/s" if value is not None else None,
            "avg_cost_ms": _number(result.get("cost")),
            "p50_ms": _number(result.get("latency_p50_ms")),
            "p95_ms": _number(result.get("latency_p95_ms")),
            "p99_ms": _number(result.get("latency_p99_ms")),
            "max_ms": _number(result.get("latency_max_ms")),
            "samples": _int(result.get("latency_samples")),
            "errors": _int(result.get("errors")),
        })
    return rows


def _block_label(size):
    size = int(size)
    if size % (1024 ** 2) == 0:
        return "%dMB" % (size // (1024 ** 2))
    if size % 1024 == 0:
        return "%dKB" % (size // 1024)
    return "%dB" % size


def _fio_rows(payload):
    rows = []
    for result in payload.get("tests") or []:
        if not isinstance(result, dict):
            continue
        name = "%s %s" % (result.get("item"), _block_label(result.get("block_size") or 0))
        if not ITEM_RE.match(name):
            continue
        rows.append({
            "item": name,
            "speed_gib_s": _number(result.get("speed_gib_s")),
            "iops": _number(result.get("iops")),
            "avg_cost_ms": _number(result.get("avg_cost_ms")),
            "p50_ms": _number(result.get("p50_ms")),
            "p95_ms": _number(result.get("p95_ms")),
            "p99_ms": _number(result.get("p99_ms")),
            "max_ms": _number(result.get("max_ms")),
            "samples": _int(result.get("samples")),
            "errors": _int(result.get("errors")),
        })
    return rows


def _json_payload(text):
    """Parse the benchmark JSON even when log lines share stdout with it."""
    lines = text.splitlines()
    decoder = json.JSONDecoder()
    for index, line in enumerate(lines):
        if not line.startswith("{"):
            continue
        try:
            # Only the first document: fio-bench prints its cleanup lines to
            # the same stream after the JSON, so trailing text is expected.
            payload, _ = decoder.raw_decode("\n".join(lines[index:]))
            return payload
        except ValueError:
            continue
    return None


def _run(cmd, log_path):
    with open(log_path, "w", encoding="utf-8") as log:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        log.write(proc.stdout or "")
    print("[perf] %s -> rc=%d" % (cmd[0], proc.returncode))
    return proc.returncode, proc.stdout or ""


def _fio_command(fio_script, mount, threads, file_size=None, timeout=None,
                 fio_threads=None):
    cmd = [
        sys.executable, str(fio_script),
        "--directory", "%s/fio-bench" % mount,
        "--bs-list", "64K,256K,1M",
        "--threads", str(threads if fio_threads is None else fio_threads),
        "--json",
    ]
    if file_size:
        cmd += ["--file-size", file_size]
    if timeout is not None:
        cmd += ["--timeout", str(timeout)]
    return cmd


def _metadata_command(cli, conf, small_file_count, threads):
    """Run the metadata baseline through the direct client (cv:// path).

    The baseline invokes `cv bench --workload metadata` without --path, so the
    default cv:// base path selects BenchMode::Client. The cluster config is
    passed explicitly because the CLI only auto-discovers ./conf and would
    otherwise fall back to localhost:8995 inside the client container.
    """
    cmd = [str(cli)]
    if conf:
        cmd += ["--conf", str(conf)]
    cmd += [
        "bench",
        "--workload", "metadata",
        "--small-file-count", str(small_file_count),
        "--threads", str(threads),
        "--json",
    ]
    return cmd


def _dist_binary(repo, name):
    """Locate a built binary: build.sh stages them under dist/lib, not dist/bin."""
    for sub in ("lib", "bin"):
        path = repo / "build" / "dist" / sub / name
        if path.is_file():
            return path
    return repo / "build" / "dist" / "lib" / name


def _overall(metadata, fio, complete):
    if not complete:
        return "failed"
    # Row verdicts need the frozen baseline, which the report chain owns; the
    # fragment only states that this run produced usable measurements.
    if metadata or fio:
        return "passed"
    return "failed"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default=os.environ.get("REPO_ROOT", "/workspace"))
    parser.add_argument("--mount", required=True)
    parser.add_argument("--conf", default=None,
                        help="Cluster config for direct-client metadata mode")
    parser.add_argument("--baseline", default=None)
    parser.add_argument("--out", required=True)
    parser.add_argument("--small-file-count", type=int, default=5000)
    parser.add_argument("--threads", type=int, default=40)
    # fio-bench sizes each job from the block size and caps it at 1G, which on
    # a slow random-write path exceeds its per-item timeout and discards the
    # whole FIO table. A smaller per-job size keeps the same block sizes,
    # threads and queue depth while bounding the bytes per item.
    parser.add_argument("--fio-file-size", default=None,
                        help="Per-job FIO file size; default lets fio-bench size it")
    parser.add_argument("--fio-threads", type=int, default=16,
                        help="FIO jobs; separate from metadata --threads (baseline 16)")
    parser.add_argument("--fio-timeout", type=int, default=None,
                        help="Per-item FIO timeout in seconds; 0 disables, unset keeps the default")
    args = parser.parse_args(argv)

    started = time.monotonic()
    out_dir = Path(args.out).parent
    out_dir.mkdir(parents=True, exist_ok=True)
    repo = Path(args.repo)
    cli = _dist_binary(repo, "curvine-cli")
    fio_script = repo / "build" / "dist" / "tests" / "fio-bench.py"

    conf = args.conf or str(repo / "build" / "dist" / "conf" / "curvine-cluster.toml")
    meta_cmd = _metadata_command(cli, conf, args.small_file_count, args.threads)
    meta_rc, meta_out = _run(meta_cmd, out_dir / "perf-metadata.log")
    meta_payload = _json_payload(meta_out) if meta_rc == 0 else None
    if meta_payload is not None:
        (out_dir / "perf-metadata.json").write_text(json.dumps(meta_payload, indent=2) + "\n")

    fio_cmd = _fio_command(fio_script, args.mount, args.threads,
                           args.fio_file_size, args.fio_timeout,
                           args.fio_threads)
    fio_rc, fio_out = _run(fio_cmd, out_dir / "perf-fio.log")
    fio_payload = _json_payload(fio_out) if fio_rc == 0 else None
    if fio_payload is not None:
        (out_dir / "perf-fio.json").write_text(json.dumps(fio_payload, indent=2) + "\n")

    metadata = _metadata_rows(meta_payload) if meta_payload else []
    fio = _fio_rows(fio_payload) if fio_payload else []
    status = _overall(metadata, fio, meta_payload is not None and fio_payload is not None)

    evidence = {}
    for key, name in (("metadata_json", "perf-metadata.json"), ("fio_json", "perf-fio.json")):
        if (out_dir / name).is_file():
            evidence[key] = name

    performance = {
        "status": status,
        "gate_mode": "report_only",
        "context": {
            "threads": args.threads,
            "small_file_count": args.small_file_count,
            # Wall clock is what the lane budget is calibrated against.
            "duration_seconds": int(time.monotonic() - started),
            # Metadata uses the direct client path; FIO runs over FUSE.
            "mount": "client_fuse",
            "fs_type": "curvine",
        },
        "metadata": metadata,
        "fio": fio,
    }
    if evidence:
        performance["evidence"] = evidence
    fragment = {
        "profile": "perf-benchmark",
        "suites": [],
        "cases": [],
        "groups": [],
        "cleanup": "not_recorded",
        "performance": performance,
    }
    _write(args.out, fragment)
    print("[perf] status=%s, metadata=%d rows, fio=%d rows"
          % (status, len(metadata), len(fio)))
    return 0 if status == "passed" else 1


if __name__ == "__main__":
    sys.exit(main())
