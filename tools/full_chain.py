#!/usr/bin/env python3
"""Profile matrix, coverage checks and aggregation for the full-chain lane.

The full-chain baseline is not a single run.json: it is seven independent
profiles. This tool keeps the baseline in one manifest, turns it into a GitHub
Actions matrix, reports coverage gaps, and merges per-profile fragments into
one aggregate document for the public report.

Only the standard library is used so the tool runs on the hosted runner before
any project dependency is installed.
"""

import argparse
import datetime
import fnmatch
import json
import os
import re
import sys
from pathlib import Path

SCHEMA_VERSION = 1
PROFILE_RE = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
PROFILE_STATUSES = {"passed", "failed", "skipped", "not_run"}
CLEANUP_STATUSES = {"passed", "failed", "not_recorded"}
PREFLIGHT_STATUSES = {"passed", "failed", "not_recorded"}
REPORT_ONLY_STATUSES = {"passed", "degraded", "failed", "skipped", "not_run"}
MAX_CASES = 200


class ManifestError(Exception):
    def __init__(self, errors):
        self.errors = list(errors)
        super().__init__("; ".join(self.errors))


def _repo_roots(cvtest_root=None, curvine_root=None):
    here = Path(__file__).resolve().parent.parent
    cvtest = Path(cvtest_root or os.environ.get("CVTEST_DIR") or here)
    curvine = Path(curvine_root or os.environ.get("CURVINE_DIR") or "")
    return {"cvtest": cvtest, "curvine": curvine}


def _coerce_roots(roots):
    if not roots:
        return _repo_roots()
    return {name: Path(value) if str(value) else Path("") for name, value in roots.items()}


