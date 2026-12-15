#!/usr/bin/env python3
"""Derive a curated LTP runtest suite by removing an exclusion list.

The full-chain reports historically used the JuiceFS compatibility suites
fs-jfs and syscalls-jfs: the stock LTP fs/syscalls runtest files minus the
entries JuiceFS drops for user-space filesystems. The exclusion lists live
under suites/ltp/exclusions; this tool rebuilds the runtest files against a
pinned LTP tree so the result is reviewable and reproducible.

The output keeps the LTP runtest line format. Source comments are replaced by
a provenance header; duplicate tags are preserved because runltp resolves them
with last-run-wins, exactly as the report parser does.
"""

import argparse
import os
import sys
from pathlib import Path


def _entries(path):
    lines = []
    with open(path, "r", encoding="utf-8") as handle:
        for raw in handle:
            line = raw.rstrip("\n")
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            lines.append(line)
    return lines


def _tags(lines):
    return {line.split()[0] for line in lines if line.split()}


def derive(source, exclude, name, ltp_version, description):
    kept = _entries(source)
    removed = _entries(exclude)
    removed_tags = _tags(removed)
    result = [line for line in kept if line.split()[0] not in removed_tags]
    missing = sorted(removed_tags - _tags(kept))
    header = [
        "#DESCRIPTION:Curvine full-chain LTP suite %s (%s)" % (name, description),
        "# Generated from LTP %s runtest/%s minus the JuiceFS exclusion list."
        % (ltp_version, Path(source).name),
        "# Regenerate with tools/derive_ltp_suite.py; do not edit by hand.",
    ]
    return header + result, len(kept), len(result), len(removed_tags), missing


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, help="stock LTP runtest file")
    parser.add_argument("--exclude", required=True, help="JuiceFS exclusion list")
    parser.add_argument("--name", required=True, help="output suite name, e.g. fs-jfs")
    parser.add_argument("--ltp-version", required=True)
    parser.add_argument("--description", default="")
    parser.add_argument("--out", required=True)
    parser.add_argument("--strict", action="store_true",
                        help="fail when an exclusion tag is absent from the source")
    args = parser.parse_args(argv)

    lines, total, kept, excluded, missing = derive(
        args.source, args.exclude, args.name, args.ltp_version, args.description)
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("%s: %d entries, %d excluded, %d kept" % (args.out, total, excluded, kept))
    if missing:
        print("exclusions absent from LTP %s: %s" % (
            args.ltp_version, ", ".join(missing)), file=sys.stderr)
        if args.strict:
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
