# Container lane (split topology)

> The original single-container all-role lane is retired. All deploy modules use
> the baseline server/client split described under **Split-host topology**; the
> old `python3 lanes/main_lane.py` entrypoint now only keeps shared manifest and
> version helpers for the split orchestrator.

The active execution path is the split-host orchestrator driven by the cloud
nightly timer (`cvtest-nightly.service` -> `tools/nightly/launch.sh` ->
`tools/nightly/run.py`). One lane
builds `build/dist` once into the content-addressed cache, then runs each
deploy module as one server-host container (master+worker) plus one client-host
container (FUSE and suite or perf). Source-only `nextest`, `curvine-ci` and
`csi` modules run on the client/control host without a cluster and without
FUSE.
The former all-role single-container lane, its GitHub schedule and the
full-chain profile workflow are retired.

## GitHub checks workflow

`.github/workflows/container-nightly.yml` runs only the offline unit checks on
push/PR/dispatch plus the manual `report-ops` withdrawal job. The former
`lane` job and `full-chain-nightly.yml` profile jobs were removed; nightly test
execution uses the split orchestrator on the two baseline hosts.

## Image policy

`IMAGE` must be a digest-pinned image (`<ref>@sha256:<64 hex>`) or a local
`sha256:<64 hex>` id; tags are rejected by manifest validation. To move to a
newer image, build and publish with `build-tests-image.yml` in the curvine
repo, read the digest with
`docker image inspect <ref> --format '{{index .RepoDigests 0}}'`, and update
the pinned image on the hosts and in the nightly environment.

## Host requirements

The baseline split uses two x86_64 hosts: the server host runs master and
worker in a host-network container, and the client/control host runs the FUSE
and suite containers with privileged mode and `/dev/fuse`. The server host
needs docker, python3 and rsync; the client/control host needs docker, git,
python3, rsync, an SSH client and `timeout`, must be the machine running
`cvtest lane run` (or be listed in `CVTEST_SPLIT_LOCAL_HOSTS`), and needs SSH
access to the server host. The cvtest tree is synced to the server host with
rsync once per run, and the image is copied with `docker save | docker load`
when the server host does not already have it. The historical GitHub-hosted
lane runner requirements no longer apply.

## Caches

The build container uses named volumes for the cargo registry and rustup home,
and the published `build/dist` is shared through the lane's content-addressed
cache. Each job gets a private writable copy of that artifact. The `csi`
module has no build targets and reuses named volumes for `/go/pkg/mod` and
`/root/.cache/go-build` so the Go toolchain and modules download once.

## What a run produces

Artifacts under the lane run directory (`RUNS_ROOT/<stamp>/`):

```
plan.json                         # validated plan for the night
nightly.json                      # nightly driver summary (lane_rc, report_rc, commit)
lane.json                         # lane rollup with per-job status
aggregate.json                    # merged run document for report rendering
public-report.md / .json          # validated public draft and metadata
build-cache -> <shared cache>     # content-addressed build/dist cache
jobs/build/work/build.log         # once-per-lane build
jobs/<job>/work/{manifest.json,job.log,perf-manifest.json}
jobs/<job>/<safe job id>/run.json # schema-validated suite/perf result
jobs/<job>/<safe job id>/logs/server/...  # copied server evidence
jobs/<job>/<safe job id>/perf/... # perf profile, metadata/FIO JSON and logs
jobs/<job>/roles/{client,server}/...      # staged split state and server evidence
```

Job directory names replace characters outside `[A-Za-z0-9._-]` with `-`
(`ltp:fsx` becomes `ltp-fsx`); the `/workspace` paths inside the job mount keep
the original ids. Suite evidence lives beside `run.json` under
`suites/<tool>_<suite>/`, while source-only `build` evidence stays under
`jobs/build/`. The executor records the server evidence paths in `run.json`
artifacts and the lane writes `lane.json`; the nightly driver aggregates jobs
and renders the public draft.

## Split-host topology

The baseline performance environment puts the Curvine server (master and
worker on one host) on `192.0.2.10` and the FUSE client, suites and
benchmarks on `192.0.2.11`. This split topology is mandatory for every
deploy module: there is no single-container all-role fallback, and a missing
split environment is a configuration error.

