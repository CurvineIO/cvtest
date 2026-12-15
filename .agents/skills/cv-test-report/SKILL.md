---
name: cv-test-report
description: Turn cvtest lane evidence into one sanitized, English-only public report and dispatch it to the test-reports site through the repository_dispatch tools. Use when the user asks to publish test results, prepare a nightly report, validate a report draft, or withdraw a mistaken report.
---

# cv-test-report

Public reports express **test results only**, in English. They must not identify
the environment. The pipeline is fixed:

```
run dirs -> aggregate_runs.py -> render_public_report.py -> publish_public_report.py
```

For the scheduled cloud nightly, use the wrappers around that pipeline:

- `python3 tools/nightly/fetch_night.py` mirrors the newest completed night
  (24h freshness, evidence and draft only) and prints its directory.
- `python3 tools/nightly/publish_night.py --run <mirror> --mode agent` after
  attribution; `--mode fallback` publishes the unattributed draft at the
  deadline. A marker under `/data/cvtest-nightly-state` makes each mode
  idempotent and lets an attributed report replace a fallback one.

Never hand-write a post into `CurvineIO/test-reports`, never `git push` there, and
never attach raw logs, run.json or screenshots.

## 1. Aggregate (multi-profile nights only)

```bash
python3 tools/aggregate_runs.py /data/cvtest-runs/<night>/jobs --out /tmp/aggregate.json
```

A phase-2 lane night is one runs root with `jobs/<job>/<run>/run.json`, so point
the aggregator at `<night>/jobs`; the nightly driver does the same. One run
directory needs no aggregation; pass it directly in step 2.

## 2. Render (sanitize)

```bash
python3 tools/render_public_report.py --aggregate /tmp/aggregate.json \
  --out /tmp/report.md \
  --meta /tmp/report-meta.json
```

Without aggregation, pass one run directory positionally instead of
`--aggregate`.

- Exit 0 means a valid report was produced; a NO-GO report is still a valid,
  successful render.
- Exit 2 means invalid input or a policy violation. Fix the source, never the
  rendered Markdown.
- `--baseline` defaults to the frozen perf baseline; override only with a
  reviewed baseline file.
- Validate an existing draft with `--validate /tmp/report.md` before publishing.

## 3. Publish (dispatch only)

```bash
python3 tools/publish_public_report.py \
  --report /tmp/report.md --meta /tmp/report-meta.json \
  --kind container-lane --channel probe
```

- `--kind container-lane` for lane nights; `--kind full-chain` only for the
  separate full-chain pipeline.
- Use `--channel probe` first for a new format or a questionable night; probe
  lands under `content/_probe` and Hugo never renders it.
- `--dry-run` prints the dispatch payload without sending.
- `--withdraw` asks the receiver to delete a report dispatched by mistake; it
  needs the same meta file.
- Credentials for dispatch are configured outside this repo. Never put tokens in
  the report, meta, commit messages or chat.

## Attribution (agent mode)

The renderer projects `analysis.json` verbatim, so the analysis quality is the
report quality. Build the groups from per-case evidence, never from the suite
name:

- Read the suite's own baseline before writing a group: LTP
  `suites/ltp/known-failures/<suite>.txt`, xfstests
  `suites/xfstests/known-failures.txt`, nextest `config/known-failures.txt`
  and `config/nextest-skips.txt`.
- One group per root cause. Cases with different signatures stay in different
  groups even when they share a suite; never merge them just to make the
  attribution count complete.
- `class` and `layer` follow the baseline's own wording. Entries the baseline
  calls product-visible differences are `pre_existing_failure` with
  `layer: product`, never `environment` or `harness`.
- `hypothesis` and `recommendation` are at most 80 ASCII characters, so depth
  comes from splitting groups, not longer prose.
- After injecting, confirm every failed record got a group before rendering.

```bash
python3 lanes/attribute_failures.py <night>/jobs --groups-file analysis.json
python3 tools/aggregate_runs.py <night>/jobs --out <night>/aggregate.json
python3 tools/render_public_report.py --aggregate <night>/aggregate.json \
  --out <night>/public-report.md --meta <night>/public-report.json
```

## Hard-stop content policy

If any of these appear in the rendered output, do not publish:

- local paths, repository checkout paths, artifact URLs, run ids, job ids
- hostnames, IPs, ports, cluster or instance names, account names
- commit SHAs, image digests, timestamps precise enough to fingerprint a run
- secrets, tokens, environment variable names or values
- CJK or any non-English prose
- backticks, raw HTML, a body-level H1, links or images
- raw tool output, stack traces, or per-case logs

The report may contain: module/suite names, pass/fail/skip counts, success rates,
known-failure classification, perf deltas against the frozen baseline, and a
results-only verdict.

## Verify before dispatch

1. `render --validate` exits 0.
2. Read the whole Markdown once: every sentence is a result, none describes the
   environment.
3. The meta file is the one produced by the same render invocation.
4. For a release-channel dispatch, confirm the user explicitly asked for it.

## Pitfalls

- Aggregating multiple profiles and rendering one directory produces a report
  that silently drops profiles; use `--aggregate` for multi-profile nights.
- A NO-GO verdict is not a tool failure. Publish it as-is; do not soften it.
- Regenerating meta separately from the report breaks the pairing and the
  receiving repository rejects the dispatch.
- Never write the report into this repository; the receiving repository owns the
  write permission.