def load_manifest(path):
    with open(path, "r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ManifestError(["manifest must be a JSON object"])
    return data


def validate_manifest(data, roots=None):
    roots = _coerce_roots(roots)
    errors = []
    if data.get("schema_version") != SCHEMA_VERSION:
        errors.append("schema_version must be %d" % SCHEMA_VERSION)
    baseline = data.get("baseline")
    if not isinstance(baseline, dict):
        errors.append("baseline must be an object")
        baseline = {}
    required = baseline.get("required_profiles")
    if not isinstance(required, list) or not required:
        errors.append("baseline.required_profiles must be a non-empty list")
        required = []
    profiles = data.get("profiles")
    if not isinstance(profiles, list) or not profiles:
        errors.append("profiles must be a non-empty list")
        profiles = []

    seen = set()
    for profile in profiles:
        if not isinstance(profile, dict):
            errors.append("each profile must be an object")
            continue
        pid = profile.get("id")
        if not isinstance(pid, str) or not PROFILE_RE.match(pid):
            errors.append("profile id is invalid: %r" % (pid,))
            continue
        if pid in seen:
            errors.append("duplicate profile id: %s" % pid)
        seen.add(pid)
        if not isinstance(profile.get("required"), bool):
            errors.append("%s.required must be a boolean" % pid)
        if not isinstance(profile.get("runner"), str) or not profile["runner"].strip():
            errors.append("%s.runner must be a non-empty string" % pid)
        if not isinstance(profile.get("runner_kind"), str) or profile["runner_kind"] not in ("hosted", "self-hosted"):
            errors.append("%s.runner_kind must be hosted or self-hosted" % pid)
        timeout = profile.get("timeout_minutes")
        if not isinstance(timeout, int) or isinstance(timeout, bool) or timeout <= 0:
            errors.append("%s.timeout_minutes must be a positive integer" % pid)
        if not isinstance(profile.get("report_only"), bool):
            errors.append("%s.report_only must be a boolean" % pid)
        executor = profile.get("executor")
        if not isinstance(executor, dict):
            errors.append("%s.executor must be an object" % pid)
            continue
        command = executor.get("command")
        if not isinstance(command, str) or not command.strip():
            errors.append("%s.executor.command must be a non-empty string" % pid)
        entry = executor.get("entrypoint")
        if not isinstance(entry, str) or not entry.strip():
            errors.append("%s.executor.entrypoint must be a non-empty string" % pid)
        elif not os.path.isabs(entry):
            target = roots["cvtest"] / entry
            if not target.is_file():
                errors.append("%s.executor.entrypoint does not exist: %s" % (pid, entry))
        if not isinstance(profile.get("content"), list) or not profile["content"]:
            errors.append("%s.content must be a non-empty list" % pid)
        sources = profile.get("sources")
        if not isinstance(sources, list) or not sources:
            errors.append("%s.sources must be a non-empty list" % pid)
        else:
            for source in sources:
                if not isinstance(source, str) or not source.strip():
                    errors.append("%s.sources entries must be non-empty strings" % pid)

    for pid in required:
        if pid not in seen:
            errors.append("required profile is missing from profiles: %s" % pid)
    for pid in sorted(seen - set(required)):
        errors.append("profile is not listed in baseline.required_profiles: %s" % pid)

    roots_data = data.get("coverage_roots")
    if not isinstance(roots_data, list) or not roots_data:
        errors.append("coverage_roots must be a non-empty list")
    gaps = data.get("known_gaps", [])
    if not isinstance(gaps, list):
        errors.append("known_gaps must be a list")
    return errors


def _glob(root, pattern):
    if not root or not str(root) or not Path(root).is_dir():
        return []
    return sorted(p for p in Path(root).glob(pattern) if p.is_file())


def _matches(rel, pattern):
    rel = rel.replace(os.sep, "/")
    pattern = pattern.replace(os.sep, "/")
    if fnmatch.fnmatchcase(rel, pattern):
        return True
    try:
        return Path(rel).match(pattern)
    except ValueError:
        return False


def _profile_sources(profile):
    return list(profile.get("sources") or [])


def _suite_status(name, profile, cvtest_root):
    name = name.split(":", 1)[-1]
    if name in (profile.get("builtin_suites") or []):
        return "builtin"
    if name in (profile.get("external_suites") or []):
        return "external"
    if (Path(cvtest_root) / "suites" / "ltp" / "runtest" / name).is_file():
        return "curated"
    return "missing"


def check_manifest(manifest, roots=None):
    roots = _coerce_roots(roots)
    errors = validate_manifest(manifest, roots)
    if errors:
        raise ManifestError(errors)

    profiles = manifest["profiles"]
    by_id = {p["id"]: p for p in profiles}
    required = list(manifest["baseline"]["required_profiles"])
    gaps = []
    missing_sources = []
    unmapped = []
    suite_rows = []

    for pid in required:
        profile = by_id[pid]
        if profile.get("runner_kind") == "self-hosted" and not profile.get("runner_label_var"):
            gaps.append({
                "id": "runner-label-%s" % pid,
                "profile": pid,
                "kind": "runner_not_configured",
                "blocking": True,
                "reason": "A self-hosted profile must name the repository variable that holds its runner labels.",
            })
        for source in _profile_sources(profile):
            if any(ch in source for ch in "*?["):
                root_name = "cvtest"
                if (source.startswith("curvine-") or source.startswith("crates/")
                        or source.startswith("build/") or source.startswith(".github/")):
                    root_name = "curvine"
                matches = _glob(roots[root_name], source)
                if not matches:
                    missing_sources.append({
                        "profile": pid,
                        "repo": root_name,
                        "path": source,
                        "reason": "glob matched no files",
                    })
            else:
                root_name = "cvtest"
                if (source.startswith("curvine-") or source.startswith("crates/")
                        or source.startswith("build/") or source.startswith(".github/")):
                    root_name = "curvine"
                if not (roots[root_name] / source).is_file():
                    missing_sources.append({
                        "profile": pid,
                        "repo": root_name,
                        "path": source,
                        "reason": "file does not exist",
                    })
        for suite in profile.get("suites") or []:
            status = _suite_status(suite, profile, roots["cvtest"])
            suite_rows.append({"profile": pid, "suite": suite, "status": status})
            if status == "missing":
                gaps.append({
                    "id": "%s-%s" % (pid, suite.split(":", 1)[-1]),
                    "profile": pid,
                    "kind": "missing_suite_definition",
                    "blocking": True,
                    "reason": "%s has no definition in the current cvtest checkout." % suite,
                })

    for root in manifest.get("coverage_roots") or []:
        repo = root.get("repo")
        if repo not in roots:
            gaps.append({
                "id": "coverage-root-%s" % repo,
                "profile": root.get("owner", ""),
                "kind": "unknown_repo",
                "blocking": True,
                "reason": "coverage root uses an unknown repo: %s" % repo,
            })
            continue
        base = roots[repo]
        pattern = root.get("pattern") or "*"
        ignored = set(root.get("ignore") or [])
        for path in _glob(base, os.path.join(root.get("path") or "", pattern)):
            rel = path.relative_to(base).as_posix()
            if path.name in ignored or rel in ignored:
                continue
            owners = [
                p["id"] for p in profiles
                if any(_matches(rel, pat) for pat in _profile_sources(p))
            ]
            if not owners:
                unmapped.append({
                    "repo": repo,
                    "path": rel,
                    "suggested_owner": root.get("owner", ""),
                })

    for gap in manifest.get("known_gaps") or []:
        if not isinstance(gap, dict):
            continue
        gaps.append(dict(gap))
        if gap.get("blocking"):
            gap_id = gap.get("id", "unknown")
            if not any(g.get("id") == gap_id for g in gaps[:-1]):
                pass

    # Manifest gaps duplicate suite gaps; keep one entry per id.
    deduped = []
    seen = set()
    for gap in gaps:
        key = gap.get("id") or json.dumps(gap, sort_keys=True)
        if key in seen:
            continue
        seen.add(key)
        deduped.append(gap)

    blocking = [g for g in deduped if g.get("blocking")]
    return {
        "ok": not blocking and not missing_sources,
        "required_profiles": required,
        "profiles": [
            {
                "id": p["id"],
                "runner_kind": p["runner_kind"],
                "runner": p["runner"],
                "timeout_minutes": p["timeout_minutes"],
                "report_only": p["report_only"],
                "executor": p["executor"].get("command"),
                "status": p["executor"].get("status", "ready"),
            }
            for p in profiles
        ],
        "suites": suite_rows,
        "gaps": deduped,
        "blocking_gaps": blocking,
        "missing_sources": missing_sources,
        "unmapped_sources": unmapped,
    }


def plan(manifest, self_hosted_runner="self-hosted"):
    errors = validate_manifest(manifest)
    if errors:
        raise ManifestError(errors)
    include = []
    for profile in manifest["profiles"]:
        if profile["runner_kind"] == "self-hosted":
            runner = [part.strip() for part in self_hosted_runner.split(",") if part.strip()]
            if not runner:
                runner = ["self-hosted"]
        else:
            runner = profile["runner"]
        include.append({
            "profile": profile["id"],
            "runner": runner,
            "runner_kind": profile["runner_kind"],
            "timeout_minutes": profile["timeout_minutes"],
            "report_only": profile["report_only"],
        })
    return {"include": include}


def _int(value, default=0):
    if isinstance(value, bool) or not isinstance(value, int):
        return default
    return max(value, 0)


def _duration(value):
    if not isinstance(value, (int, float)) or isinstance(value, bool) or value < 0:
        return None
    return int(value)


def _status(value, allowed, default="failed"):
    return value if value in allowed else default


def normalize_profile(fragment):
    pid = fragment.get("profile")
    if not isinstance(pid, str) or not PROFILE_RE.match(pid):
        raise ValueError("profile fragment has an invalid profile id")
    suites = []
    for entry in fragment.get("suites") or []:
        if not isinstance(entry, dict):
            continue
        counts = entry.get("counts") if isinstance(entry.get("counts"), dict) else {}
        suites.append({
            "tool": str(entry.get("tool") or "unknown"),
            "suite": str(entry.get("suite") or "unknown:unknown"),
            "status": _status(entry.get("status"), {"passed", "failed", "skipped"}),
            "counts": {
                "total": _int(counts.get("total")),
                "passed": _int(counts.get("passed")),
                "failed": _int(counts.get("failed")),
                "skipped": _int(counts.get("skipped")),
            },
            "duration_ms": _duration(entry.get("duration_ms")),
            "json_path": entry.get("json_path"),
            "log_path": entry.get("log_path"),
        })
    cases = []
    for entry in fragment.get("cases") or []:
        if not isinstance(entry, dict):
            continue
        cases.append({
            "case": str(entry.get("case") or "unnamed"),
            "suite": str(entry.get("suite") or ""),
            "status": str(entry.get("status") or "FAIL"),
            "error": str(entry.get("error") or ""),
            "group": str(entry.get("group") or ""),
        })
    groups = []
    for entry in fragment.get("groups") or []:
        if not isinstance(entry, dict):
            continue
        groups.append({
            "id": str(entry.get("id") or "g-unknown"),
            "profiles": [str(p) for p in entry.get("profiles") or []],
            "hypothesis": str(entry.get("hypothesis") or ""),
            "recommendation": str(entry.get("recommendation") or ""),
            "unique_failures": _int(entry.get("unique_failures")),
            "class": str(entry.get("class") or "unknown_failure"),
            "confidence": str(entry.get("confidence") or "low"),
            "issue": str(entry.get("issue") or "needs_human"),
            "verification": str(entry.get("verification") or ""),
            "cases": [str(c) for c in entry.get("cases") or []],
        })
    return {
        "profile": pid,
        "status": _status(fragment.get("status"), PROFILE_STATUSES, "failed"),
        "class": str(fragment.get("class") or "unknown_failure"),
        "preflight": _status(fragment.get("preflight"), PREFLIGHT_STATUSES, "not_recorded"),
        "cleanup": _status(fragment.get("cleanup"), CLEANUP_STATUSES, "not_recorded"),
        "duration_ms": _duration(fragment.get("duration_ms")),
        "started_at": fragment.get("started_at"),
        "finished_at": fragment.get("finished_at"),
        "exit_code": fragment.get("exit_code") if isinstance(fragment.get("exit_code"), int) else None,
        "suites": suites,
        "cases": cases,
        "groups": groups,
        "performance": fragment.get("performance") if isinstance(fragment.get("performance"), dict) else None,
        "attribution": fragment.get("attribution") if isinstance(fragment.get("attribution"), dict) else None,
    }


def _profile_blocks(profile, report_only):
    if profile["status"] == "not_run":
        return True
    if report_only:
        return False
    if profile["status"] != "passed":
        return True
    if profile["preflight"] == "failed" or profile["cleanup"] == "failed":
        return True
    if any(suite.get("status") == "failed" for suite in profile.get("suites") or []):
        return True
    if any(str(case.get("status") or "").upper() in ("FAIL", "FAILED")
           for case in profile.get("cases") or []):
        return True
    return False


def aggregate(manifest, fragments, coverage=None):
    errors = validate_manifest(manifest)
    if errors:
        raise ManifestError(errors)
    required = list(manifest["baseline"]["required_profiles"])
    profile_meta = {p["id"]: p for p in manifest["profiles"]}
    by_id = {}
    for fragment in fragments:
        normalized = normalize_profile(fragment)
        if normalized["profile"] in by_id:
            raise ValueError("duplicate profile fragment: %s" % normalized["profile"])
        by_id[normalized["profile"]] = normalized

    missing = [pid for pid in required if pid not in by_id]
    for pid in missing:
        meta = profile_meta[pid]
        by_id[pid] = {
            "profile": pid,
            "status": "not_run",
            "class": "missing_profile",
            "preflight": "not_recorded",
            "cleanup": "not_recorded",
            "duration_ms": None,
            "started_at": None,
            "finished_at": None,
            "exit_code": None,
            "suites": [],
            "cases": [],
            "groups": [],
            "performance": None,
            "attribution": None,
            "_required": meta["required"],
            "_report_only": meta["report_only"],
        }

    profiles = [by_id[pid] for pid in required if pid in by_id]
    for profile in profiles:
        meta = profile_meta[profile["profile"]]
        profile["_required"] = meta["required"]
        profile["_report_only"] = meta["report_only"]

    blocking = []
    for profile in profiles:
        if _profile_blocks(profile, profile["_report_only"]):
            blocking.append(profile["profile"])
        if profile["cleanup"] == "failed":
            blocking.append(profile["profile"])
        if profile["preflight"] == "failed":
            blocking.append(profile["profile"])

    if coverage is not None:
        for gap in coverage.get("blocking_gaps") or []:
            blocking.append("gap:%s" % gap.get("id", "unknown"))
        for source in coverage.get("missing_sources") or []:
            blocking.append("missing:%s:%s" % (source.get("profile"), source.get("path")))
        for item in coverage.get("unmapped_sources") or []:
            blocking.append("unmapped:%s" % item.get("path"))

    # Deduplicate while preserving order.
    seen = set()
    blocking = [item for item in blocking if not (item in seen or seen.add(item))]

    ltp_suites = []
    for profile in profiles:
        if profile["profile"] != "ltp":
            continue
        for suite in profile["suites"]:
            ltp_suites.append({
                "suite": suite["suite"].split(":", 1)[-1],
                "status": suite["status"],
                "passed": suite["counts"]["passed"],
                "failed": suite["counts"]["failed"],
                "skipped": suite["counts"]["skipped"],
                "report_errors": 0,
                "return_code": 0 if suite["status"] == "passed" else 1,
            })
    ltp = {
        "status": "not_run" if not ltp_suites else (
            "completed" if all(s["status"] == "passed" for s in ltp_suites) else "completed_with_failures"
        ),
        "suites": ltp_suites,
    }
    if ltp_suites:
        ltp["stats"] = {
            "passed": sum(s["passed"] for s in ltp_suites),
            "failed": sum(s["failed"] for s in ltp_suites),
            "skipped": sum(s["skipped"] for s in ltp_suites),
            "report_errors": sum(s["report_errors"] for s in ltp_suites),
        }

    perf = None
    for profile in profiles:
        if profile["profile"] == "perf-benchmark" and profile["performance"]:
            perf = profile["performance"]
            break

    cases = []
    groups = []
    for profile in profiles:
        cases.extend(profile["cases"])
        for group in profile["groups"]:
            group = dict(group)
            if profile["profile"] not in group["profiles"]:
                group["profiles"].append(profile["profile"])
            groups.append(group)

    verdict = "NO-GO" if blocking else "GO"
    if not profiles:
        verdict = "NO-GO"
    started = [p["started_at"] for p in profiles if p.get("started_at")]
    finished = [p["finished_at"] for p in profiles if p.get("finished_at")]
    started.sort()
    finished.sort()

    return {
        "schema_version": SCHEMA_VERSION,
        "kind": "curvine-full-chain",
        "started_at": started[0] if started else None,
        "finished_at": finished[-1] if finished else None,
        "verdict": verdict,
        "profiles": [
            {
                "profile": p["profile"],
                "status": p["status"],
                "class": p["class"],
                "preflight": p["preflight"],
                "cleanup": p["cleanup"],
                "duration_ms": p["duration_ms"],
                "report_only": p["_report_only"],
                "suites": p["suites"],
                "cases": p["cases"],
                "groups": p["groups"],
                "performance": p["performance"],
                "attribution": p["attribution"],
            }
            for p in profiles
        ],
        "required_profiles": required,
        "missing_profiles": missing,
        "blocking": blocking,
        "ltp": ltp,
        "performance": perf,
        "cases": cases,
        "groups": groups,
        "coverage": coverage,
    }


def _fragments_from_dir(path):
    base = Path(path)
    fragments = []
    for candidate in sorted(base.glob("*/profile.json")):
        with open(candidate, "r", encoding="utf-8") as handle:
            fragments.append(json.load(handle))
    return fragments


def _dump(data, out):
    text = json.dumps(data, indent=2, sort_keys=False) + "\n"
    if out:
        Path(out).write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--manifest",
        default=str(Path(__file__).resolve().parent.parent / "manifests" / "full-chain-profiles.json"),
    )
    parser.add_argument("--cvtest-root", default=None)
    parser.add_argument("--curvine-root", default=None)
    sub = parser.add_subparsers(dest="command", required=True)

    check = sub.add_parser("check", help="report coverage gaps in the profile manifest")
    check.add_argument("--strict", action="store_true", help="exit 1 when a blocking gap exists")
    check.add_argument("--json", action="store_true")
    check.add_argument("--out")

    plan_cmd = sub.add_parser("plan", help="emit a GitHub Actions matrix")
    plan_cmd.add_argument("--self-hosted-runner", default=os.environ.get("FULL_CHAIN_SELF_HOSTED_RUNNER", "self-hosted"))
    plan_cmd.add_argument("--out")

    agg = sub.add_parser("aggregate", help="merge profile fragments into one full-chain result")
    agg.add_argument("--profiles-dir")
    agg.add_argument("--fragment", action="append", default=[], metavar="ID=PATH")
    agg.add_argument("--out")
    agg.add_argument("--coverage-check", action="store_true", default=True)

    args = parser.parse_args(argv)
    roots = _repo_roots(args.cvtest_root, args.curvine_root)
    try:
        manifest = load_manifest(args.manifest)
    except (OSError, ValueError, ManifestError) as exc:
        print("full-chain: %s" % exc, file=sys.stderr)
        return 2

    if args.command == "check":
        try:
            report = check_manifest(manifest, roots)
        except ManifestError as exc:
            for error in exc.errors:
                print("manifest: %s" % error, file=sys.stderr)
            return 2
        if args.json or args.out:
            _dump(report, args.out)
        else:
            print("required profiles: %s" % ", ".join(report["required_profiles"]))
            print("gaps: %d (blocking %d)" % (len(report["gaps"]), len(report["blocking_gaps"])))
            for gap in report["gaps"]:
                print("- [%s] %s: %s" % (
                    "blocking" if gap.get("blocking") else "warn",
                    gap.get("id", "unknown"),
                    gap.get("reason", ""),
                ))
            for source in report["missing_sources"]:
                print("- [missing] %s: %s" % (source["profile"], source["path"]))
            for item in report["unmapped_sources"]:
                print("- [unmapped] %s (suggested owner: %s)" % (
                    item["path"], item["suggested_owner"] or "unassigned"))
        return 1 if args.strict and (report["blocking_gaps"] or report["missing_sources"]) else 0

    if args.command == "plan":
        try:
            matrix = plan(manifest, args.self_hosted_runner)
        except ManifestError as exc:
            for error in exc.errors:
                print("manifest: %s" % error, file=sys.stderr)
            return 2
        _dump(matrix, args.out)
        return 0

    if args.command == "aggregate":
        fragments = []
        if args.profiles_dir:
            fragments.extend(_fragments_from_dir(args.profiles_dir))
        for item in args.fragment:
            pid, sep, path = item.partition("=")
            if not sep:
                print("fragment must be ID=PATH", file=sys.stderr)
                return 2
            with open(path, "r", encoding="utf-8") as handle:
                fragment = json.load(handle)
            fragment["profile"] = fragment.get("profile") or pid
            fragments.append(fragment)
        try:
            coverage = check_manifest(manifest, roots) if args.coverage_check else None
            result = aggregate(manifest, fragments, coverage)
        except (OSError, ValueError, ManifestError) as exc:
            print("full-chain: %s" % exc, file=sys.stderr)
            return 2
        _dump(result, args.out)
        return 0 if result["verdict"] == "GO" else 1

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
