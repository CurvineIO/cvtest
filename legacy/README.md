# Legacy Lane B (archived)

Lane B ran the deploy suite as a root systemd oneshot on a long-lived host.
It is kept for reference only. The delivery path is the split-host
orchestrator (`cvtest lane run`) with explicit server/client topology; the old
single-container all-role lane is retired.

| File | Purpose |
| --- | --- |
| `lane-b.sh` | deploy -> suite -> teardown wrapper |
| `lane-b-stop.sh` | best-effort down, wired as the unit's `ExecStopPost` |
| `systemd/curvine-lane-b.{service,timer}` | root oneshot unit and daily timer |
| `lane-b.env.example` | environment template for the unit |

`tools/smoke-stub.sh` still uses `legacy/lane-b.sh` for the no-LTP deploy
smoke, so the script must keep working; only the scheduling path is retired.
Both `lane-b.sh` and `lane-b-stop.sh` require explicit split topology variables
(`TOPOLOGY_ROLE`, `TOPOLOGY_MASTER_HOST`, `TOPOLOGY_WORKER_HOST`,
`TOPOLOGY_CLIENT_HOST`) and refuse to run without them; see
`lane-b.env.example`. `tools/smoke-stub.sh` supplies a localhost topology
environment automatically.
