---
name: cv-test-plan
description: Build or validate a deterministic cvtest lane plan (plan.json) bound to one curvine commit, selecting modules and suites from the repository registry. Use when the user asks what to run, wants a nightly/one-off test plan, needs to add a module or suite to a lane, or wants to inspect why a plan is invalid.
---

# cv-test-plan

A plan is the contract between the scheduler/agent and the lane runner: it names
the commit under test, the image, the concurrency, and every job with its budget.
It is deterministic — the same inputs produce the same digest — so a plan digest
identifies one night's work. Never hand-edit `plan.json`; rebuild it.

## Build

```bash
./cvtest plan \
  --commit <40-hex curvine commit> \
  --repo CurvineIO/curvine \
  --image <repo>@sha256:<64-hex> \
  --concurrency 2 \
  --module ltp --suite ltp:posix-cv-smoke \
  --out plan.json
```

- `--module` / `--suite` repeat or comma-separate. `--suite` defaults to every
  suite of the selected modules; selecting a suite also implies its module.
- `--image` must be a digest (`sha256:<64>` or `<repo>@sha256:<64>`). A tag is
  rejected at plan time because `cvdeploy` records the image and needs a digest.
- `--memory` / `--cpus` become per-container limits; omit to use runtime defaults.
- `--concurrency` is the maximum number of containers started together
  (1..32, default 2). It is a cap, not a promise: the scheduler still respects
  each job's `max_parallel` and `depends_on`.

The command prints the plan to stdout, optionally writes `--out`, and prints
`jobs=<n> digest=<...>` on stderr.

## Validate

```bash
./cvtest plan --check plan.json
```

Exit 0 means schema, module/suite ids, image digest, budgets, dependency graph
and concurrency are all consistent. Exit 2 lists every problem; fix the inputs
and rebuild rather than patching the JSON.

## Registry (module ids and suites)

| module | kind | deploys | suites | budget (s) |
| --- | --- | --- | --- | --- |
| curvine-ci | test | no | — | 3600 |
| nextest | test | no | — | 7200 |
| perf | perf | yes | — | 5400 |
| ltp | suite | yes | posix-cv-smoke, fs_perms_simple, fsx, fs_bind, smoketest, io, fs-jfs, syscalls-jfs (extra: env-probe) | 600–4200 per suite |
| xfstests | suite | yes | generic | 5400 |

Registry files live under `modules/<id>/module.json`; edit those and the plan
builder picks the change up. Extra per-job parameters (`params`) travel with the
job so the executor never guesses a profile or feature set. A module's
`extra_suites` run only when named explicitly in `SUITES`/`--suite`; they never
join the default scope (for example `ltp:env-probe` checks lane environment
fixes in minutes instead of a full syscalls rerun).

## Choosing what to plan

- A quick functional lane: `--module ltp --suite ltp:posix-cv-smoke`.
- Full filesystem regression: ltp fs suites + `xfstests`; each is independent
  and can run in its own container, so put them in one plan and let waves
  schedule them.
- Code-quality only: `curvine-ci` and `nextest` do not deploy a cluster.
- Performance: `perf` deploys and is slow; budgets are wall-clock caps, not
  expected durations.

## Pitfalls

- The plan never checks that the image exists or that the host can pull it; a
  bad digest fails in the lane, not here.
- `kind=test` modules have no suites; passing `--suite` for them is an error.
- Shortening a budget does not shorten a test — the container is stopped at the
  deadline and the job reports a timeout. Calibrate budgets from evidence.
- Do not add a module to the nightly just because it exists; nightly coverage is
  a reviewed decision.
