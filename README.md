# cvtest
[![FOSSA Status](https://app.fossa.com/api/projects/git%2Bgithub.com%2FCurvineIO%2Fcvtest.svg?type=shield)](https://app.fossa.com/projects/git%2Bgithub.com%2FCurvineIO%2Fcvtest?ref=badge_shield)


Testing flow for Curvine, including CVbench, LTP, Xfstest and other customized cases.

## Status (2026-12-15)

The LTP fast gate uses a focused POSIX/filesystem-semantics suite instead of
upstream LTP's generic `smoketest` or the stress-oriented `fs-cv-smoke`.
Nightly deploy modules use the split-host orchestrator with an explicit
server/client topology; the retired single-container lane no longer executes
test plans.

## Layout

```
cvtest                     # CLI entrypoint (python3, stdlib only)
orchestrator/              # phase 2 plan, validation, split-host execution and rollup
orchestrator/split.py      # mandatory baseline server/client split topology orchestration
modules/<tool>/module.json # phase 2 tool registry: ltp, nextest, perf, xfstests, pjdfstest, curvine-ci, csi
cvdeploy/                  # P1 deploy lifecycle (manifest/cluster v1, run.json v3)
schemas/                   # contract schemas: manifest/cluster v1, run v3
docs/                      # container lane and public report manuals
manifests/                 # P1 lane manifest (D3) + example deploy manifest
lanes/main_lane.py         # shared version/manifest/evidence helpers (single-container lane retired)
lanes/main_lane_container.sh # container half (build, deploy, nextest, teardown)
lanes/lane_common.py       # shared run.json lookup and exit-code mapping
lanes/nextest_merge.py     # nextest classification merged into run.json
lanes/curvine_ci_container.sh # fmt/clippy gates: one suite entry per gate
lanes/curvine_ci_merge.py  # gate results merged into run.json
lanes/csi_container.sh     # Go CSI fmt/vet/unit(/race) gates against curvine-csi
lanes/csi_merge.py         # Go test JSON normalized into run.json suites
legacy/                    # archived Lane B (runner, systemd unit/timer, env template)
config/known-failures.txt  # nextest known-failure baseline for the container lane
.github/workflows/container-nightly.yml # unit checks and report maintenance
tests/                     # stdlib unittest suite (tests/run.sh)
suites/<tool>/             # curated suite definitions, one directory per tool
  ltp/runtest/             #   LTP command files (installed into $LTP/runtest)
    posix-cv-smoke / fs-cv / syscalls-cv / ...
  xfstests/                #   generic group list, FUSE exclusions and known-failure baseline
  pjdfstest/               #   full curation, known-failures baseline
  cvbench/                 #   (planned) scenario manifests
tools/<tool>/              # pinned installers / wrappers (e.g. tools/ltp/install-ltp.sh, tools/pjdfstest/install-pjdfstest.sh)
tools/smoke-stub.sh        # no-LTP deploy smoke with a stub cvtest suite
tools/known_failures.py    # known-failure classifier for nextest summaries
tools/render_run_summary.py # run.json -> Markdown for GITHUB_STEP_SUMMARY
tools/render_public_report.py # run.json -> sanitized public Markdown
tools/publish_public_report.py # dispatch the public report to test-reports
tools/ensure-loose-tag-refs.sh # restore packed tag refs before a build
suites/ci-*.txt            # lane manifests: one `tool:suite` per line
```

`cvtest run` currently wires `ltp`, `xfstests` and `pjdfstest`; the phase 2
registry also contains `nextest`, `perf`, `curvine-ci` and `csi` modules. Other
tools follow the same contract below when added.

## Multi-tool extension convention

All POSIX / FS test harnesses are **peer tools** under one CLI. Names are
stable across cvtest, curvine CI, and the regression Portal.

### Suite naming

```
cvtest run --suite <tool>:<name> --mount <path> [--json out.json]
```

| Part | Meaning | Example |
|------|---------|---------|
| `tool` | Which harness runs the suite | `ltp`, `xfstests`, `cvbench`, `pjdfstest` |
| `name` | Tool-specific suite id | LTP: runtest file stem (`posix-cv-smoke`); xfstests: group (`generic/001`) |

Rules:

- **Always** use the `tool:name` form on the CLI and in CI manifests — never
  bare suite names (avoids collisions when multiple tools define `quick`).
- Curated files live under `suites/<tool>/…`; upstream/built-in names (e.g.
  LTP `fs_perms_simple`) need no vendored file but still use the prefix
  (`ltp:fs_perms_simple`).
- Lane manifests (`suites/ci-*.txt`) are tool-agnostic: one `tool:suite` per
  line; a single lane may mix tools once more than one is implemented.

### JSON contract (all tools)

Every run emits **one** JSON object. The `tool` field identifies the harness;
remaining fields are normalized so curvine can aggregate runs the same way:

```json
{
  "tool": "ltp",
  "suite": "posix-cv-smoke",
  "status": "completed",
  "return_code": 0,
  "log_file": "...",
  "passed_count": 53,
  "failed_count": 0,
  "total_count": 53,
  "success_rate": 100.0,
  "test_cases": [{"name": "open01", "status": "PASSED"}]
}
```

- `tool` + `suite` together are the stable id (Portal / dashboards group by
  `tool`, drill down by `suite`).
- `test_cases[].status` is always `PASSED` or `FAILED`.
- Tool-specific details belong in `log_file`, not new top-level keys, unless
  the Portal contract is extended deliberately.

### Adding a new tool (checklist)

1. **Pin** the upstream version under `tools/<tool>/` (install script or
   documented image layer).
2. **Curate** suites under `suites/<tool>/` (command files, group lists, or
   scenario YAML — whatever the harness expects).
3. **Implement** a runner branch in `cvtest` that: validates env, runs the
   harness against `--mount`, parses output into the JSON contract above.
4. **Document** the tool row in "Pinned tool versions" and any suite table.
5. **Wire CI** by appending `tool:suite` lines to the appropriate
   `suites/ci-*.txt`; curvine workflows stay mount-centric and do not
   hard-code tool names beyond what the manifest lists.

Peer tools (same bar): **LTP**, **xfstests**, **CVbench**, **pjdfstest**.
Do not add one-off scripts outside this layout — cvtest remains the single
entrypoint for Curvine automated FS testing.

## Curated suites (canonical)

Baseline: 2026-08-26 full-suite run against Curvine FUSE (rocky9, kernel 6.17,
LTP 20250930); classification details in the #curvine-tests thread.

| Suite | Size | Baseline | Notes |
|-------|------|----------|-------|
| smoketest | 12 | 12/12 | quick sanity |
| posix-cv-smoke | 53 | 53/53 on Rocky 9 container + Curvine FUSE | representative Curvine POSIX/filesystem interface families; fast CI gate |
| fs_perms_simple | 18 | 18/18 | permission matrix (upstream LTP built-in; not vendored here) |
| fcntl-locktests | 1 | 1/1 | record locks |
| fs_bind | 95 | 95/95 | bind mounts / rename |
| fs-cv | 56 | 52/56 | upstream `fs` minus 12 entries (see file header); red: gf20/23/26/29 growfiles data mismatch (known bug, fix in flight) |
| fs-cv-smoke | 20 | 20/20 | fs-cv minus the stress block (gf01-30, rwtest01-05, iogen01); CI fast-lane gate |
| syscalls-cv | 557 | 557/557 with LTP_TIMEOUT_MUL=4 | FS-related syscall whitelist; candidate source for a future extended lane (~3h35m measured) |

Curation policy (aligned with JuiceFS's published POSIX-compat approach):

- **posix-cv-smoke**: select one or two known-green cases for each critical
  filesystem interface family. Exclude tests that target networking, loop
  devices, mount namespaces, pseudo filesystems, or sustained stress. Add new
  cases only after validating them on the target Curvine CI environment.
- **fs-cv**: drop tests that never terminate or don't apply on a quota-less
  distributed FUSE FS (ENOSPC loops, loop mounts, procfs). Unlike JuiceFS we
  KEEP the growfiles/rwtest/iogen pressure tests — they found a real bug.
- **syscalls-cv**: whitelist filesystem-related syscall families
  (open/read/write/truncate/link/rename/stat/chmod/chown/utime/xattr/
  mmap+sync/getdents/inotify/io_uring/mount/handles/path_resolution, ...);
  signals/sched/ipc/network/ptrace stay out. Then drop every tag that failed
  in the baseline so the suite is a green CI gate on this runner class.

### pjdfstest curation

`pjdfstest:full` (`suites/pjdfstest/full`) lists every `<family>/<NN>.t` in
the pinned upstream tree: 238 files, 8778 TAP assertions. It is generated from
the pinned commit (see the file header) and is unrelated to the LTP suite of
the same naming style — the `tool:` prefix is the stable id. It is the only
pjdfstest suite; there is no reduced smoke subset.

`modules/pjdfstest/runner.py` reports each TAP assertion as `<file>::<n>`.
Assertions carrying `# TODO` (set by upstream's `todo <os>[:fs]` helper) are
reported as `SKIPPED` whether they passed or failed: they never enter
`failed_count` and never change the gate's exit code. `prove` itself treats
TODO failures as expected failures, so both sides agree.

Non-TODO product-visible failures go in `suites/pjdfstest/known-failures.txt`
(one `<file>::<n>` or a file-level `<file>` per line), the same contract as the
xfstests baseline: accepted failures keep `status: FAILED` in `test_cases` for
complete evidence but do not turn the lane red, and any unlisted failure is a
new regression. `stale_entries` in the payload flags baseline lines that no
longer fail so they can be retired.

## Quick start

```bash
# 1. Install pinned LTP (default 20250930; the release must ship runltp —
#    upstream removed it in 20260529 in favor of kirk).
./tools/ltp/install-ltp.sh /opt/ltp

# 1b. Install pinned pjdfstest (needs autoconf/automake/gcc; the run itself
#     needs perl + TAP::Harness and root).
./tools/pjdfstest/install-pjdfstest.sh /opt/pjdfstest

# 2. Ensure a Curvine cluster is mounted (see curvine repo:
#    build/dist + bin/curvine-{master,worker,fuse}.sh; fuse must be
#    started as root; probe with a touch+read on the mount).

# 3. Run the fast gate or a larger suite manually.
./cvtest run --suite ltp:posix-cv-smoke --mount /curvine-fuse --json out1.json
./cvtest run --suite ltp:syscalls-cv    --mount /curvine-fuse --json out2.json
./cvtest run --suite pjdfstest:full --mount /curvine-fuse --json out3.json
```

Exit code: 0 = no failed cases and no timeout (runltp may still exit non-zero
for TCONF-only skips; `prove` may report TODO failures as passes);
1 = failures or timeout; 2 = usage/env error.

## Deploy lane (cvdeploy, P1)

`cvdeploy/` owns the lifecycle around a suite run: artifact verify, config
patch, cluster start, four-layer readiness, teardown and `run.json`
aggregation. The deploy manifest and `cluster.json` are frozen at
`schema_version` 1; `run.json` is written as `schema_version` 3 (v1/v2 are
still readable). See the schemas under `schemas/` and the implementation under
`cvdeploy/` for the deploy contract and compatibility rules.

Artifact sources: `release_url` (release lane), `file` (local/developer
acceptance) and `build_dir` (nightly main lane). `build_dir` consumes an
existing `build/dist` in place, requires the top-level `build` provenance block
(40-hex commit, digest-pinned or local `sha256:` image, `dirty=false`) and
records a `build` block in `run.json`; a failed build is written by
`cvdeploy record-build-failure` as `status=build_failed` with exit code 1.
Schema v3 adds `status=known_failures` (exit 0), `failure_attribution.phase=tests`,
`build.image_kind`, per-suite `classification` and the optional private `lane`
block.

Requirements: root (FUSE mount and LTP permission cases), fuse3 with
`/dev/fuse`, LTP installed via `tools/ltp/install-ltp.sh`, and a filled-in
manifest (`manifests/deploy-local.example.json`). The P1 lane manifest
`manifests/ci-nightly.txt` lists the suites (D3); the wrapper defaults
`CVTEST_BIN` to `./cvtest`.

```bash
./tests/run.sh                                  # stdlib unit tests, no root

# no-LTP smoke: stub suite through the same deploy/teardown path (no root,
# temporary evidence removed on success; SMOKE_KEEP=1 retains it). The script
# supplies the required localhost topology environment automatically.
SMOKE_ARTIFACT=/path/to/curvine-<version>.tar.gz ./tools/smoke-stub.sh

cp manifests/deploy-local.example.json manifests/deploy-local.json
sudo PYTHONPATH=$PWD python3 -m cvdeploy doctor --manifest manifests/deploy-local.json

# deploy -> ltp:posix-cv-smoke -> teardown -> runs/<run_id>/run.json
# lane-b.sh runs the selected split role on the current host and requires an
# explicit topology; e.g. client role on 192.0.2.11 with the server role
# active on 192.0.2.10:
sudo TOPOLOGY_ROLE=client \
  TOPOLOGY_MASTER_HOST=192.0.2.10 TOPOLOGY_WORKER_HOST=192.0.2.10 \
  TOPOLOGY_CLIENT_HOST=192.0.2.11 ./legacy/lane-b.sh
```

Exit codes: `0` all passed (including `known_failures`), `1` deploy/suite/build
operation failure (including `build_failed` and source-test failures), `2` usage
or environment (invalid manifest, failed preflight). Failure type is read from
`run.json.status` and `failure_attribution`; a missing `run.json` means the
harness itself died. Lane B is archived under `legacy/` (root oneshot unit and
daily timer in `legacy/systemd/`, template `legacy/lane-b.env.example`); the
delivery path is the split-host test lane below.

## Split-host test lane

Every test module follows the baseline role distribution: the server role
(master and worker together) runs on `192.0.2.10` in its own container, and
the client role (FUSE, suites and performance benchmarks) runs on
`192.0.2.11` in a separate container. Single-container all-role execution is
retired, including the old `lanes/main_lane.py` entrypoint and the GitHub
Actions container-lane jobs. The nightly timer drives the split
orchestrator (`cvtest lane run --plan ...`); `CVTEST_SPLIT_SERVER_HOST` and
`CVTEST_SPLIT_CLIENT_HOST` are mandatory for deploy modules. Performance keeps
the baseline caliber: metadata 40 threads with 5000 small files per thread
(200,000 total), FIO 16 concurrent jobs over 1 GiB files.

See [docs/container-lane.md](docs/container-lane.md) for the split topology,
image digest policy, artifact layout and failure semantics, and
[docs/public-report.md](docs/public-report.md) for the public report contract
and rollout. The archived Lane B path remains for release acceptance and
manual deploy debugging, and also requires explicit split topology arguments.

## JSON contract

Each run emits one object as specified in [Multi-tool extension convention](#multi-tool-extension-convention).
Fields match the curvine regression Portal's `test_summary.json` parsing semantics
(`curvine-tests/regression/tests/ltp_test.py` today; generalize by `tool` as more
harnesses land).

## Pinned tool versions

| Tool | Version | Why |
|------|---------|-----|
| LTP  | 20250930 | newest release verified green on Curvine that still ships `runltp`; 20260529+ removed runltp in favor of kirk |
| xfstests | v2026.12.07 (`51346b3cce8c`) | newest stable tag upstream cut before the FUSE curation was frozen (2026-12-09) |
| pjdfstest | `85a8aea9e685999ef0540392fd80535f873d7ff7` | pinned by commit (the `0.1` tag is lightweight); tarball sha256 `2005cdd83b76204177cf136792b1f2058a7418b4fc5b203f51274a698547d754` |

## CI lanes (Curvine workflows)

Manifest files under `suites/ci-*.txt` document which `tool:suite` names each
validated lane runs. Currently only the fast gate is defined.

| Lane | Manifest | Trigger | ~wall time (FUSE) |
|------|----------|---------|-------------------|
| **fast** | `ci-fast.txt` | pull-request build | 53 LTP cases + 238 pjdfstest files (8778 assertions); the pjdfstest leg is the slow part |

The fast lane mixes tools: `ltp:posix-cv-smoke` and `pjdfstest:full`. The
pjdfstest leg runs the complete pinned upstream tree; TODO assertions are
skipped and accepted failures are baselined (see "pjdfstest curation"), so
only new regressions turn the gate red. Running it needs `perl` + TAP::Harness
(`prove`), `autoconf`/`automake`/`gcc` for
`tools/pjdfstest/install-pjdfstest.sh`, and root (tests/misc.sh checks
`id -u`). The upstream tree targets UFS/ZFS/ext4, so non-TODO failures on
Curvine FUSE are expected until they are classified and curated.

Fast lane deliberately excludes generic `smoketest` (non-filesystem cases and
environment dependencies), `fs-cv-smoke` (known `ftest` failures), full
`syscalls-cv` (too slow), and full `fs-cv` (known growfiles failures).
The latter suites remain available as curation inputs and for manual runs, but
they are not advertised as supported CI lanes. Add a new `ci-*.txt` only after
the selected cases pass in the target environment and the lane's trigger,
runtime budget, and failure policy are explicit.

## Roadmap

Phase 1 (container lane, `cvdeploy`, `run.json` v3) and the phase 2 split-host
orchestrator are delivered. Remaining standalone items:

1. Curvine CI: wire the pull-request build to the validated `ci-fast.txt` manifest
2. kirk migration for LTP >= 20260529 (runltp removed upstream)

## License
[![FOSSA Status](https://app.fossa.com/api/projects/git%2Bgithub.com%2FCurvineIO%2Fcvtest.svg?type=large)](https://app.fossa.com/projects/git%2Bgithub.com%2FCurvineIO%2Fcvtest?ref=badge_large)
