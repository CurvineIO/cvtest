#!/usr/bin/env python3
"""Classify failed nextest cases against a known-failure baseline.

The baseline file lists one `package::test_file::test_case` per line, exactly
as they appear in test_summary.json (test_case keeps its `::` module path).
Blank lines and `#` comments are ignored.

Usage:
  known_failures.py --summary test_summary.json --baseline KNOWN_FILE \\
      [--output known_failures.json]

Exit status is 0 when classification succeeded, including when the baseline
file is absent (every failure then counts as new, which keeps the lane red).
Malformed input exits 2.
"""

import argparse
import json
import sys
from pathlib import Path


def case_key(case):
    return "::".join(
        [
            case.get("package", ""),
            case.get("test_file", ""),
            case.get("test_case", ""),
        ]
    )


def load_baseline(path):
    entries = set()
    if path is None:
        return entries
    path = Path(path)
    if not path.is_file():
        return entries
    for lineno, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.count("::") < 2:
            raise ValueError(
                f"{path}:{lineno}: expected package::test_file::test_case, "
                f"got {line!r}"
            )
        entries.add(line)
    return entries


def classify(summary, baseline):
    failed = [
        case for case in summary.get("test_cases", [])
        if case.get("status") == "FAILED"
    ]
    failed_keys = {}
    for case in failed:
        failed_keys.setdefault(case_key(case), case)

    known = [key for key in failed_keys if key in baseline]
    new = [key for key in failed_keys if key not in baseline]
    stale = sorted(baseline - set(failed_keys))
    return {
        "failed": len(failed_keys),
        "known": len(known),
        "new": len(new),
        "known_cases": known,
        "new_cases": new,
        "stale_entries": stale,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--summary", required=True)
    parser.add_argument("--baseline", required=True)
    parser.add_argument("--output")
    args = parser.parse_args(argv)

    try:
        summary = json.loads(Path(args.summary).read_text(encoding="utf-8"))
        baseline = load_baseline(args.baseline)
    except (OSError, ValueError) as exc:
        print(f"known_failures: {exc}", file=sys.stderr)
        return 2

    result = classify(summary, baseline)
    text = json.dumps(result, indent=2) + "\n"
    if args.output:
        Path(args.output).write_text(text, encoding="utf-8")
    sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
