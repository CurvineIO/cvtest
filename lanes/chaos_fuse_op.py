#!/usr/bin/env python3
"""Perform one bounded filesystem operation and print a JSON result."""
import argparse
import hashlib
import json
import os
import sys
import time


def payload(seed, size):
    block = hashlib.sha256(str(seed).encode()).digest()
    return (block * ((size + len(block) - 1) // len(block)))[:size]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--op", choices=("mkdir", "write", "read", "stat", "remove"), required=True)
    parser.add_argument("--path", required=True)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--size", type=int, default=0)
    args = parser.parse_args()
    started = time.monotonic()
    result = {"ok": False, "op": args.op}
    try:
        if args.op == "mkdir":
            os.mkdir(args.path)
        elif args.op == "write":
            data = payload(args.seed, args.size)
            fd = os.open(args.path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                offset = 0
                while offset < len(data):
                    offset += os.write(fd, data[offset:])
                os.fsync(fd)
            finally:
                os.close(fd)
            result["sha256"] = hashlib.sha256(data).hexdigest()
            result["size"] = len(data)
        elif args.op == "read":
            fd = os.open(args.path, os.O_RDONLY)
            chunks = []
            try:
                while True:
                    chunk = os.read(fd, 65536)
                    if not chunk:
                        break
                    chunks.append(chunk)
            finally:
                os.close(fd)
            data = b"".join(chunks)
            result["sha256"] = hashlib.sha256(data).hexdigest()
            result["size"] = len(data)
        elif args.op == "stat":
            info = os.stat(args.path)
            result["size"] = info.st_size
            result["is_dir"] = os.path.isdir(args.path)
        elif args.op == "remove":
            if os.path.isdir(args.path) and not os.path.islink(args.path):
                os.rmdir(args.path)
            else:
                os.unlink(args.path)
        result["ok"] = True
    except OSError as exc:
        result["error"] = "%s: %s" % (exc.__class__.__name__, exc.strerror or str(exc))
        result["errno"] = exc.errno
    except Exception as exc:
        result["error"] = exc.__class__.__name__
    result["elapsed_ms"] = int((time.monotonic() - started) * 1000)
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
