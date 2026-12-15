"""Command line: python3 -m cvdeploy <doctor|up|status|down|clean|run|record-build-failure> ..."""

import argparse
import json
import os
import sys

from . import lifecycle, runner
from . import manifest as manifest_mod
from .manifest import ManifestError
from .result import now_iso


def _load(path):
    try:
        return manifest_mod.load(path)
    except ManifestError as exc:
        for error in exc.errors:
            print("manifest: %s" % error, file=sys.stderr)
        return None, None


def _failure_exit(exc):
    return 2 if exc.phase == "preflight" else 1


def _log_for(path):
    return lifecycle._Log(path)


def _topology(args):
    from .contract import normalize_topology

    try:
        return normalize_topology(
            role=getattr(args, "role", None),
            master_host=getattr(args, "master_host", None),
            worker_host=getattr(args, "worker_host", None),
            client_host=getattr(args, "client_host", None),
            server_host=getattr(args, "server_host", None),
        )
    except ValueError as exc:
        print("topology: %s" % exc, file=sys.stderr)
        raise SystemExit(2)


def _add_topology_args(parser):
    parser.add_argument("--role", required=True, choices=("server", "client"),
                        help="baseline split role: master+worker server or FUSE client")
    parser.add_argument("--server-host",
                        help="shorthand for --master-host and --worker-host on one host")
    parser.add_argument("--master-host")
    parser.add_argument("--worker-host")
    parser.add_argument("--client-host")


def _default_log(data):
    return os.path.join(data["instance"]["work_dir"], "deploy.log")


def cmd_doctor(args):
    data, ports = _load(args.manifest)
    if data is None:
        return 2
    topology = _topology(args)
    ok, reason, message = lifecycle.host_checks(data, ports, topology)
    report = {
        "ok": ok,
        "reason": reason,
        "message": message,
        "ports": ports,
        "instance_id": data["instance"]["id"],
        "checked_at": now_iso(),
    }
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print("instance: %s" % report["instance_id"])
        print("ports: %s" % ", ".join("%s=%d" % item for item in sorted(ports.items())))
        print("host: %s%s" % ("ok" if ok else "FAILED", "" if ok else " (%s: %s)" % (reason, message)))
    return 0 if ok else 2


def cmd_up(args):
    data, ports = _load(args.manifest)
    if data is None:
        return 2
    topology = _topology(args)
    log = _log_for(args.log or _default_log(data))
    try:
        cluster = lifecycle.up(data, ports, log, topology=topology)
    except lifecycle.DeployFailure as exc:
        print("up failed: %s" % exc, file=sys.stderr)
        return _failure_exit(exc)
    print("state: %s" % cluster.get("state"))
    print("cluster: %s" % lifecycle.instance_paths(data)["cluster"])
    return 0


def cmd_status(args):
    data, ports = _load(args.manifest)
    if data is None:
        return 2
    topology = _topology(args)
    result = lifecycle.status(data, ports, topology)
    if args.json:
        print(json.dumps(result, indent=2))
        return 0
    recorded = result["recorded"]
    print("recorded: %s" % (recorded.get("state") if recorded else "absent"))
    if recorded and recorded.get("failure"):
        failure = recorded["failure"]
        print("failure: %s/%s %s" % (failure["phase"], failure["reason"], failure["message"]))
    observed = result["observed"]
    for proc in observed["processes"]:
        print("process: %s pid=%d alive=%s comm=%s" % (
            proc["name"], proc["pid"], proc["alive"], proc["comm"] or "?"
        ))
    for name, reachable in sorted(observed["endpoints"].items()):
        print("endpoint: %s reachable=%s" % (name, reachable))
    print("mount: present=%s" % observed["mount"])
    return 0


def cmd_down(args):
    data, _ = _load(args.manifest)
    if data is None:
        return 2
    topology = _topology(args)
    log = _log_for(args.log or _default_log(data))
    try:
        cleanup = lifecycle.down(data, log, topology)
    except lifecycle.DeployFailure as exc:
        print("down failed: %s" % exc, file=sys.stderr)
        return _failure_exit(exc)
    print(json.dumps(cleanup, indent=2))
    return 1 if cleanup["processes_left"] or cleanup["mounts_left"] else 0