| Env | Meaning |
| --- | --- |
| `CVTEST_SPLIT_SERVER_HOST` | Server host (master and worker); required |
| `CVTEST_SPLIT_CLIENT_HOST` | Client/control host running FUSE and the test containers; required |
| `CVTEST_SPLIT_SSH_PORT` | SSH port to the server host (default 22) |
| `CVTEST_SPLIT_SSH_USER` / `CVTEST_SPLIT_SSH_KEY` | SSH login and optional private key used to drive the server host (user default `root`) |
| `CVTEST_SPLIT_REMOTE_ROOT` | Server-host directory for synced code and per-job state (default `/var/lib/cvtest-split`) |
| `CVTEST_SPLIT_PORT_BASE` | First candidate port for the per-job five-port block (default 21000) |
| `CVTEST_SPLIT_LOCAL_HOSTS` | Comma-separated host aliases treated as the local control host |

Each job runs in its own server and client containers:

- The executor allocates a free five-port block on the server host for the job:
  `base` master RPC, `base+1` journal RPC, `base+2` master web, `base+3`
  worker web, `base+4` worker RPC. Busy blocks are skipped and the block is
  released after teardown, so concurrent jobs and pre-existing host services
  share the host without fixed-port collisions.
- The server container runs with `--network host` and without privileged mode,
  `/dev/fuse` or host sysctls. It starts only the master and worker through
  `cvdeploy up --role server`; the cluster config points `journal_addrs` and
  client `master_addrs` at the server host.
- The client container keeps privileged mode and `/dev/fuse`. It starts only
  the FUSE client through `cvdeploy up --role client`, waits for the remote
  master and worker endpoints, mounts FUSE, and runs the suite or performance
  profile. The perf manifest is generated on the control host with the job's
  allocated ports and copied into the perf container.
- Teardown removes the client FUSE mount first, then stops and removes the
  server container. Only small server evidence (`deploy.log`, `teardown.log`,
  `cluster.json` and service logs) is staged and copied back into the job's
  `roles/server` directory and merged into `run.json`; the remote job directory
  is removed. The cvtest code is synced once to the server host and the image
  is transferred with `docker save | docker load` when missing.

## Public report

`tools/render_public_report.py` projects the private run into a strict,
English-only Markdown post. It drops the run id, commit, image digest,
hostname, paths, timestamps and raw error text, and validates the front matter,
tables and redaction rules before writing. The report is always generated as a
draft; the lane and nightly timer never publish it automatically. Publication
is an explicit local action through `tools/publish_public_report.py` (or the
marker-guarded `tools/nightly/publish_night.py` wrapper). See
[public-report](public-report.md) for the contract and rollout steps.

## Failure semantics

- Source-test failures are merged into `run.json` by `lanes/nextest_merge.py`
  with a per-suite `classification {known, new, stale}`.
- Known-only failures turn the run `known_failures` and the lane exits 0
  (green); the public report renders that as a GO.
- A new or unclassified failure turns the run `failed` with
  `failure_attribution {phase: "tests", reason: "test_failures"}` (exit 1). A
  missing summary or a harness crash without known failures reports
  `reason: "test_harness_failed"`.
- Deploy failures stay `deploy_failed`/`aborted` (exit 1/2) and take precedence
  over the nextest result.
- Known-failure entries are `package::test_file::test_case` lines; blank lines
  and `#` comments are ignored. A missing baseline file is an empty baseline,
  not an error.
- LTP suites carry their own baseline at
  `suites/ltp/known-failures/<suite>.txt` (one runtag per line, `#` comments),
  and the xfstests suite carries `suites/xfstests/known-failures.txt`.
  `cvdeploy` classifies a suite's failures against its baseline, writes the
  same `classification`/`known_failures.json` contract beside the suite
  result, and a known-only suite that finished normally becomes `passed` with
  the run `known_failures`; a timed-out suite is never downgraded by the
  baseline.

## Performance and suite planning

