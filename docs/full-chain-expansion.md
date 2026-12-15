# Full-chain profile matrix

The historical full-chain matrix defined the scope of the Curvine daily
reports across seven profiles. Its single-container workflow
(`.github/workflows/full-chain-nightly.yml`) and all-role profile execution
are retired; the split-host orchestrator is the supported execution path.
`manifests/full-chain-profiles.json`, the profile scripts and the full-chain
reporting tools remain for historical reference and report compatibility.

## Why a matrix

The retired full-chain lane ran one privileged container with one `run.json`.
The seven profiles had different build, privilege and runner needs, so each
profile ran as an independent job:

- a failure in one profile does not cancel the others (`fail-fast: false`);
- hosted and self-hosted runners are chosen per profile;
- each job uploads a normalized `profile.json` fragment;
- aggregation decides the GO/NO-GO verdict from all fragments.

## Profiles

| Profile | Runner | Timeout | Purpose |
| --- | --- | --- | --- |
| fast | hosted ubuntu-24.04 | 60m | Retired single-container source suite and POSIX smoke gate |
| integration | hosted ubuntu-24.04 | 60m | Multi-process server paths: follower reads, journal rebuild, replication |
| daily | self-hosted | 90m | unit tests, coverage, FIO, FUSE through the regression portal scripts |
| fuse | self-hosted | 45m | FUSE functional suite plus concurrent mixed I/O |
| ltp | self-hosted | 120m | Seven-suite LTP campaign |
| csi | hosted ubuntu-24.04 | 30m | CSI driver gofmt check and `go test ./pkg/csi/...` |
| perf-benchmark | self-hosted | 60m | Metadata and FIO performance, report only |

The single-container full-chain workflow and all-role profile execution are
retired; future test modules must use the split-host orchestrator with the
baseline server/client topology. The `fast` profile is retired because it
invoked the removed single-container entrypoint; the remaining profile scripts
require explicit client topology if invoked directly.

## Commands

```bash
# Coverage check (blocking gaps exit non-zero with --strict)
CURVINE_DIR=/path/to/curvine python3 tools/full_chain.py check --json

# Build the CI matrix and split hosted vs self-hosted jobs
python3 tools/full_chain.py plan --self-hosted-runner my-runner --out runs/matrix.json

# Aggregate fragments into one verdict (exit 1 = NO-GO, 2 = invalid input)
python3 tools/full_chain.py aggregate --profiles-dir runs/profiles --out runs/full-chain.json

# Render and validate the public report
python3 tools/render_full_chain_report.py runs/full-chain.json \
  --baseline config/full-chain-perf-baseline.json \
  --out runs/full-chain-report.md --meta runs/full-chain-report-meta.json

# Dispatch to test-reports (release channel writes the public listing)
python3 tools/publish_public_report.py --kind full-chain \
  --report runs/full-chain-report.md --meta runs/full-chain-report-meta.json
```

`aggregate` blocks on any missing required profile, any failed profile that is
not `report_only`, failed suites or cases, preflight/cleanup failures, blocking
coverage gaps, and unmapped or missing sources. Performance is report only.

## Manifest contract

`manifests/full-chain-profiles.json` is the only source of truth. Each profile
declares its runner kind, timeout, executor entrypoint, content list and the
source paths it covers. `check` compares the manifest against the checked-out
cvtest and curvine trees:

- every `sources` glob must match at least one file;
- every file under a `coverage_roots` path must be mapped by some profile;
- every listed LTP suite must be a curated file, a builtin suite, or an
  explicit external suite;
- `known_gaps` records accepted gaps with an owner and a next action.

Unmapped sources and missing sources are reported; blocking gaps make
`check --strict` fail.

## LTP suite provenance

The historical `fs-jfs` and `syscalls-jfs` suites are the JuiceFS POSIX
compatibility suites, not LTP upstream suites (LTP has never shipped a runtest
file with either name). JuiceFS derives them from the stock `fs` and `syscalls`
runtest files by deleting pressure tests, non-filesystem cases, and cases that
cannot run on a user-space filesystem. The exclusion lists are published in
`juicedata/juicefs` under `.github/workflows/bash/rm_fs` and `rm_syscalls` and
are still maintained upstream.

This repository vendors those lists at `suites/ltp/exclusions/` (pinned to
JuiceFS commit `ef45207`) and regenerates the suites against the LTP version in
the tests image:

```bash
python3 tools/derive_ltp_suite.py \
  --source /opt/ltp/runtest/fs \
  --exclude suites/ltp/exclusions/jfs-fs.txt \
  --name fs-jfs --ltp-version 20250930 \
  --description "JuiceFS-compatible filesystem suite" \
  --out suites/ltp/runtest/fs-jfs
```

The generated `fs-jfs` has 29 entries, matching the historical report size.
`syscalls-jfs` has 1252 entries against LTP 20250930; the difference from the
historical 1206 executed cases comes from the LTP version and environment
skips. One upstream exclusion, `file_attr05`, does not exist in LTP 20250930
and is reported when regenerating.

Note: the current JuiceFS list also excludes `fs_fill`, which the 2026-10-02
report still ran (and failed with `Failed to acquire device`). The generated
suite follows the current upstream list.

The LTP runner still records a missing suite as a failed suite with a
`missing suite definition` case and an attribution group, so a future
regression in the vendored files stays visible instead of being skipped.

## Known gaps

| Id | Blocking | Why |
| --- | --- | --- |
| perf-baseline-provenance | no | Baseline values were reconstructed from the 2026-10-05 public report |

## Public report

`render_full_chain_report.py` produces the same section skeleton as the
historical reports: quality conclusion and gates, profile summary, LTP table,
performance tables, failure attribution and root-cause groups, follow-up and a
publication note. The report is English only and results only; paths, hosts,
commits, image digests, run ids and artifact URLs are never rendered.

`publish_public_report.py --kind full-chain` dispatches the
`curvine-full-chain-report` event to the test-reports repository. The receiver
(`scripts/validate_report.py`) accepts the `full-chain` slug with its own
front matter, tags and section list, and still lands probe-channel reports
under `content/_probe`, which Hugo never renders.

## Historical rollout

The old GitHub-hosted matrix workflow that consumed
`FULL_CHAIN_SELF_HOSTED_RUNNER` has been removed. The historical
`PUBLISH_TEST_REPORTS` and `TEST_REPORTS_DISPATCH_TOKEN` variables belonged to
that removed workflow. Full-chain reports are now rendered and dispatched
manually with `tools/publish_public_report.py --kind full-chain`, using
`--repo`/`--channel` (or `TEST_REPORTS_REPO`/`TEST_REPORTS_CHANNEL`),
`GH_TOKEN` or `GITHUB_TOKEN`, and the receiver changes in `test-reports`. The
`report-ops` workflow only withdraws container-lane reports.

## Migration note

The historical full-chain reports remain in `test-reports` as published. This
matrix supersedes them: it keeps the same profile names and report shape while
adding concurrent mixed I/O and manifest-driven coverage checks.