def cmd_clean(args):
    data, _ = _load(args.manifest)
    if data is None:
        return 2
    topology = _topology(args)
    log = _log_for(args.log or _default_log(data))
    try:
        cleanup = lifecycle.clean(data, log, topology)
    except lifecycle.DeployFailure as exc:
        print("clean failed: %s" % exc, file=sys.stderr)
        return _failure_exit(exc)
    print(json.dumps(cleanup, indent=2))
    return 0 if cleanup["state_removed"] else 1


def cmd_run(args):
    topology = _topology(args)
    try:
        code, result, run_dir = runner.run(
            args.manifest,
            args.suite,
            cvtest_bin=args.cvtest_bin,
            runs_dir=args.runs_dir,
            keep_cluster=args.keep_cluster,
            run_id=args.run_id,
            suite_deadline=args.suite_deadline,
            topology=topology,
        )
    except ManifestError as exc:
        for error in exc.errors:
            print("manifest: %s" % error, file=sys.stderr)
        return 2
    print("status: %s" % result["status"])
    if result["failure_attribution"]:
        failure = result["failure_attribution"]
        print("failure: %s/%s %s" % (failure["phase"], failure["reason"], failure["message"]))
    print("run: %s" % os.path.join(run_dir, "run.json"))
    return code


def cmd_record_build_failure(args):
    try:
        code, result, run_dir = runner.record_build_failure(
            args.manifest,
            args.run_dir,
            reason=args.reason,
            message=args.message,
            build_exit_code=args.build_exit_code,
            started_at=args.started_at,
            finished_at=args.finished_at,
            build_log=args.build_log,
            build_version=args.build_version,
            cvtest_bin=args.cvtest_bin,
        )
    except ManifestError as exc:
        for error in exc.errors:
            print("manifest: %s" % error, file=sys.stderr)
        return 2
    print("status: %s" % result["status"])
    print("run: %s" % os.path.join(run_dir, "run.json"))
    return code


def build_parser():
    parser = argparse.ArgumentParser(prog="cvdeploy", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    doctor = sub.add_parser("doctor", help="validate the manifest and host prerequisites")
    doctor.add_argument("--manifest", required=True)
    doctor.add_argument("--json", action="store_true")
    _add_topology_args(doctor)
    doctor.set_defaults(func=cmd_doctor)

    up = sub.add_parser("up", help="deploy the cluster and wait for readiness")
    up.add_argument("--manifest", required=True)
    up.add_argument("--log")
    _add_topology_args(up)
    up.set_defaults(func=cmd_up)

    status = sub.add_parser("status", help="compare recorded state with observed state")
    status.add_argument("--manifest", required=True)
    status.add_argument("--json", action="store_true")
    _add_topology_args(status)
    status.set_defaults(func=cmd_status)

    down = sub.add_parser("down", help="stop processes and unmount")
    down.add_argument("--manifest", required=True)
    down.add_argument("--log")
    _add_topology_args(down)
    down.set_defaults(func=cmd_down)

    clean = sub.add_parser("clean", help="down, then remove the work_dir")
    clean.add_argument("--manifest", required=True)
    clean.add_argument("--log")
    _add_topology_args(clean)
    clean.set_defaults(func=cmd_clean)

    run = sub.add_parser("run", help="deploy, run one suite, tear down, write run.json")
    run.add_argument("--manifest", required=True)
    run.add_argument("--suite", required=True)
    run.add_argument("--cvtest-bin", default="cvtest")
    run.add_argument("--runs-dir")
    run.add_argument("--run-id", help="use this run directory name instead of a new timestamp")
    run.add_argument("--keep-cluster", action="store_true")
    run.add_argument("--suite-deadline", type=int, default=0,
                     help="epoch seconds after which runltp is stopped (0 = none)")
    _add_topology_args(run)
    run.set_defaults(func=cmd_run)

    failed = sub.add_parser(
        "record-build-failure",
        help="write a build_failed run.json without deploying",
    )
    failed.add_argument("--manifest", required=True)
    failed.add_argument("--run-dir", required=True)
    failed.add_argument("--reason", choices=runner.BUILD_FAILURE_REASONS, default="build_failed")
    failed.add_argument("--message")
    failed.add_argument("--build-exit-code", type=int, default=1)
    failed.add_argument("--started-at")
    failed.add_argument("--finished-at")
    failed.add_argument("--build-log")
    failed.add_argument("--build-version")
    failed.add_argument("--cvtest-bin", default="cvtest")
    failed.set_defaults(func=cmd_record_build_failure)
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
