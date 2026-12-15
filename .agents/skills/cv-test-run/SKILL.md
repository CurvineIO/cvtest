---
name: cv-test-run
description: Execute a validated cvtest lane plan locally in containerized jobs, wave by wave, and collect per-job run.json plus a lane.json rollup. Use when the user asks to run a lane, re-run a night/module, dry-run a plan, or investigate why a container job failed or timed out.
---

# cv-test-run

`cvtest lane run` builds the curvine tree once, then runs every job from the
plan in its own container. Jobs in the same wave share the plan's concurrency
cap; a failing job does not stop the rest, and `lane.json` records all of them.

## Preconditions (fail fast)

1. A validated plan: `./cvtest plan --check plan.json`.
2. `REPO_DIR` points at the curvine checkout to build and mount. Its HEAD must
   equal `plan.revision.commit` and `-uno` status must be clean. The CLI also
   rejects a checkout whose predicted version ends in `-dirty`.
3. `docker` and `timeout` are on PATH; the plan image is pullable as a digest.
4. Run from the cvtest repo root; the executor mounts `REPO_DIR` at `/workspace`
   read-write and this repo at `/cvtest`. Jobs only write build and test
   artifacts under `/workspace/target`, never tracked files.

## Execute

```bash
export REPO_DIR=/data/curvine-dev
./cvtest lane run --plan plan.json --dry-run     # print waves, start nothing
./cvtest lane run --plan plan.json --runs /data/cvtest-runs/<night>
```

Always dry-run first when the plan changed: it prints the wave layout and
validates scheduler dependencies without pulling images or touching `REPO_DIR`.

Exit status: 0 only when every job is `completed` or `known_failures`; 1 for any
other rollup; 2 for CLI/plan errors. Read `lane.json` for the per-job truth, not
the exit code alone.

## What lands in `--runs`

| path | content |
| --- | --- |
| `build-cache/<key>/` | build artifact keyed by commit + image + targets |
| `jobs/<job-id>/` | run.json, logs and raw tool output for one job |
| `lane.json` | rollup: status, per-job status/reason/cached |

A cache hit skips the container build for that commit+image key and is recorded
in the lane. Cache hits are legitimate evidence only when the cached artifact
came from the same commit; never fabricate or copy a cache directory to make a
lane look green.

## Evidence rules

- A result counts only when it is bound to the plan commit and produced from a
  clean checkout. If the tree was dirty, the job ran something other than the
  commit — discard the evidence and re-plan from HEAD.
- Do not edit mounted `/lane` scripts or anything under `REPO_DIR` during a run.
  The lane sees a live mount; changing it mid-run invalidates the night.
- Keep the whole run directory. `cvtest lane report` and the report tools read
  run.json; deleting logs early makes attribution impossible.
- Timeouts are product-or-budget findings, not retry prompts. A `timed_out` run
  keeps partial cases; re-running with the same budget will time out again.

## Common failures

- `plan has no image for job ...`: the plan was built without `--image`.
- `REPO_DIR HEAD ... does not match the plan commit`: re-plan from the checkout
  HEAD, or check out the planned commit; do not edit the plan.
- `REPO_DIR has uncommitted changes`: commit/stash the work, or plan from a
  separate clean clone.
- Image pull failure: the digest may exist only in a local registry or CI
  cache. Fix distribution; do not tag a different image with the same digest.
- Job `failed` with no run.json: look at `jobs/<id>/` logs; the container
  entrypoint usually printed the reason before exiting.

## Report

Aggregate the night's runs with `cvtest lane report --runs <night> --out lane.json`,
then follow `cv-test-report` for the sanitized public path. Never publish run
directories, logs, paths, hostnames or image digests.
