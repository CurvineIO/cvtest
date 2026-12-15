#!/usr/bin/env python3
"""Attribute failed cases to root-cause groups before the report is rendered.

The old full-chain report explained every failure: class, layer, confidence,
root cause, recommendation and issue. The lane only knows which cases failed,
so this step turns a candidate analysis into validated failure_groups in
run.json: it reads the failed-case records (plus the nextest summary, baseline
and per-test logs when run.json predates them), drops what it cannot vouch for,
and lets unclaimed cases keep the lane's own groups. Status, counts and
attribution are never changed.

The analysis arrives from a local agent session through --groups-file, which is
the route this fork uses. The other caller posts redacted evidence to an
OpenAI-compatible endpoint a deployment has to name itself: without
ATTRIBUTION_BASE_URL there is no target, so nothing leaves the machine.

Either way a failure is a no-op: run.json is left alone and the exit code stays
0, since the report is still publishable with the lane's own groups.

Usage:
  attribute_failures.py RUNS_DIR
  attribute_failures.py --run-json RUN_DIR/run.json
  attribute_failures.py RUNS_DIR --groups-file analysis.json
"""

import argparse
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request

LANES_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(LANES_DIR)
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)
if LANES_DIR not in sys.path:
    sys.path.insert(0, LANES_DIR)

from cvdeploy import evidence  # noqa: E402
from lane_common import find_run_json  # noqa: E402

MAX_RECORDS = 200
MAX_GROUP_CASES = 200
MAX_GROUPS = 40
MAX_TEXT = 80
MAX_LOG_BYTES = 8192
# xfstests names cases "<group>/<number>"; the leading alphanumeric keeps the
# value relative, and the renderer's whitelist already accepts the slash.
CASE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,199}$")
GROUP_ID_RE = re.compile(r"^g-[a-z0-9][a-z0-9._-]{0,60}$")
ISSUE_NUMBER_RE = re.compile(r"#(\d{2,})")
CLASSES = (
    "pre_existing_failure",
    "product_failure",
    "harness_failure",
    "unknown_failure",
)
LAYERS = ("build", "product", "config", "environment", "harness")
CONFIDENCES = ("low", "medium", "high")
CLASS_ALIASES = {
    "preexistingfailure": "pre_existing_failure",
    "pre-existing-failure": "pre_existing_failure",
    "productfailure": "product_failure",
    "harnessfailure": "harness_failure",
    "unknownfailure": "unknown_failure",
    "newfailure": "product_failure",
}
LAYER_ALIASES = {
    "test": "product",
    "tests": "product",
    "code": "product",
    "infra": "harness",
    "testharness": "harness",
    "setup": "config",
}
PROMPT = """You attribute failures from a Curvine nightly test lane.
Return JSON only, shaped as {\"groups\": [...]}. Each group:
- id: lowercase slug starting with g-, at most 62 characters
- class: one of pre_existing_failure, product_failure, harness_failure, unknown_failure
- layer: one of build, product, config, environment, harness
- confidence: low, medium or high
- hypothesis: root cause in at most 80 ASCII characters
- recommendation: next action in at most 80 ASCII characters
- issue: an integer id from allowed_issues, or needs_human
- cases: exact case names from the input that share this root cause

Rules:
- A record may carry context lines: error is the rule's first pick and
  context lists the other candidate lines from the same log. Use them to
  judge the root cause instead of trusting error alone.
- Group by root cause, not by suite. Cases in the known baseline are
  pre_existing_failure; a failure absent from the baseline is product_failure
  unless the evidence points at harness, config or environment.
- Let the suite's baseline notes decide the layer: an entry the notes call a
  product-visible difference is layer product, never environment or harness.
- confidence is high only when the log line states the cause directly.
- Never invent cases, paths, hosts, URLs or issue ids. Every input case must
  belong to exactly one group.
- Use only ASCII letters, digits, spaces and .,:()_/- in text fields.
"""


def _load(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2)
        handle.write("\n")
    os.replace(tmp, path)


def _read_text(path, limit=MAX_LOG_BYTES):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            return handle.read(limit)
    except OSError:
        return ""


def _inside(base, rel):
    if not isinstance(rel, str) or not rel or os.path.isabs(rel):
        return None
    path = os.path.realpath(os.path.join(base, rel))
    root = os.path.realpath(base)
    if path != root and not path.startswith(root + os.sep):
        return None
    return path


def case_key(case):
    return "::".join(
        [str(case.get("package") or ""), str(case.get("test_file") or ""),
         str(case.get("test_case") or "")]
    )