Performance runs as its own split job (`lanes/perf_container.sh` on the client
host with a server container on the server host). It invokes
`lanes/profiles/perf_runner.py`, which runs `curvine-cli bench --workload
metadata` and `build/dist/tests/fio-bench.py`; `lanes/perf_merge.py` merges the
fragment into the job `run.json` and keeps `gate_mode: report_only`, so a slow
or failed benchmark never turns the lane red. The perf module budget is 9000 s
and `PERF_TIMEOUT` bounds the runner inside it.

The perf module runs the baseline caliber: 5000 small files per thread at 40
threads (200,000 metadata files per operation) and fio-bench's 16 concurrent
jobs over the default 1 GiB per job. `params.fio_timeout` (or `CVTEST_PERF_FIO_TIMEOUT` for a
one-off run) is set to `0` to disable fio-bench's 300 s per-item cap: on the
current random-write path the 256K and 1M items need roughly 354 s and 381 s,
and the bench discards the whole FIO table on its first timeout. The 9000 s budget (8700 s runner cap) leaves headroom; historical timing
measurements used the discarded 16-thread/200k-per-thread configuration and
are not the current caliber. `params.fio_file_size`
(e.g. 256M) still exists for calibration runs; those rows share block size,
threads and queue depth but not the per-job bytes, so they are not comparable
with the 1 GiB-per-job baseline.

`suites_expected` is an optional run field listing the LTP suites the night
planned. When a full-chain/legacy LTP runner includes it, the report's
`Suites remaining` line uses it so the aggregate still knows the whole plan
when one suite never produced a run. The split-host executor does not add this
field by default; the renderer prints `Suites remaining` only when it is
present.

## Failure analysis

The lane writes deterministic groups only: `cvdeploy/runner.py` groups by suite
and `lanes/nextest_merge.py` by crate, each with the confidence its template can
actually justify. Anything richer — class, layer, root cause, recommendation,
issue number — comes from an agent session reading the same evidence locally,
because the logs and paths behind it are not something this lane sends to an
inference endpoint.

`lanes/attribute_failures.py` is the contract between those two halves. It reads
`suites[].failed_cases` (and, for older runs, `test_summary.json`,
`known_failures.json` and the per-test logs), validates the candidate groups
against those records — invented cases, path-shaped prose and issue numbers that
were not seen in the repository are dropped or fall back to `needs_human` — and
writes `failure_groups[]` plus each case's `group` link back into `run.json`.
`status`, `counts` and `failure_attribution` are never touched, and unusable
input leaves the file exactly as it was.

```bash
python3 lanes/attribute_failures.py runs --groups-file analysis.json
```

`analysis.json` holds `{"groups": [...]}` in the shape the report's
`### Failure analysis` blocks and issue columns render. One file can cover a
whole night: groups whose cases are absent from a given run are filtered out per
run, and cases no group claims keep the lane's own group. Groups follow root
cause, not suite: read the suite's `known-failures` notes first and split cases
whose signatures differ. The notes also decide the layer — an entry they call a
product-visible difference is `layer: product`, never `environment` or
`harness`. Each group block in the report lists the failed cases assigned to it
(along with suite, baseline classification and key error), so all failed cases
are enumerated by root-cause group instead of repeated in separate flat lists.
Re-render after injecting (`tools/aggregate_runs.py`,
`tools/render_public_report.py`) and publish through the same sanitized
dispatch — that is the loop the nightly agent automation runs. The automation
wraps it with `tools/nightly/fetch_night.py` (mirror the newest completed
night) and `tools/nightly/publish_night.py` (marker-guarded dispatch); the
deadline fallback publishes the unattributed report only when no publication
marker exists for the night.

The script also carries an OpenAI-compatible caller for a deployment that puts a
gateway of its own in front of it. That path is opt-in and holds no default: it
needs `ATTRIBUTION_BASE_URL`, `ATTRIBUTION_MODEL` and a credential
(`ATTRIBUTION_API_KEY` or `GH_TOKEN`), none configured by this repository, and
no repository CI job invokes it automatically.

## Running the split lane manually

The lane needs docker, git, python3, `timeout` and the checkout on the
client/control host, plus the server host and SSH access from the control host
to the server host:

```bash
export REPO_DIR=/path/to/curvine
export IMAGE=curvine/curvine-tests@sha256:<digest>
export CVTEST_SPLIT_SERVER_HOST=192.0.2.10
export CVTEST_SPLIT_CLIENT_HOST=192.0.2.11
export CVTEST_SPLIT_SSH_PORT=2222
export CVTEST_SPLIT_SSH_KEY=/path/to/cvtest_split_key
# Optional when the client host name/address is not auto-detected:
# export CVTEST_SPLIT_LOCAL_HOSTS=192.0.2.11

cvtest plan --module ltp --suite ltp:posix-cv-smoke --commit "$(git -C "$REPO_DIR" rev-parse HEAD)" \
  --image "$IMAGE" --out runs/plan.json
./cvtest lane run --plan runs/plan.json --runs runs
```

`cvtest lane run` requires `REPO_DIR` to match the plan commit and be clean,
and checks for local `docker` and `timeout`. Other knobs:
`CVTEST_SPLIT_SSH_USER`, `CVTEST_SPLIT_REMOTE_ROOT`,
`CVTEST_SPLIT_PORT_BASE`, `CVTEST_SPLIT_LOCAL_HOSTS`.

## Several suites in one night

The nightly plan maps comma-separated `tool:name` `SUITES` ids to one job per
id, in the given order, each with its own run directory. With `SUITES` unset the
plan is:

`ltp:posix-cv-smoke`, `ltp:fs_perms_simple`, `ltp:fsx`, `ltp:fs_bind`,
`ltp:smoketest`, `ltp:io`, `ltp:fs-jfs`, `ltp:syscalls-jfs`,
`xfstests:generic`

The `nextest`, `perf`, `curvine-ci` and `csi` modules are separate jobs enabled
by default; disable them with `RUN_NEXTEST=0`, `RUN_PERF=0`,
`RUN_CURVINE_CI=0`, `RUN_CSI=0` (or `--no-nextest`, `--no-perf`,
`--no-curvine-ci`, `--no-csi` on `tools/nightly/run.py`). The `csi` job needs no
Rust build artifact: it runs `gofmt -l .`, `go vet ./...` and
`go test ./pkg/csi/... -count=1 -json` from `curvine-csi/`, with an optional
`race` gate when `CSI_RACE=1` or the plan param is set. The default image must
carry `/opt/xfstests` because the default plan includes `xfstests:generic`.

`fsx` and `io` are curated files under `suites/ltp/runtest/`: LTP removed both
runtest files after 20230929, but the tests image still ships the testcases. The
repo restores the legacy two-case `io` (aio01/aio02) and a one-case `fsx` on the
`fsx-linux` definition the image carries in `runtest/ltp-aiodio.part3`; cvtest
installs curated files into `/opt/ltp/runtest` before each run.

```bash
python3 tools/aggregate_runs.py runs --out runs/aggregate.json
```

The retired single-container runner used to loop over suites with `SUITES`;
the split orchestrator now builds one plan with `cvtest plan --module` and runs
it with `cvtest lane run`, one server and one client container per job.

The lane rollup is red when any job fails, so a single failing job reddens the
run. Each job gets the budget in the plan (for example 4200 s for the 1252-case
`syscalls-jfs`), and `nextest`, `curvine-ci`, `csi` and `perf` are separate jobs
in the plan rather than extras appended to the first suite. A suite that hangs is
killed by its own client container timeout and the rest of the plan still runs.


The outer container timeout alone would kill a hanging suite before it could
write any evidence. The host therefore passes the suite's own budget as
`SUITE_BUDGET` (extras excluded) and the whole window as `CONTAINER_BUDGET`.
The container hands `cvdeploy --suite-deadline` the earlier of
`now + SUITE_BUDGET` (clock starts at cvdeploy, so a cold build does not eat
the suite cap) and `container start + CONTAINER_BUDGET`, minus a 120 s reserve.
cvdeploy converts that to `cvtest --timeout`, which stops runltp's whole
process group at the deadline, writes `result.json` with `status: "timed_out"`
and the cases seen so far, and exits 1. The run is then attributed as
`suite_failed` with a `cvtest timed out after Ns` message instead of vanishing
without a `run.json`.

`tools/aggregate_runs.py` turns those run directories into one run-shaped
document with a `profiles` table, which is what
`tools/render_public_report.py --aggregate` publishes as a single report.
