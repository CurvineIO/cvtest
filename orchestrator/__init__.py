"""Phase 2 orchestration: tool modules, lane plans and scheduling.

The container lane keeps its per-suite `run.json` contract; this package adds
the plan that a lane is built from and, since M1, the executor and backends
that build once into `orchestrator/artifact.py` and run the plan's waves.
"""