def _summary_cases(suite_dir):
    summary = _load(os.path.join(suite_dir, "test_summary.json"))
    index = {}
    for case in summary.get("test_cases") or []:
        if not isinstance(case, dict):
            continue
        if str(case.get("status") or "").upper() not in ("FAILED", "FAIL"):
            continue
        name = case_key(case)
        if CASE_RE.match(name):
            index[name] = case
    return index


def _baseline(repo_root):
    path = os.path.join(repo_root, "config", "known-failures.txt")
    names = set()
    for line in _read_text(path, 1024 * 1024).splitlines():
        line = line.strip()
        if line and not line.startswith("#") and line.count("::") >= 2:
            names.add(line)
    return names


def _classification(suite_dir, baseline, summary_cases):
    data = _load(os.path.join(suite_dir, "known_failures.json"))
    known = {str(name) for name in data.get("known_cases") or []}
    new = {str(name) for name in data.get("new_cases") or []}
    if not known and not new and summary_cases:
        known = set(summary_cases) & baseline
        new = set(summary_cases) - known
    return known, new


def _case_error(suite_dir, case):
    error = evidence.key_error(case.get("error") or "")
    if error:
        return error
    path = _inside(suite_dir, case.get("log"))
    if path:
        return evidence.key_error(_read_text(path))
    return ""


def _case_context(suite_dir, name):
    """Alternate failure lines the rule skipped, from error_candidates.json.

    The lane writes one sanitized sentence into run.json; the suite directory
    keeps the ranked candidates so this step can hand the agent the lines the
    rule dropped. Values are re-checked here because the file may predate the
    current whitelist.
    """
    data = _load(os.path.join(suite_dir, "error_candidates.json"))
    entry = (data.get("cases") or {}).get(str(name))
    if not isinstance(entry, dict):
        return []
    lines = []
    for raw in entry.get("context") or []:
        text = evidence.safe_text(raw, MAX_TEXT)
        if text and text not in lines:
            lines.append(text)
    return lines[:evidence.MAX_CONTEXT]


def _suite_dir(run_dir, entry):
    rel = entry.get("json_path")
    if isinstance(rel, str) and rel:
        return os.path.dirname(rel if os.path.isabs(rel) else os.path.join(run_dir, rel))
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", str(entry.get("suite") or "suite"))
    return os.path.join(run_dir, "suites", name)


def _record(suite, name, status, error, group, context=None):
    record = {
        "suite": suite,
        "case": name,
        "classification": status,
        "error": evidence.safe_text(error, MAX_TEXT),
        "old_group": group,
    }
    if context:
        record["context"] = context
    return record


def build_records(run, run_dir, baseline=None):
    """Return the failed-case records the model may see."""
    baseline = _baseline(REPO_ROOT) if baseline is None else set(baseline)
    records = []
    seen = set()
    for entry in run.get("suites") or []:
        if not isinstance(entry, dict):
            continue
        suite = str(entry.get("suite") or "")
        suite_dir = _suite_dir(run_dir, entry)
        summary_cases = _summary_cases(suite_dir)
        known, new = _classification(suite_dir, baseline, summary_cases)

        def add(name, status, error, group):
            key = (suite, name)
            if key in seen or not CASE_RE.match(name):
                return
            seen.add(key)
            if len(records) < MAX_RECORDS:
                records.append(_record(suite, name, status, error, group,
                                       _case_context(suite_dir, name)))

        for case in entry.get("failed_cases") or []:
            if not isinstance(case, dict):
                continue
            name = str(case.get("case") or "")
            if name in known:
                status = "known"
            elif name in new:
                status = "new"
            else:
                status = "unknown"
            error = _case_error(suite_dir, case)
            if not error:
                error = _case_error(suite_dir, summary_cases.get(name) or {})
            add(name, status, error, str(case.get("group") or ""))

        for name in sorted(known | new):
            status = "known" if name in known else "new"
            add(name, status, _case_error(suite_dir, summary_cases.get(name) or {}), "")

        if not entry.get("failed_cases"):
            data = _load(os.path.join(suite_dir, "result.json"))
            for case in data.get("test_cases") or []:
                if not isinstance(case, dict):
                    continue
                if str(case.get("status") or "").upper() not in ("FAILED", "FAIL"):
                    continue
                name = str(case.get("name") or case.get("case") or "")
                if baseline:
                    status = "known" if name in baseline else "new"
                else:
                    status = "unknown"
                add(name, status, _case_error(suite_dir, case), "")
    return records


