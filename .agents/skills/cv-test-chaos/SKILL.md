---
name: cv-test-chaos
description: Inject faults into a running cvdeploy instance on the agent's own judgement instead of running fixed scenarios. Use when the user asks for chaos testing, fault injection, resilience probing, or wants an agent to decide when and what to break while a suite (ltp/xfstests/perf) runs.
---

# cv-test-chaos

Chaos here is an **interface, not a scenario list**. The agent observes a running
cluster, decides whether a fault is worth injecting, picks a kind and target,
injects it, watches the suite react, and records the timeline. Hardcoded
"scenario 1..N" scripts are out of scope: they produce coverage that looks
scheduled and misses what the agent actually saw.

## Interface

`tools/chaos/inject.py` talks to the instance described by cvdeploy's
`cluster.json`. Run it where the cluster runs (inside the chaos container):

```bash
python3 tools/chaos/inject.py --state /runs/<id>/cluster.json list-kinds
```

Every command prints one JSON object. The stable fields are `ok` plus either
`detail` (success) or an error on stderr with exit 2. Each success and failure is
appended to `chaos-events.jsonl` next to `cluster.json`.

| kind | params | effect |
| --- | --- | --- |
| `kill` | `--target`, `--signal TERM\|KILL` | signal the service process group |
| `pause` | `--target` | SIGSTOP the group; pid stays, service freezes |
| `resume` | `--target` | SIGCONT a paused group |
| `fill` | `--path`, `--size-mb` | write `.chaos-fill` under an existing dir |
| `clean-fill` | `--path` | remove that file |
| `drop` | `--ports` | drop outbound TCP to the ports via iptables |
| `restore` | `--ports` | delete those drop rules |
| `skew` | `--offset-seconds` | shift the instance clock (needs CAP_SYS_TIME) |
| `unskew` | `--offset-seconds` | shift it back by the same offset |
| `status` | `--mount` | processes, liveness, mount reachability (reads mountinfo) |

`list-kinds` is the source of truth for what this build supports. Targets are
process names from `cluster.json` (`master`, `worker`, the fuse daemon, ...).
There is no built-in "run for N seconds then heal" timer; recovery is an
explicit `resume` / `restore` / `unskew` / `clean-fill` call.

## Agent loop

1. **Observe.** Read `status` and the suite log before injecting. Note the
   current phase (mount, metadata, data write, teardown) and the last healthy
   evidence. A fault during mount and a fault during steady-state writes test
   different things.
2. **Decide.** Choose the fault that would expose the weakest assumption you can
   see, not the one that is easiest to inject. Examples of reasoning, not a
   schedule: pause the worker while a multi-second write is in flight to see
   whether clients block or error; kill the master after a metadata rename to
   test recovery; fill the data dir until writes fail to test error surfacing;
   drop the client-to-worker port to test retry and timeout handling.
3. **Inject one thing.** Record what you expect to happen and how you will tell
   it apart from a pre-existing failure. Prefer the smallest blast radius that
   still hits the assumption.
4. **Observe the suite.** Keep the suite running; do not abort it just because a
   fault landed. Capture the first error, the error class, and whether the suite
   recovered or hung.
5. **Recover.** `resume` paused processes (SIGSTOP survives forever),
   `restore` dropped ports, `unskew` the clock, `clean-fill` the fill file. Then
   run `status` and confirm every recorded process is alive and the mount is
   reachable.
6. **Record.** Leave `chaos-events.jsonl` in the run directory next to
   `cluster.json`, and write down: fault, target, time relative to the suite,
   observed symptom, suite status before/after, recovery result. A fault with no
   recorded observation is not evidence.

`status --mount` reads the kernel mount table, not the filesystem, so it still
answers while the FUSE daemon is paused or wedged.

## Safety guards

- The tool refuses pid 1 and only signals processes recorded in `cluster.json`.
  Do not work around that by targeting raw pids.
- `fill` requires an existing directory, refuses `/`, and caps at 64 GiB. Fill
  only inside the instance work/data directories.
- `drop`/`restore` act on outbound TCP only, for explicit ports. Drop only ports
  this instance owns; forgetting `restore` leaks state into later jobs.
- `skew` changes the instance clock and needs CAP_SYS_TIME; if it fails, report
  the capability gap rather than masking it. Always pair it with `unskew`.
- Never inject into the host, the shared checkout, or another agent's run. One
  instance, one state file, one event log.
- Do not run chaos against a lane whose result you intend to publish as green
  evidence. Chaos runs are their own evidence class.

## Status in the phase-2 plan

Skills land before automation: this skill plus `tools/chaos/inject.py` are the
M3 deliverable. A chaos lane and dry run come only after the nightly link is
switched to `cvtest plan` + `cvtest lane run`; until then, drive the interface
manually against an instance started by cvdeploy. Chaos is not part of the
default nightly.
