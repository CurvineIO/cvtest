# Public test report

The split-host lane produces one sanitized Markdown report per night and can
dispatch it to [`CurvineIO/test-reports`](https://github.com/CurvineIO/test-reports).
The public site publishes results only; the private `run.json`, logs, paths and
host details stay on the nightly or control host and never enter the dispatched
payload.

## Pipeline

```
run.json + suite result files        (one run directory per job)
  -> tools/aggregate_runs.py         (merge the night into one document)
  -> tools/render_public_report.py
     -> <night>/public-report.md    (strict public Markdown draft)
     -> <night>/public-report.json  (date, slug, filename, verdict, bytes)
  -> tools/publish_public_report.py  (explicit local dispatch)
     -> repository_dispatch to $TEST_REPORTS_REPO
        -> .github/workflows/ingest-report.yml
           -> content/reports/YYYY-MM-DD-container-lane.md      (channel release)
           -> content/_probe/YYYY-MM-DD-container-lane.md       (channel probe)
              -> existing pages.yml builds and deploys the site
```

`render_public_report.py` accepts a single run directory (`runs ...`), which is
how the lane ran before multi-suite support, or a merged document
(`--aggregate runs/aggregate.json`). Aggregation adds a **Profile summary**
table, replaces the Container lane gate with a Profiles gate, drops the
per-run Deploy table, lists every failed case name once, and turns a profile
that never reached `passed` or `known_failures` into a NO-GO even when its
suites report no new case names. A single-profile night renders the same report
with or without aggregation.

The report is generated as a draft on every run, including failures, and the
nightly driver never publishes it. Publication is an explicit local action:

| Control | Meaning |
| --- | --- |
| `tools/publish_public_report.py` | Validates the report and dispatches it; defaults `--repo CurvineIO/test-reports`, `--kind container-lane`, `--channel release`. `TEST_REPORTS_REPO` and `TEST_REPORTS_CHANNEL` override the defaults; `GH_TOKEN` or `GITHUB_TOKEN` is required; payload limit is 60000 bytes. `--withdraw` dispatches `<event_type>-withdraw` from `--meta` and does not require `--report`. |
| `tools/nightly/publish_night.py` | Marker-guarded wrapper for one mirrored night: `--run <mirror> --mode agent\|fallback`, defaults `--repo CurvineIO/test-reports`, `--channel release`, `--state` under the workstation state directory (`NIGHTLY_STATE`), `--max-age-hours 24` (`NIGHTLY_MAX_AGE_HOURS`). Markers include the destination repo and channel, so changing destination republishes the night once. Resolves the token from `GH_TOKEN`/`GITHUB_TOKEN`, then `gh auth token`, then gh's `hosts.yml`. |
| `.github/workflows/container-nightly.yml` `report-ops` | Manual `workflow_dispatch` with `withdraw: true` and a non-empty `withdraw_date` (`YYYY-MM-DD`); dispatches the container-lane withdrawal to `vars.TEST_REPORTS_REPO` (default `CurvineIO/test-reports`) on `vars.TEST_REPORTS_CHANNEL` (default `release`) with `secrets.TEST_REPORTS_DISPATCH_TOKEN`. |

A classic PAT would need the `repo` scope; a fine-grained token needs
**Contents: read and write** on the destination repository. The receiving
repository commits with its own `GITHUB_TOKEN`; cvtest never gets direct write
access to the public site.

## Cloud nightly draft and local publication

The cloud nightly stops at a validated draft; publication runs on the
workstation, where the repository credential already lives:

1. `tools/nightly/fetch_night.py` mirrors the newest completed night (default:
   started at most 24 hours ago) — top-level JSON/draft files and small job
   evidence only; logs and artifacts stay on the host. Host, remote runs root
   and local mirror root are set through `NIGHTLY_HOST`,
   `NIGHTLY_REMOTE_RUNS` and `NIGHTLY_MIRROR` (or matching flags). It verifies
   `nightly.json.report_rc == 0`, required files and job evidence, rejects
   stale mirrors and unsafe archive members, and writes a `.complete` marker so
   an existing mirror is kept unless `--force` is passed.
2. The attribution agent writes `analysis.json`, runs
   `lanes/attribute_failures.py` on the mirror, re-aggregates, re-renders and
   validates, then calls `tools/nightly/publish_night.py --run <mirror>
   --mode agent`.
3. If no publication marker exists for that night by the configured fallback
   deadline, a separately configured fallback timer runs `fetch_night.py` and
   publishes the unattributed draft with `--mode fallback`.

`publish_night.py` records one marker per night in the directory configured by
`NIGHTLY_STATE` (or `--state`): the fallback never overwrites an attributed
report, while the agent may replace a fallback one and skips its own identical
output. A dry run writes no marker. Dispatch still goes through
`publish_public_report.py`; tokens stay on the workstation and are never copied
to the nightly host. Stale evidence is refused instead of being republished.

## Rollout and withdrawal

Production nightly reports land in `CurvineIO/test-reports` on the `release`
channel. The staging repository (`szbr00/test-reports`, Pages at
`https://szbr00.github.io/test-reports/`) remains available for format
experiments by passing `--repo szbr00/test-reports` and normally
`--channel probe`, so informal reports never reach the published listing. The
`report-ops` workflow uses `vars.TEST_REPORTS_REPO`,
`vars.TEST_REPORTS_CHANNEL` and `secrets.TEST_REPORTS_DISPATCH_TOKEN` for
withdrawals; their defaults are `CurvineIO/test-reports` and `release`.

If a report does land by mistake, `workflow_dispatch` with `withdraw: true` and
a non-empty `withdraw_date` runs the `report-ops` job, which dispatches
`curvine-container-report-withdraw`; the receiving workflow deletes that file
and Pages rebuilds. Direct local withdrawal is
`tools/publish_public_report.py --meta <meta> --withdraw --repo <owner/repo>
--channel <channel>`. This removes the post, not the git history, so anything
un-sanitized must be handled as a history rewrite instead — and the lane never
uploads unsanitized content in the first place. The receiving repository prunes
probe posts after 3 days and release posts after 30.

## Report contract

- Path: `content/reports/YYYY-MM-DD-container-lane.md`
- Date: UTC calendar date of `run.json.started_at`, always rendered as
  `YYYY-MM-DDT00:00:00Z`. This keeps Hugo from treating the post as future
  content when the nightly run starts late in the UTC day.
- Front matter: `title`, `linkTitle`, `date`, `weight: -YYYYMMDD`,
  `tags: [container-lane, daily, go|no-go]`.
- Body H2 order: **Quality conclusion**, **Test results**, **Failures and
  attribution** (only when there are failures or a NO-GO), **Follow-up**, then
  the fixed **Publication note** used by the existing reports.
- No body H1; Hextra renders the front matter title as the page heading.
- Status cells are exactly `PASS` / `FAIL` / `SKIPPED`; no backticks around
  them, so Hextra can render status dots.

Verdict mapping:

| Run state | Verdict |
| --- | --- |
| `passed` | GO |
| `known_failures` (lane exit 0) | GO with known failures |
| `failed`, all failures in the known baseline (legacy v2) | GO with known failures |
| `failed`, at least one new failure | NO-GO |
| `failed`, a failed suite has no usable classification | NO-GO (fail closed) |
| `build_failed`, `deploy_failed`, `aborted` | NO-GO |
| leftover processes or mounts | NO-GO |

A NO-GO report is still a successful render; the lane itself owns the CI exit
code.

## Allowed and forbidden

Allowed:

- GO / NO-GO, profile or suite names, PASS/FAIL, counts, durations
- LTP case counts and return code
- benchmark values, units, baseline values, percentage deltas and row status
- failure **case names** after a strict character filter
- short root-cause sentences (key error, root cause, recommendation, risk) after
  the stricter evidence filter described below
- deploy phase name, status and duration
- `failure_attribution.phase` and `reason` enum values
- cleanup process and mount counts

Forbidden:

- `run_id`, commit, image digest, `package_version`, hostname, OS, kernel, user
- absolute paths, artifact paths, log paths, run directories
- timestamps other than the date-only front matter value
- URLs, IP addresses, secrets, raw error messages that fail the evidence filter
- CJK text, backticks, body H1, raw HTML, tables with mismatched columns

The generator enforces these rules and refuses to write an invalid report. The
receiving workflow validates the payload again before committing.

## LTP detail and performance

When the suite entries carry the optional `counts.real_failed` and
`counts.report_errors`, the LTP block becomes a per-suite table with the same
columns the historical full-chain report used:

`Suite | Status | Passed | Real failed | Skipped | Report errors | Return code`

`real_failed` falls back to `failed` and a missing return code prints `-`. A
suite that runs under more than one profile gets a `-2`, `-3` suffix so every
row stays readable. `Suites remaining` only appears when `run.json` carries the
optional `suites_expected` list; without it the report states what ran and says
nothing about what did not.

The performance block is optional too. `run.performance` holds this run's
measurements and nothing else; the baseline, the deltas and the per-row verdict
come from `config/container-perf-baseline.json` (override with `--baseline`).
That file carries the metadata and FIO baseline values from the Curvine
reference performance baseline together with the reference environment and workload; the
same values are mirrored in `config/full-chain-perf-baseline.json` for the
full-chain report:

- `#### Metadata operations` and `#### FIO read and write` print measured values
  next to the frozen baseline, the percentage delta and the row status.
- Row status is `pass`, `degraded` or `fail`, using the same thresholds as
  `lanes/profiles/perf_runner.py`: throughput at most `-10%` is degraded, at most
  `-20%` fails, and P99 15% or 50% worse than the baseline does the same.
- `gate_mode` decides whether the numbers matter for the release. `report_only`
  prints them and leaves the verdict alone; `blocking` turns a failed row into a
  NO-GO. With no frozen baseline every row reads `unknown`.

Both ends keep an explicit allow list for the unit headers — `Speed GiB/s` and
`Baseline Speed GiB/s` are the only names allowed to carry a slash, parentheses
stay banned everywhere, and the receiving `scripts/validate_report.py` re-checks
the same rule. Any other header with a slash, a parenthesis, a backtick or a link
is rejected on both sides.

### Performance trend charts

The test-reports site exposes a **Performance** page with one chart per
baseline item: 5 metadata operations and 12 FIO combinations (4 modes x 3 block
sizes). Each chart overlays the measured throughput or speed series and the P99
latency series on the frozen baseline lines from the last 30 days of published
container-lane reports. `scripts/build_perf_trends.py` in `test-reports` parses
the existing report tables during each Pages build, writes ignored SVGs under
`static/perf-trends/` plus `data/perf_trends.json`, and never changes a report
body or its validation contract. The site keeps its baseline copy in
`config/perf-baseline.json`; update it together with
`config/container-perf-baseline.json` here. Item names use the exact
`Item` literals from the report tables, and `tests/test_perf_runner.py` pins
that the perf runner and the baseline stay one-to-one.

## Root-cause attribution

The attribution blocks are the last piece of full-chain parity, and every one of
them is driven by evidence the lane writes. With none of it present the report is
byte-for-byte what it was before: no new headings, no extra gate row, and the
reconciliation table keeps its `Case names` column.

What the lane may add to `run.json` (the root-cause groups themselves are
injected by the local agent loop, not by the lane — see
[container-lane.md](container-lane.md), "Failure analysis"):

- `failure_groups[]`: `id` (must start with `g-`), `class`, `layer`, `confidence`,
  `hypothesis`, `recommendation`, `issue` (a bare number such as `1701`, never a
  URL) and `cases[]`.
- `suites[].failed_cases[]`: `case`, optional `suite`, `status`, `error`, `group`.
- `suites[].counts.source_failed`: the log-side failure count, kept apart from the
  harness-reported `failed`.
- `risks[]`: up to eight sentences for the Follow-up section.

With that evidence the report renders `### Failure analysis` with one
`#### <group id>: <n> failed cases (...)` block per root-cause group: class,
layer, confidence, root cause, recommendation, issue, and a table of the cases
assigned to that group (`Case | Baseline | Key error`, or
`Case | Suite | Baseline | Key error` when the group spans suites). Cases are
enumerated by group rather than repeated in separate sections: when groups exist
the report omits `### New failures`, `### Known failures`,
`### Failed case summary` and `### Common root-cause groups`, and any case
without a group link renders under `### Unattributed failures`. With no groups
the report keeps the `New failures` / `Known failures` lists and the failed-case
summary fallback. The report also renders `- Related issue: **<n>**` under
`### Defects and fixes`, the `risks[]` bullets, and a `Failure attribution` row
in Quality gates. That row reports attribution quality only; it never turns a GO
into a NO-GO. A case that names a group no `failure_groups` entry declares loses
the reference: it reads as unattributed and the gate row goes FAIL.

Free text is the only place the public report quotes the lane, so it passes a
stricter filter than the rest of the document — 80 characters for a key error or a
group sentence, 160 for a risk, the character whitelist `[A-Za-z0-9 .,:()_/-]`, and
no absolute or home path, URL, IPv4 address, `sha256:` prefix or 7+ character hex
blob that could be a commit. Text that fails is dropped and the cell prints `-`;
nothing is escaped or published half redacted.

When any suite reports `source_failed`, the reconciliation table swaps its
`Case names` column for the legacy `Source failures` column and the delta becomes
reported minus source.

## Local checks

Render from a real or fixture run directory:

```bash
python3 tools/render_public_report.py /path/to/runs \
  --out /tmp/public-report.md \
  --meta /tmp/public-report.json
```

Merge every profile of a multi-suite night and render one report:

```bash
python3 tools/aggregate_runs.py /path/to/runs --out /tmp/aggregate.json
python3 tools/render_public_report.py --aggregate /tmp/aggregate.json \
  --out /tmp/public-report.md \
  --meta /tmp/public-report.json
```

Validate an existing report:

```bash
python3 tools/render_public_report.py --validate /tmp/public-report.md
```

Exercise the dispatch payload without network access:

```bash
python3 tools/publish_public_report.py \
  --report /tmp/public-report.md \
  --meta /tmp/public-report.json \
  --channel probe \
  --dry-run
```

Ask the destination repository to delete a report it already accepted:

```bash
python3 tools/publish_public_report.py \
  --meta /tmp/public-report.json --withdraw \
  --repo szbr00/test-reports --channel probe
```

## Full-chain reports

The historical full-chain pipeline uses the same delivery path with a different
kind. Its GitHub workflow is retired, but the renderer
`tools/render_full_chain_report.py` and publisher remain for report
compatibility and manual dispatch. Pass `--kind full-chain` to the publisher so
it dispatches `curvine-full-chain-report` with slug `full-chain`. The
destination validator accepts that slug with its own title, tags and section
list, and still allows the performance table header `SPEED GiB/s`.
See `docs/full-chain-expansion.md` for the historical matrix and rollout.

## Receiving workflow

`CurvineIO/test-reports` (and the staging fork) owns
`.github/workflows/ingest-report.yml`. It:

1. accepts `repository_dispatch` types `curvine-container-report`,
   `curvine-container-report-withdraw`, `curvine-full-chain-report` and
   `curvine-full-chain-report-withdraw`;
2. validates `date`, `slug`, `channel`, size, front matter, tables and redaction
   rules;
3. writes `content/reports/YYYY-MM-DD-container-lane.md` for the `release`
   channel, or `content/_probe/YYYY-MM-DD-container-lane.md` for `probe`
   (overwriting the same day on rerun);
4. commits and pushes with its own token; a push made with `GITHUB_TOKEN` does
   not emit a push event, so the workflow then runs `gh workflow run pages.yml`
   (`workflow_dispatch` is exempt from that restriction) to rebuild the site.

Posts older than 30 days are pruned by the site's existing deploy workflow;
probe posts are pruned after 3 days.

## First rollout

1. Merge the generator and workflow steps with publishing disabled (no
   credential configured in cvtest).
2. Run one split lane or nightly and inspect `public-report.md` next to the
   night evidence; keep it local.
3. Add the receiving workflow to the staging fork and run its validator locally
   against the generated draft.
4. Dispatch to staging on the `probe` channel
   (`publish_public_report.py --repo szbr00/test-reports --channel probe`, or
   `publish_night.py --repo szbr00/test-reports --channel probe`); confirm a
   probe post is committed under `content/_probe` but never rendered.
5. After the Hugo build succeeds, dispatch the production report to
   `CurvineIO/test-reports` with `--channel release`, then verify the published
   URL returns 200 and that the prune steps remove only their own retention
   window. For manual withdrawal through the workflow, set
   `vars.TEST_REPORTS_REPO`, `vars.TEST_REPORTS_CHANNEL` and
   `secrets.TEST_REPORTS_DISPATCH_TOKEN`.