def _prompt(records, known, new, allowed_issues):
    payload = {
        "known_count": known,
        "new_count": new,
        "allowed_issues": sorted(allowed_issues),
        "failed_cases": records,
    }
    return PROMPT + "\nEvidence:\n" + json.dumps(payload, indent=1, sort_keys=True)


def _call_model(prompt, env):
    """Ask an explicitly configured endpoint; this fork ships no endpoint."""
    api_key = (env.get("ATTRIBUTION_API_KEY") or env.get("GH_TOKEN")
               or env.get("GITHUB_TOKEN"))
    base_url = env.get("ATTRIBUTION_BASE_URL")
    model = env.get("ATTRIBUTION_MODEL")
    if not base_url or not model:
        raise RuntimeError("no endpoint configured (ATTRIBUTION_BASE_URL and ATTRIBUTION_MODEL)")
    if not api_key:
        raise RuntimeError("no credential (ATTRIBUTION_API_KEY or GH_TOKEN)")
    body = json.dumps({
        "model": model,
        "temperature": 0,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": "You are a test-failure analyst. Reply with JSON only."},
            {"role": "user", "content": prompt},
        ],
    }).encode("utf-8")
    request = urllib.request.Request(
        base_url.rstrip("/") + "/chat/completions",
        data=body,
        headers={
            "Authorization": "Bearer " + api_key,
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            payload = json.loads(response.read().decode("utf-8"))
        content = payload["choices"][0]["message"]["content"]
        if not isinstance(content, str):
            raise ValueError("model reply has no text content")
        return content
    except urllib.error.HTTPError as exc:
        raise RuntimeError("model endpoint returned HTTP %s" % exc.code)


def parse_reply(text):
    """Return the group list from a model reply, or an empty list."""
    text = str(text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```[A-Za-z]*\s*|\s*```$", "", text)
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return []
    try:
        data = json.loads(text[start:end + 1])
    except ValueError:
        return []
    groups = data.get("groups") if isinstance(data, dict) else None
    return groups if isinstance(groups, list) else []


def _alias(value, table, allowed, default):
    text = re.sub(r"[^a-z]", "", str(value or "").lower())
    if text in table:
        return table[text]
    for option in allowed:
        if text == option.replace("_", ""):
            return option
    return default


def _model_text(value):
    """Model free text, or empty when it still looks like a path."""
    text = evidence.safe_text(value, MAX_TEXT)
    return "" if "/" in text else text


def _issue(value, allowed):
    text = re.sub(r"\s+", "_", str(value or "").strip().lower())
    if text in ("needs_human", "needs-human"):
        return "needs_human"
    digits = "".join(char for char in text if char.isdigit())
    return digits if digits in allowed else "needs_human"


def _unique_id(base, used):
    base = str(base or "")
    if not GROUP_ID_RE.match(base):
        slug = evidence.slug(base)
        base = (slug if slug.startswith("g-") else "g-" + slug)[:62].rstrip("-._")
    if not GROUP_ID_RE.match(base):
        base = "g-failure"
    candidate = base
    suffix = 2
    while candidate in used:
        tail = "-%d" % suffix
        candidate = base[:62 - len(tail)].rstrip("-._") + tail
        suffix += 1
    used.add(candidate)
    return candidate


def _clean_cases(raw, by_name, used):
    keys = []
    for ref in raw if isinstance(raw, list) else []:
        if isinstance(ref, dict):
            name, suite = ref.get("case") or ref.get("name"), ref.get("suite")
        else:
            name, suite = ref, None
        name = str(name or "")
        matches = by_name.get(name) or []
        if suite:
            matches = [key for key in matches if key[0] == str(suite)]
        for key in matches:
            if key not in used:
                used.add(key)
                keys.append(key)
    return keys


def _model_groups(raw_groups, records, allowed_issues):
    keys = [(record["suite"], record["case"]) for record in records]
    by_name = {}
    for key in keys:
        by_name.setdefault(key[1], []).append(key)
    used_cases, used_ids = set(), set()
    groups = []
    for raw in raw_groups:
        if not isinstance(raw, dict):
            continue
        cases = _clean_cases(raw.get("cases"), by_name, used_cases)
        if not cases:
            continue
        hypothesis = _model_text(
            raw.get("hypothesis") or raw.get("root_cause") or "")
        if not hypothesis:
            continue
        recommendation = _model_text(raw.get("recommendation") or "") \
            or "inspect the failed case log and rerun the suite"
        group_id = raw.get("id") or raw.get("group") or ""
        if not GROUP_ID_RE.match(str(group_id)):
            group_id = ""
        group_id = _unique_id(str(group_id) or hypothesis, used_ids)
        names = []
        for _, case in cases:
            if case not in names:
                names.append(case)
        groups.append({
            "id": group_id,
            "class": _alias(raw.get("class") or raw.get("failure_class"),
                            CLASS_ALIASES, CLASSES, "unknown_failure"),
            "layer": _alias(raw.get("layer") or raw.get("failure_layer"),
                            LAYER_ALIASES, LAYERS, "product"),
            "confidence": _alias(raw.get("confidence"), {}, CONFIDENCES, "low"),
            "hypothesis": hypothesis,
            "recommendation": recommendation,
            "issue": _issue(raw.get("issue"), allowed_issues),
            "cases": names[:MAX_GROUP_CASES],
        })
    assigned = {}
    for group in groups:
        for case in group["cases"]:
            for key in by_name.get(case, []):
                if key in used_cases and key not in assigned:
                    assigned[key] = group["id"]
    return groups, assigned


def _existing_groups(run):
    groups = {}
    for group in run.get("failure_groups") or []:
        if isinstance(group, dict) and GROUP_ID_RE.match(str(group.get("id") or "")):
            groups[group["id"]] = group
    return groups


def _fallback_groups(records, assigned, run, allowed_issues):
    existing = _existing_groups(run)
    taken = set(assigned.values())
    groups, used_ids = [], {group["id"] for group in existing.values()} | taken
    by_old = {}
    for record in records:
        key = (record["suite"], record["case"])
        if key in assigned:
            continue
        old = record.get("old_group")
        if old in existing:
            by_old.setdefault(old, []).append(record)
    for old, members in by_old.items():
        source = existing[old]
        group_id = old
        if old in taken:
            group_id = _unique_id(old + "-untriaged", used_ids)
        else:
            used_ids.add(old)
        group = {
            "id": group_id,
            "class": _alias(source.get("class"), CLASS_ALIASES, CLASSES, "unknown_failure"),
            "layer": _alias(source.get("layer"), LAYER_ALIASES, LAYERS, "product"),
            "confidence": _alias(source.get("confidence"), {}, CONFIDENCES, "low"),
            "hypothesis": _model_text(source.get("hypothesis"))
            or "failures are not attributed yet",
            "recommendation": _model_text(source.get("recommendation"))
            or "inspect the failed case log and rerun the suite",
            "issue": _issue(source.get("issue"), allowed_issues),
            "cases": [],
        }
        for record in members:
            if len(group["cases"]) < MAX_GROUP_CASES:
                group["cases"].append(record["case"])
                assigned[(record["suite"], record["case"])] = group_id
        groups.append(group)
    by_suite = {}
    for record in records:
        key = (record["suite"], record["case"])
        if key not in assigned:
            by_suite.setdefault(record["suite"], []).append(record)
    for suite, members in by_suite.items():
        group_id = _unique_id(suite + "-unattributed", used_ids)
        group = {
            "id": group_id,
            "class": "unknown_failure",
            "layer": "product",
            "confidence": "low",
            "hypothesis": _model_text(
                "%s failures are not attributed yet" % (suite or "suite"))
            or "failures are not attributed yet",
            "recommendation": "inspect the failed case log and rerun the suite",
            "issue": "needs_human",
            "cases": [],
        }
        for record in members[:MAX_GROUP_CASES]:
            group["cases"].append(record["case"])
            assigned[(record["suite"], record["case"])] = group_id
        groups.append(group)
    return groups


def _cap_groups(groups, assigned):
    if len(groups) <= MAX_GROUPS:
        return groups
    kept, rest = groups[:MAX_GROUPS - 1], groups[MAX_GROUPS - 1:]
    dropped = {group["id"] for group in rest}
    cases = []
    for group in rest:
        cases.extend(group.get("cases") or [])
    group_id = _unique_id("g-unattributed", {group["id"] for group in kept})
    for key, value in assigned.items():
        if value in dropped:
            assigned[key] = group_id
    kept.append({
        "id": group_id,
        "class": "unknown_failure",
        "layer": "product",
        "confidence": "low",
        "hypothesis": "remaining failures are not attributed yet",
        "recommendation": "inspect the failed case logs and rerun the suite",
        "issue": "needs_human",
        "cases": cases[:MAX_GROUP_CASES],
    })
    return kept


def apply_groups(run, records, raw_groups, allowed_issues):
    """Validate the reply, fill gaps and write groups into run.json."""
    groups, assigned = _model_groups(raw_groups, records, allowed_issues)
    groups += _fallback_groups(records, assigned, run, allowed_issues)
    groups = _cap_groups(groups, assigned)
    by_key = {(record["suite"], record["case"]): record for record in records}
    known_ids = {group["id"] for group in groups}
    for entry in run.get("suites") or []:
        if not isinstance(entry, dict):
            continue
        suite = str(entry.get("suite") or "")
        for case in entry.get("failed_cases") or []:
            if not isinstance(case, dict):
                continue
            key = (suite, str(case.get("case") or ""))
            if key in by_key and assigned.get(key) in known_ids:
                case["group"] = assigned[key]
    run["failure_groups"] = groups
    return {"records": len(records), "groups": len(groups)}


def _allowed_issues(repo_root):
    allowed = set(ISSUE_NUMBER_RE.findall(_read_text(
        os.path.join(repo_root, "config", "known-failures.txt"), 1024 * 1024)))
    repo = os.environ.get("REPO_DIR") or os.path.join(repo_root, "curvine")
    try:
        subjects = subprocess.run(
            ["git", "-C", repo, "log", "-n", "300", "--format=%s"],
            check=False, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        subjects = None
    if subjects and subjects.returncode == 0:
        allowed.update(ISSUE_NUMBER_RE.findall(subjects.stdout))
    return {number for number in allowed if 0 < len(number) <= 32}


def _read_groups(path):
    """Groups from a local analysis file, rejecting anything unusable."""
    try:
        with open(path, "r", encoding="utf-8") as handle:
            text = handle.read()
    except OSError as exc:
        raise RuntimeError("cannot read %s: %s" % (path, exc))
    if not parse_reply(text):
        raise RuntimeError("%s has no usable \"groups\" list" % path)
    return text


def _static_caller(path):
    """A caller that replays a local file instead of reaching an endpoint.

    One file may hold every group of the night: groups whose cases are absent
    from a given run are dropped by the same validation a model reply gets.
    """
    def caller(prompt, env):
        return _read_groups(path)
    return caller


def attribute_run(run_json, env=None, caller=None):
    """Attribute one run.json; returns stats or None when nothing changed."""
    env = os.environ if env is None else env
    run = _load(run_json)
    if not run:
        return None
    run_dir = os.path.dirname(os.path.abspath(run_json))
    records = build_records(run, run_dir)
    if not records:
        return {"records": 0, "groups": len(run.get("failure_groups") or [])}
    allowed = _allowed_issues(REPO_ROOT)
    known = sum(1 for record in records if record["classification"] == "known")
    new = sum(1 for record in records if record["classification"] == "new")
    prompt = _prompt(records, known, new, allowed)
    try:
        reply = (caller or _call_model)(prompt, env)
    except RuntimeError as exc:
        print("attribution: skipped: %s" % exc, file=sys.stderr)
        return None
    except Exception as exc:  # noqa: BLE001 - optional step must not fail the lane
        print("attribution: skipped: %s" % exc, file=sys.stderr)
        return None
    raw_groups = parse_reply(reply)
    if not raw_groups:
        print("attribution: model reply had no usable groups", file=sys.stderr)
        return None
    stats = apply_groups(run, records, raw_groups, allowed)
    _write(run_json, run)
    print("attribution: %(records)d cases in %(groups)d groups" % stats)
    return stats


def discover_runs(runs_dir):
    """One run.json per profile directory under runs_dir, nested or not."""
    try:
        names = sorted(os.listdir(runs_dir))
    except OSError as exc:
        print("attribution: %s" % exc, file=sys.stderr)
        return None
    paths = []
    for name in names:
        found = find_run_json(os.path.join(runs_dir, name))
        if found and found not in paths:
            paths.append(found)
    return paths


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runs_dir", nargs="?")
    parser.add_argument("--run-json", action="append", default=[])
    parser.add_argument("--groups-file", help=(
        'Apply the local {"groups": [...]} analysis instead of calling a model '
        "endpoint; use it when the attribution comes from an agent session."))
    args = parser.parse_args(argv)
    paths = list(args.run_json)
    if args.runs_dir:
        found = discover_runs(args.runs_dir)
        if found is None:
            return 1
        paths += found
    if not paths:
        print("attribution: no run.json found", file=sys.stderr)
        return 1
    caller = _static_caller(args.groups_file) if args.groups_file else None
    status = 0
    for path in paths:
        try:
            attribute_run(path, caller=caller)
        except Exception as exc:  # noqa: BLE001 - never fail the lane
            print("attribution: %s: %s" % (path, exc), file=sys.stderr)
            status = 0
    return status


if __name__ == "__main__":
    sys.exit(main())
