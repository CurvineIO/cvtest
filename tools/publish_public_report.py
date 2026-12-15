#!/usr/bin/env python3
"""Dispatch a validated public report to the test-reports repository.

The report and metadata are produced by tools/render_public_report.py. This
script only forwards the sanitized Markdown; it never uploads run.json, logs,
paths, or credentials. The receiving repository owns the write permission.
TEST_REPORTS_REPO and TEST_REPORTS_CHANNEL set the destination defaults; the
probe channel is written to a directory Hugo never renders, and --withdraw
asks the receiver to delete a report dispatched by mistake.
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys

TOOLS_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, TOOLS_DIR)
import render_public_report as container_report  # noqa: E402
import render_full_chain_report as full_chain_report  # noqa: E402

MAX_PAYLOAD_BYTES = 60000
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
CHANNELS = ("release", "probe")
KINDS = {
    "container-lane": container_report,
    "full-chain": full_chain_report,
}


def _read(path):
    with open(path, "r", encoding="utf-8") as handle:
        return handle.read()


def _identity(meta, channel, module):
    if channel not in CHANNELS:
        raise ValueError("channel must be one of %s" % ", ".join(CHANNELS))
    if not isinstance(meta, dict):
        raise ValueError("metadata is not an object")
    date = meta.get("date")
    slug = meta.get("slug")
    if not isinstance(date, str) or not module.DATE_RE.match(date):
        raise ValueError("metadata date must be YYYY-MM-DD")
    if slug != module.SLUG:
        raise ValueError("metadata slug must be %s" % module.SLUG)
    expected = "%s-%s.md" % (date, module.SLUG)
    if meta.get("filename") != expected:
        raise ValueError("metadata filename must be %s" % expected)
    return date, expected


def _encode(payload):
    encoded = json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    if len(encoded) > MAX_PAYLOAD_BYTES:
        raise ValueError("payload is %d bytes, above the %d byte limit"
                         % (len(encoded), MAX_PAYLOAD_BYTES))
    return encoded


def build_payload(text, meta, channel="release", module=container_report):
    date, expected = _identity(meta, channel, module)
    payload = {
        "event_type": module.EVENT_TYPE,
        "client_payload": {
            "date": date,
            "slug": module.SLUG,
            "channel": channel,
            "content": text,
        },
    }
    return _encode(payload), expected


def build_withdraw_payload(meta, channel="release", module=container_report):
    date, expected = _identity(meta, channel, module)
    payload = {
        "event_type": module.EVENT_TYPE + "-withdraw",
        "client_payload": {
            "date": date,
            "slug": module.SLUG,
            "channel": channel,
        },
    }
    return _encode(payload), expected


def dispatch(repo, payload, token):
    env = dict(os.environ, GH_TOKEN=token)
    proc = subprocess.run(
        ["gh", "api", "--method", "POST", "repos/%s/dispatches" % repo, "--input", "-"],
        input=payload,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).decode("utf-8", "replace").strip()
        raise RuntimeError("gh api failed (%d): %s" % (proc.returncode, detail))
    return (proc.stdout or b"").decode("utf-8", "replace").strip()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report")
    parser.add_argument("--meta", required=True)
    parser.add_argument("--repo",
                        default=os.environ.get("TEST_REPORTS_REPO", "CurvineIO/test-reports"))
    parser.add_argument("--kind", default="container-lane", choices=sorted(KINDS),
                        help="report kind; selects the dispatch event and filename slug")
    parser.add_argument("--channel", default=os.environ.get("TEST_REPORTS_CHANNEL", "release"),
                        choices=CHANNELS,
                        help="probe lands in content/_probe, which Hugo never renders")
    parser.add_argument("--withdraw", action="store_true",
                        help="ask the receiving repository to delete this report")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    if not REPO_RE.match(args.repo):
        print("repo must be owner/name", file=sys.stderr)
        return 2
    module = KINDS[args.kind]
    try:
        meta = json.loads(_read(args.meta))
    except (OSError, ValueError) as exc:
        print("cannot read report inputs: %s" % exc, file=sys.stderr)
        return 2

    if args.withdraw:
        event = module.EVENT_TYPE + "-withdraw"
        try:
            payload, filename = build_withdraw_payload(meta, args.channel, module)
        except ValueError as exc:
            print("cannot build payload: %s" % exc, file=sys.stderr)
            return 2
    else:
        event = module.EVENT_TYPE
        if not args.report:
            print("--report is required unless --withdraw is set", file=sys.stderr)
            return 2
        try:
            text = _read(args.report)
        except OSError as exc:
            print("cannot read report inputs: %s" % exc, file=sys.stderr)
            return 2
        errors = module.validate_document(
            text, meta.get("date") if isinstance(meta, dict) else None)
        if errors:
            for error in errors:
                print("invalid report: %s" % error, file=sys.stderr)
            return 2
        try:
            payload, filename = build_payload(text, meta, args.channel, module)
        except ValueError as exc:
            print("cannot build payload: %s" % exc, file=sys.stderr)
            return 2

    if args.dry_run:
        print("would dispatch %s to %s (%d bytes, event %s, channel %s)"
              % (filename, args.repo, len(payload), event, args.channel))
        return 0
    if not shutil.which("gh"):
        print("gh is required to dispatch the report", file=sys.stderr)
        return 2
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if not token:
        print("GH_TOKEN or GITHUB_TOKEN is required", file=sys.stderr)
        return 2
    try:
        dispatch(args.repo, payload, token)
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print("dispatched %s to %s (%d bytes, event %s)" % (filename, args.repo, len(payload), event))
    return 0


if __name__ == "__main__":
    sys.exit(main())
