"""Execute a validated lane plan: build once, reuse the artifact, run waves.

Deploy modules follow the baseline split topology: every job allocates a
five-port block on the server host, starts the master+worker container there,
and runs the client/FUSE suite container on the control host. Source-only
modules (nextest, curvine-ci) run without a cluster.

* one build job per lane produces `build/dist`, which is published to the
  content-addressed cache (`orchestrator/artifact.py`);
* every other job gets a private writable copy of the cached dist mounted at
  `/workspace/build/dist` and runs with `SKIP_BUILD=1`;
* jobs run wave by wave with the plan's concurrency and module caps;
* one failing job does not stop the rest, and `lane.json` records every job.
"""

import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor

from orchestrator import artifact, lane, plan as lane_plan, scheduler
from orchestrator import split as split_mod
from orchestrator.backends.base import JobSpec

GREEN = lane.GREEN
# cvdeploy writes `passed` in run.json v3; the lane contract calls that
# `completed`. Normalizing here keeps lane.py frozen and lane.json in the
# vocabulary the docs and the exit-code rule use.
RUN_STATUS = {"passed": "completed"}
SAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")
# Named volumes keep the cargo registry and rustup home warm across lanes, as
# phase 1 did for the main lane. Docker seeds a fresh volume from the image, so
# the toolchain already in the image is not hidden; rustup then adds the pinned
# channel once instead of once per container.
CARGO_CACHE_VOLUME = "curvine-cvtest-cargo"
RUSTUP_CACHE_VOLUME = "curvine-cvtest-rustup"
CACHE_MOUNTS = (
    (CARGO_CACHE_VOLUME, "/root/.cargo/registry", False),
    (RUSTUP_CACHE_VOLUME, "/root/.rustup", False),
)
# The CSI module downloads its Go toolchain and modules from a base image that
# ships an older Go; these volumes keep both across lanes.
GO_MOD_CACHE_VOLUME = "curvine-cvtest-go-mod"
GO_BUILD_CACHE_VOLUME = "curvine-cvtest-go-build"
GO_CACHE_MOUNTS = (
    (GO_MOD_CACHE_VOLUME, "/go/pkg/mod", False),
    (GO_BUILD_CACHE_VOLUME, "/root/.cache/go-build", False),
)


class ExecutorError(Exception):
    pass


def exit_code(lane_doc):
    """0 for a green lane, 1 for anything else (usage errors are the CLI's)."""
    return 0 if lane_doc.get("status") in GREEN else 1


def _safe(value):
    return SAFE_RE.sub("-", value).strip("-")


def _chaos_instance_id(safe_id):
    value = "p2-chaos-%s" % safe_id
    if len(value) <= 32:
        return value
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:8]
    return "%s-%s" % (value[:23], digest)


def _dirty(repo):
    try:
        proc = subprocess.run(
            ["git", "-C", repo, "status", "--porcelain", "-uno"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
        )
    except OSError:
        return False
    return proc.returncode == 0 and bool(proc.stdout.strip())


def _rollup(jobs):
    statuses = [job["status"] for job in jobs]
    if not statuses:
        return "empty"
    if all(status in GREEN for status in statuses):
        return "known_failures" if "known_failures" in statuses else "completed"
    return "failed"


class Executor:
    def __init__(self, plan, root, backend, repo, cvtest, version,
                 lanes=None, log=None):
        self.plan = plan
        self.root = os.path.abspath(str(root))
        self.backend = backend
        self.repo = os.path.abspath(str(repo))
        self.cvtest = str(cvtest)
        self.version = version
        self.lanes = str(lanes) if lanes else os.path.join(str(cvtest), "lanes")
        self.log = log or (lambda message: print(message, flush=True))
        self.jobs = {job["id"]: job for job in plan["jobs"]}
        self.results = {}
        self.build_key = None
        self.cache_dir = None
        self.cache_hit = False
        self.dirty = False
        self.name_prefix = lane_plan.digest(plan)[:8]
        self.resources = dict(plan.get("resources") or {})
        self.split = None
        deploy_jobs = [job["id"] for job in plan["jobs"] if job.get("deploy")]
        try:
            split_config = split_mod.SplitConfig.from_env()
        except ValueError as exc:
            if deploy_jobs:
                raise ExecutorError(
                    "split topology is required for deploy jobs %s: %s"
                    % (", ".join(deploy_jobs), exc))
        else:
            try:
                self.split = split_mod.SplitCluster(
                    split_config, self.cvtest, log=self.log)
            except split_mod.SplitError as exc:
                raise ExecutorError(str(exc))

    def _limits(self):
        return {"memory": self.resources.get("memory"),
                "cpus": self.resources.get("cpus")}

    def _spec(self, **kwargs):
        spec = JobSpec(**kwargs)
        spec.mounts.extend(CACHE_MOUNTS)
        return spec

    def run(self):
        for job in self.plan["jobs"]:
            if not self._image(job):
                raise ExecutorError(
                    "plan has no image for job %r; rebuild it with --image"
                    % job["id"])
        if not os.path.isdir(self.repo):
            raise ExecutorError("repo directory does not exist: %s" % self.repo)
        commit = self.plan["revision"]["commit"]
        build = self.jobs.get("build")
        self.build_features = list(build.get("features") or []) if build else []
        if build is not None:
            self.build_key = artifact.cache_key(
                commit, self._image(build), build.get("targets") or [],
                self.build_features)
            self.cache_dir = artifact.cache_path(self.root, self.build_key)
        self.dirty = _dirty(self.repo)
        os.makedirs(self.root, exist_ok=True)
        if self.build_key:
            self.log("[cvtest] build cache %s" % self.build_key[:12])
        for index, batch in enumerate(scheduler.waves(self.plan), 1):
            self.log("[cvtest] wave %d: %s" % (index, " ".join(batch)))
            self._run_batch(batch)
        return self._write_lane()

    # -- scheduling -----------------------------------------------------

    def _run_batch(self, batch):
        workers = max(1, min(len(batch), self.plan.get("concurrency", 1)))
        if workers == 1:
            for job_id in batch:
                self._run_job(job_id)
            return
        with ThreadPoolExecutor(max_workers=workers) as pool:
            list(pool.map(self._run_job, batch))

    def _run_job(self, job_id):
        job = self.jobs[job_id]
        try:
            if job["kind"] == "build":
                self._run_build(job)
            else:
                self._run_suite(job)
        except (ExecutorError, OSError) as exc:
            self._record(job_id, "failed", str(exc))
            self.log("[cvtest] %s: %s" % (job_id, exc))

    # -- jobs -----------------------------------------------------------

    def _run_build(self, job):
        if artifact.is_hit(self.cache_dir) and self._cached_version_ok():
            self.cache_hit = True
            self._record("build", "completed", cached=True)
            self.log("[cvtest] build: cache hit, no container")
            return
        if artifact.is_hit(self.cache_dir):
            # A dist whose build-version does not name this commit/version
            # would fail cvdeploy's provenance check; rebuild over it.
            self.log("[cvtest] build: cached artifact provenance mismatch, rebuilding")
        image = self._image(job)
        targets = sorted(job.get("targets") or [])
        features = sorted(job.get("features") or [])
        # The build runs as root on a user-owned checkout, so git must be told
        # the tree is safe or build-version records commit=unknown.
        command = ("git config --global --add safe.directory /workspace"
                   " && make build")
        if targets or features:
            args = ["-p %s" % target for target in targets]
            if features:
                args.append("-f %s" % ",".join(features))
            command += " ARGS='%s'" % " ".join(args)
        log_path = os.path.join(self._job_dir(job), "work", "build.log")
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
        spec = self._spec(
            image=image,
            command=["bash", "-lc", command],
            mounts=[(self.repo, "/workspace", False)],
            privileged=False,
            fuse=False,
            timeout=int(job["budget"]),
            name=self._name(job),
            **self._limits(),
        )
        result = self.backend.run(spec, log_path=log_path)
        if result.timed_out:
            raise ExecutorError("build container timed out after %ds" % int(job["budget"]))
        if result.exit != 0:
            raise ExecutorError("build container exited %s" % result.exit)
        # Phase 1 refused to hand out a dist when the build rewrote tracked
        # files; without this check a dirty tree would be published as clean.
        if _dirty(self.repo):
            raise ExecutorError("build modified tracked files")
        src = os.path.join(self.repo, "build", "dist")
        if not os.path.isdir(src):
            raise ExecutorError("build produced no %s" % src)
        artifact.publish(src, self.cache_dir)
        meta = {
            "schema_version": artifact.SCHEMA_VERSION,
            "commit": self.plan["revision"]["commit"],
            "image": image,
            "targets": targets,
            "dirty": self.dirty,
        }
        if features:
            meta["features"] = features
        artifact.write_meta(self.cache_dir, meta)
        self.cache_hit = True
        self._record("build", "completed", cached=False)
        self.log("[cvtest] build: published %s" % self.cache_dir)

    def _run_suite(self, job):
        # nextest/curvine-ci are cluster-free source checks; every deploy
        # module must use the baseline server/client split.
        if job["module"] == "nextest":
            return self._run_nextest(job)
        if job["module"] == "curvine-ci":
            return self._run_curvine_ci(job)
        if job["module"] == "csi":
            return self._run_csi(job)
        if job["module"] == "perf":
            return self._run_perf(job)
        if job["module"] == "chaos":
            return self._run_chaos(job)
        if job["module"] not in ("ltp", "xfstests", "fuse"):
            # Fail loudly instead of feeding a module id to cvtest's LTP
            # runner, which would surface as a confusing container error.
            raise ExecutorError(
                "%s runner is not wired yet (M2)" % job["module"])
        if not self.cache_hit:
            raise ExecutorError("no cached build artifact; the build job did not complete")
        if self.split is None:
            raise ExecutorError(
                "split topology is required for deploy job %s" % job["id"])
        return self._run_suite_split(job)

    def _run_nextest(self, job):
        # nextest compiles tests from the checkout and needs no cluster, so it
        # runs without FUSE or a manifest. The container seeds run.json and
        # nextest_merge.py classifies failures against the known baseline.
        job_dir = self._job_dir(job)
        work = os.path.join(job_dir, "work")
        os.makedirs(work, exist_ok=True)
        safe_id = _safe(job["id"])
        shutil.rmtree(os.path.join(job_dir, safe_id), ignore_errors=True)
        budget = int(job["budget"])
        # Plan params are authoritative; the CVTEST_* variables stay as a local
        # escape hatch for a one-off run without regenerating the plan.
        params = job.get("params") or {}
        profile = (os.environ.get("CVTEST_NEXTEST_PROFILE")
                   or params.get("profile") or "ci-no-ufs")
        features = (os.environ.get("CVTEST_NEXTEST_FEATURES")
                    or params.get("features")
                    or "curvine-server/fault-injection")
        # Flaky timing tests are retried instead of being added to the
        # known-failure baseline; a real regression still fails both attempts.
        retries = (os.environ.get("CVTEST_NEXTEST_RETRIES")
                   or params.get("retries") or "0")
        spec = self._spec(
            image=self._image(job),
            command=["bash", "/lane/nextest_container.sh"],
            mounts=[
                (self.repo, "/workspace", False),
                (self.cvtest, "/cvtest", True),
                (self.lanes, "/lane", True),
                (job_dir, "/runs", False),
            ],
            env={
                "RUNS_DIR": "/runs",
                "RUN_ID": safe_id,
                "EXPECTED_COMMIT": self.plan["revision"]["commit"],
                "EXPECTED_VERSION": self.version,
                "NEXTEST_CONFIG": "/workspace/curvine-tests/regression/nextest.toml",
                "NEXTEST_PROFILE": profile,
                "NEXTEST_FEATURES": features,
                "NEXTEST_RETRIES": str(retries),
                # Leave the outer container time to report a timed-out run.
                "NEXTEST_TIMEOUT": str(max(budget - 120, 60)),
                "KNOWN_FAILURES": "/cvtest/config/known-failures.txt",
                "NEXTEST_SKIPS": "/cvtest/config/nextest-skips.txt",
                "IMAGE": self._image(job),
                "PYTHONUNBUFFERED": "1",
                "HOST_UID": str(os.getuid()),
                "HOST_GID": str(os.getgid()),
            },
            privileged=False,
            fuse=False,
            timeout=budget,
            name=self._name(job),
            **self._limits(),
        )
        result = self.backend.run(spec, log_path=os.path.join(work, "job.log"))
        if self._run_json(job_dir, safe_id) is not None:
            return
        detail = "exited %s" % result.exit
        if result.timed_out:
            detail = "timed out"
        if result.oom:
            detail += "; container was OOMKilled"
        raise ExecutorError("container %s without run.json" % detail)

    def _run_curvine_ci(self, job):
        # fmt/clippy read the checkout and need no cluster, so this job takes
        # the same cluster-free mounts as nextest. The gates run in one
        # container; each keeps its own log and exit code.
        job_dir = self._job_dir(job)
        work = os.path.join(job_dir, "work")
        os.makedirs(work, exist_ok=True)
        safe_id = _safe(job["id"])
        shutil.rmtree(os.path.join(job_dir, safe_id), ignore_errors=True)
        budget = int(job["budget"])
        params = job.get("params") or {}
        spec = self._spec(
            image=self._image(job),
            command=["bash", "/lane/curvine_ci_container.sh"],
            mounts=[
                (self.repo, "/workspace", False),
                (self.cvtest, "/cvtest", True),
                (self.lanes, "/lane", True),
                (job_dir, "/runs", False),
            ],
            env={
                "RUNS_DIR": "/runs",
                "RUN_ID": safe_id,
                "EXPECTED_COMMIT": self.plan["revision"]["commit"],
                "EXPECTED_VERSION": self.version,
                "CI_JOBS": (os.environ.get("CVTEST_CI_JOBS")
                            or params.get("jobs") or "4"),
                # Keep one hung gate from spending the whole job budget; the
                # outer container timeout still bounds the three gates.
                "CI_GATE_TIMEOUT": str(max(budget - 300, 120)),
                "IMAGE": self._image(job),
                "PYTHONUNBUFFERED": "1",
                "HOST_UID": str(os.getuid()),
                "HOST_GID": str(os.getgid()),
            },
            privileged=False,
            fuse=False,
            timeout=budget,
            name=self._name(job),
            **self._limits(),
        )
        result = self.backend.run(spec, log_path=os.path.join(work, "job.log"))
        if self._run_json(job_dir, safe_id) is not None:
            return
        detail = "exited %s" % result.exit
        if result.timed_out:
            detail = "timed out"
        if result.oom:
            detail += "; container was OOMKilled"
        raise ExecutorError("container %s without run.json" % detail)

    def _run_csi(self, job):
        # The CSI Go tests read the curvine-csi checkout; like curvine-ci they
        # need neither a cluster nor the Rust artifact.
        job_dir = self._job_dir(job)
        work = os.path.join(job_dir, "work")
        os.makedirs(work, exist_ok=True)
        safe_id = _safe(job["id"])
        shutil.rmtree(os.path.join(job_dir, safe_id), ignore_errors=True)
        budget = int(job["budget"])
        params = job.get("params") or {}
        race = os.environ.get("CVTEST_CSI_RACE") or params.get("race") or "0"
        env = {
            "RUNS_DIR": "/runs",
            "RUN_ID": safe_id,
            "EXPECTED_COMMIT": self.plan["revision"]["commit"],
            "EXPECTED_VERSION": self.version,
            "CSI_RACE": str(race),
            # Leave the outer container time to report a timed-out run.
            "CSI_GATE_TIMEOUT": str(max(budget - 120, 120)),
            "IMAGE": self._image(job),
            "PYTHONUNBUFFERED": "1",
            "HOST_UID": str(os.getuid()),
            "HOST_GID": str(os.getgid()),
        }
        for source, target in (("CVTEST_CSI_GOPROXY", "CSI_GOPROXY"),
                               ("CVTEST_CSI_GOTOOLCHAIN", "CSI_GOTOOLCHAIN")):
            value = os.environ.get(source)
            if value:
                env[target] = value
        spec = self._spec(
            image=self._image(job),
            command=["bash", "/lane/csi_container.sh"],
            mounts=[
                (self.repo, "/workspace", False),
                (self.cvtest, "/cvtest", True),
                (self.lanes, "/lane", True),
                (job_dir, "/runs", False),
            ],
            env=env,
            privileged=False,
            fuse=False,
            timeout=budget,
            name=self._name(job),
            **self._limits(),
        )
        spec.mounts.extend(GO_CACHE_MOUNTS)
        result = self.backend.run(spec, log_path=os.path.join(work, "job.log"))
        if self._run_json(job_dir, safe_id) is not None:
            return
        detail = "exited %s" % result.exit
        if result.timed_out:
            detail = "timed out"
        if result.oom:
            detail += "; container was OOMKilled"
        raise ExecutorError("container %s without run.json" % detail)

    def _run_perf(self, job):
        # perf deploys its own split cluster from the shared artifact and
        # records a report-only performance block; it never rebuilds.
        if not self.cache_hit:
            raise ExecutorError("no cached build artifact; the build job did not complete")
        if self.split is None:
            raise ExecutorError(
                "split topology is required for deploy job %s" % job["id"])
        return self._run_perf_split(job)

    def _run_chaos(self, job):
        # chaos injects into its own exclusive split cluster and writes a
        # separate chaos evidence block; it never rebuilds and never shares a
        # wave with another job.
        if not self.cache_hit:
            raise ExecutorError("no cached build artifact; the build job did not complete")
        if self.split is None:
            raise ExecutorError(
                "split topology is required for deploy job %s" % job["id"])
        return self._run_chaos_split(job)

    # -- split-host jobs ------------------------------------------------

    def _split_env(self):
        topology = self.split.config.topology("client")
        return {
            "TOPOLOGY_ROLE": "client",
            "TOPOLOGY_MASTER_HOST": topology["master_host"],
            "TOPOLOGY_WORKER_HOST": topology["worker_host"],
            "TOPOLOGY_CLIENT_HOST": topology["client_host"],
        }

    def _prepare_split_dirs(self, job_dir):
        roles = os.path.join(job_dir, "roles")
        shutil.rmtree(roles, ignore_errors=True)
        client_dist = os.path.join(roles, "client", "dist")
        server_dist = os.path.join(roles, "server", "dist")
        artifact.materialize(self.cache_dir, client_dist)
        artifact.materialize(self.cache_dir, server_dist)
        os.makedirs(os.path.join(roles, "client", "state"), exist_ok=True)
        os.makedirs(os.path.join(roles, "server", "state"), exist_ok=True)
        return roles, client_dist

    def _server_timeout(self, budget):
        return min(600, max(120, int(budget) - 60))

    def _run_suite_split(self, job):
        job_dir = self._job_dir(job)
        work = os.path.join(job_dir, "work")
        os.makedirs(work, exist_ok=True)
        safe_id = _safe(job["id"])
        shutil.rmtree(os.path.join(job_dir, safe_id), ignore_errors=True)
        shutil.rmtree(os.path.join(job_dir, "build-failure"), ignore_errors=True)
        roles, client_dist = self._prepare_split_dirs(job_dir)
        budget = int(job["budget"])
        ports, base = self.split.allocate_ports()
        try:
            self._write_manifest(job, os.path.join(work, "manifest.json"), ports=ports)
            topology = self.split.config.topology("client")
            limits = self._limits()
            started = time.time()
            try:
                server = self.split.server_up(
                    self._name(job), job_dir, self._image(job), limits,
                    "/runs/work/manifest.json", topology,
                    timeout=self._server_timeout(budget))
            except split_mod.SplitError as exc:
                self.log("[cvtest] split: server deploy failed for %s: %s"
                         % (job["id"], exc))
                self._write_split_server_failure(job, job_dir, safe_id, str(exc))
                return
            try:
                elapsed = int(time.time() - started)
                remaining = max(60, budget - elapsed)
                env = {
                    "MANIFEST": "/runs/work/manifest.json",
                    "RUNS_DIR": "/runs",
                    "RUN_ID": safe_id,
                    "LANE_NAME": "phase2-lane",
                    "SUITE": job["id"],
                    "SUITE_BUDGET": str(remaining),
                    "CONTAINER_BUDGET": str(remaining),
                    "EXPECTED_COMMIT": self.plan["revision"]["commit"],
                    "EXPECTED_VERSION": self.version,
                    "SKIP_BUILD": "1",
                    "KEEP_CLUSTER": "0",
                    "RUN_NEXTEST": "0",
                    "IMAGE": self._image(job),
                    "PYTHONUNBUFFERED": "1",
                    "HOST_UID": str(os.getuid()),
                    "HOST_GID": str(os.getgid()),
                }
                env.update(self._split_env())
                if (job["id"].startswith("xfstests:")
                        and os.environ.get("CVTEST_XFSTESTS_CONFIG")):
                    env["XFSTESTS_CONFIG"] = os.environ["CVTEST_XFSTESTS_CONFIG"]
                if (job["id"].startswith("ltp:")
                        and os.environ.get("CVTEST_LTP_CASES")):
                    env["CVTEST_LTP_CASES"] = os.environ["CVTEST_LTP_CASES"]
                spec = self._spec(
                    image=self._image(job),
                    command=["bash", "/lane/main_lane_container.sh"],
                    mounts=[
                        (self.repo, "/workspace", False),
                        (self.cvtest, "/cvtest", True),
                        (self.lanes, "/lane", True),
                        (job_dir, "/runs", False),
                        (client_dist, "/workspace/build/dist", False),
                        (os.path.join(roles, "client", "state"),
                         "/var/lib/curvine-cvtest", False),
                    ],
                    env=env,
                    privileged=True,
                    fuse=True,
                    timeout=remaining,
                    name=self._name(job),
                    **limits,
                )
                result = self.backend.run(
                    spec, log_path=os.path.join(work, "job.log"))
            finally:
                try:
                    self.split.server_down(server, topology)
                except Exception as exc:
                    self.log("[cvtest] split: server teardown failed for %s: %s"
                             % (job["id"], exc))
            self._merge_split_server_evidence(job_dir, safe_id)
            if self._run_json(job_dir, safe_id) is not None:
                return
            detail = "exited %s" % result.exit
            if result.timed_out:
                detail = "timed out"
            if result.oom:
                detail += "; container was OOMKilled"
            raise ExecutorError("container %s without run.json" % detail)
        finally:
            self.split.release_ports(base)

    def _write_profile_manifest(self, job, path, ports, safe_id):
        from lanes import profile_manifest
        try:
            data = profile_manifest.build(
                self.repo, self._image(job), "p2-perf-%s" % safe_id,
                "/curvine-fuse", ports=ports)
        except SystemExit as exc:
            raise ExecutorError("cannot build perf manifest: %s" % exc)
        data.setdefault("build", {})["dirty"] = self.dirty
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2)
            handle.write("\n")
        os.replace(tmp, path)

    def _run_perf_split(self, job):
        job_dir = self._job_dir(job)
        work = os.path.join(job_dir, "work")
        os.makedirs(work, exist_ok=True)
        safe_id = _safe(job["id"])
        shutil.rmtree(os.path.join(job_dir, safe_id), ignore_errors=True)
        shutil.rmtree(os.path.join(job_dir, "build-failure"), ignore_errors=True)
        roles, client_dist = self._prepare_split_dirs(job_dir)
        budget = int(job["budget"])
        params = job.get("params") or {}
        ports, base = self.split.allocate_ports()
        try:
            self._write_profile_manifest(
                job, os.path.join(work, "perf-manifest.json"), ports, safe_id)
            topology = self.split.config.topology("client")
            limits = self._limits()
            started = time.time()
            try:
                server = self.split.server_up(
                    self._name(job), job_dir, self._image(job), limits,
                    "/runs/work/perf-manifest.json", topology,
                    timeout=self._server_timeout(budget))
            except split_mod.SplitError as exc:
                self.log("[cvtest] split: server deploy failed for %s: %s"
                         % (job["id"], exc))
                self._write_split_server_failure(job, job_dir, safe_id, str(exc))
                return
            try:
                elapsed = int(time.time() - started)
                remaining = max(60, budget - elapsed)
                env = {
                    "RUNS_DIR": "/runs",
                    "RUN_ID": safe_id,
                    "EXPECTED_COMMIT": self.plan["revision"]["commit"],
                    "EXPECTED_VERSION": self.version,
                    "PERF_MANIFEST": "/runs/work/perf-manifest.json",
                    "PERF_TIMEOUT": str(max(remaining - 300, 300)),
                    "PERF_SMALL_FILE_COUNT": (os.environ.get("CVTEST_PERF_SMALL_FILE_COUNT")
                                              or params.get("small_file_count") or "5000"),
                    "PERF_THREADS": (os.environ.get("CVTEST_PERF_THREADS")
                                     or params.get("threads") or "40"),
                    "PERF_FIO_THREADS": (os.environ.get("CVTEST_PERF_FIO_THREADS")
                                         or params.get("fio_threads") or "16"),
                    "PERF_FIO_FILE_SIZE": (os.environ.get("CVTEST_PERF_FIO_FILE_SIZE")
                                           or params.get("fio_file_size") or ""),
                    "PERF_FIO_TIMEOUT": (os.environ.get("CVTEST_PERF_FIO_TIMEOUT")
                                         or params.get("fio_timeout") or ""),
                    "IMAGE": self._image(job),
                    "PYTHONUNBUFFERED": "1",
                    "HOST_UID": str(os.getuid()),
                    "HOST_GID": str(os.getgid()),
                }
                env.update(self._split_env())
                spec = self._spec(
                    image=self._image(job),
                    command=["bash", "/lane/perf_container.sh"],
                    mounts=[
                        (self.repo, "/workspace", False),
                        (self.cvtest, "/cvtest", True),
                        (self.lanes, "/lane", True),
                        (job_dir, "/runs", False),
                        (client_dist, "/workspace/build/dist", False),
                        (os.path.join(roles, "client", "state"),
                         "/var/lib/curvine-cvtest", False),
                    ],
                    env=env,
                    privileged=True,
                    fuse=True,
                    timeout=remaining,
                    name=self._name(job),
                    **limits,
                )
                result = self.backend.run(
                    spec, log_path=os.path.join(work, "job.log"))
            finally:
                try:
                    self.split.server_down(server, topology)
                except Exception as exc:
                    self.log("[cvtest] split: server teardown failed for %s: %s"
                             % (job["id"], exc))
            self._merge_split_server_evidence(job_dir, safe_id)
            if self._run_json(job_dir, safe_id) is not None:
                return
            detail = "exited %s" % result.exit
            if result.timed_out:
                detail = "timed out"
            if result.oom:
                detail += "; container was OOMKilled"
            raise ExecutorError("container %s without run.json" % detail)
        finally:
            self.split.release_ports(base)

    def _write_chaos_manifest(self, job, path, ports, base, safe_id):
        from lanes import profile_manifest
        try:
            data = profile_manifest.build(
                self.repo, self._image(job), _chaos_instance_id(safe_id),
                "/curvine-fuse", ports=ports)
        except SystemExit as exc:
            raise ExecutorError("cannot build chaos manifest: %s" % exc)
        data.setdefault("build", {})["dirty"] = self.dirty
        # token_file and control_port are cvtest control metadata. cvdeploy's
        # config patch writes only enabled/auth_token_env into Curvine TOML.
        data["fault_injection"] = {
            "enabled": True,
            "auth_token_env": "CURVINE_FAULT_TOKEN",
            "token_file": "/runs/work/chaos-token",
            "control_port": int(base) + 5,
        }
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2)
            handle.write("\n")
        os.replace(tmp, path)

    def _write_chaos_token(self, path):
        if os.path.exists(path):
            os.unlink(path)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(fd, (secrets.token_hex(32) + "\n").encode("ascii"))
            os.fsync(fd)
        finally:
            os.close(fd)
        os.chmod(path, 0o600)

    def _run_chaos_split(self, job):
        job_dir = self._job_dir(job)
        work = os.path.join(job_dir, "work")
        os.makedirs(work, exist_ok=True)
        safe_id = _safe(job["id"])
        shutil.rmtree(os.path.join(job_dir, safe_id), ignore_errors=True)
        shutil.rmtree(os.path.join(job_dir, "build-failure"), ignore_errors=True)
        token_path = os.path.join(work, "chaos-token")
        token_deleted = False
        budget = int(job["budget"])
        params = job.get("params") or {}
        scenario = job["id"].split(":", 1)[1]
        ports, base = self.split.allocate_ports()
        try:
            roles, client_dist = self._prepare_split_dirs(job_dir)
            self._write_chaos_token(token_path)
            self._write_chaos_manifest(
                job, os.path.join(work, "chaos-manifest.json"), ports, base, safe_id)
            topology = self.split.config.topology("client")
            limits = self._limits()
            started = time.time()
            try:
                server = self.split.server_up(
                    self._name(job), job_dir, self._image(job), limits,
                    "/runs/work/chaos-manifest.json", topology,
                    timeout=self._server_timeout(budget))
            except split_mod.SplitError as exc:
                self.log("[cvtest] split: server deploy failed for %s: %s"
                         % (job["id"], exc))
                self._write_split_server_failure(job, job_dir, safe_id, str(exc))
                return
            try:
                try:
                    starter = getattr(self.split, "start_control", None)
                    if starter is None:
                        raise split_mod.SplitError(
                            "split backend cannot start the chaos control helper")
                    starter(server, base + 5, token_path,
                            timeout=min(120, self._server_timeout(budget)))
                except split_mod.SplitError as exc:
                    raise ExecutorError(
                        "chaos control helper failed to start: %s" % exc)
                elapsed = int(time.time() - started)
                remaining = max(90, budget - elapsed)
                env = {
                    "RUNS_DIR": "/runs",
                    "RUN_ID": safe_id,
                    "EXPECTED_COMMIT": self.plan["revision"]["commit"],
                    "EXPECTED_VERSION": self.version,
                    "CHAOS_MANIFEST": "/runs/work/chaos-manifest.json",
                    "CHAOS_SCENARIO": scenario,
                    "CHAOS_SCENARIO_ID": job["id"],
                    "CHAOS_SCENARIO_TIMEOUT": str(max(remaining - 45, 60)),
                    "CHAOS_CONTROL_HOST": topology["master_host"],
                    "CHAOS_CONTROL_PORT": str(base + 5),
                    "CHAOS_MASTER_WEB_PORT": str(ports["web"]),
                    "CHAOS_WORKER_WEB_PORT": str(ports["web"] + 1),
                    "CHAOS_TOKEN_FILE": "/runs/work/chaos-token",
                    "CHAOS_SCENARIO_SEED": (os.environ.get("CVTEST_CHAOS_SEED")
                                            or params.get("seed") or "20261221"),
                    "IMAGE": self._image(job),
                    "PYTHONUNBUFFERED": "1",
                    "HOST_UID": str(os.getuid()),
                    "HOST_GID": str(os.getgid()),
                }
                env.update(self._split_env())
                spec = self._spec(
                    image=self._image(job),
                    command=["bash", "/lane/chaos_container.sh"],
                    mounts=[
                        (self.repo, "/workspace", False),
                        (self.cvtest, "/cvtest", True),
                        (self.lanes, "/lane", True),
                        (job_dir, "/runs", False),
                        (client_dist, "/workspace/build/dist", False),
                        (os.path.join(roles, "client", "state"),
                         "/var/lib/curvine-cvtest", False),
                    ],
                    env=env,
                    privileged=True,
                    fuse=True,
                    timeout=remaining,
                    name=self._name(job),
                    **limits,
                )
                result = self.backend.run(
                    spec, log_path=os.path.join(work, "job.log"))
            finally:
                try:
                    self.split.server_down(server, topology)
                except Exception as exc:
                    self.log("[cvtest] split: server teardown failed for %s: %s"
                             % (job["id"], exc))
                try:
                    if os.path.exists(token_path):
                        os.unlink(token_path)
                    token_deleted = True
                except OSError as exc:
                    self.log("[cvtest] chaos: cannot remove token file: %s" % exc)
            self._merge_split_server_evidence(job_dir, safe_id)
            if self._run_json(job_dir, safe_id) is not None:
                return
            detail = "exited %s" % result.exit
            if result.timed_out:
                detail = "timed out"
            if result.oom:
                detail += "; container was OOMKilled"
            raise ExecutorError("container %s without run.json" % detail)
        finally:
            if not token_deleted:
                try:
                    if os.path.exists(token_path):
                        os.unlink(token_path)
                except OSError:
                    pass
            self.split.release_ports(base)

    def _copy_split_server_logs(self, job_dir, run_dir):
        roles = os.path.join(job_dir, "roles", "server")
        if not os.path.isdir(roles):
            return []
        files = []
        for name in ("deploy.log", "teardown.log", "chaos-control.log", "chaos-events.jsonl"):
            path = os.path.join(roles, name)
            if os.path.isfile(path):
                files.append((path, name))
        state_dir = os.path.join(roles, "state")
        if os.path.isdir(state_dir):
            for instance in sorted(os.listdir(state_dir)):
                instance_dir = os.path.join(state_dir, instance)
                if not os.path.isdir(instance_dir):
                    continue
                cluster = os.path.join(instance_dir, "cluster.json")
                if os.path.isfile(cluster):
                    files.append((cluster, os.path.join(instance, "cluster.json")))
                logs_dir = os.path.join(instance_dir, "logs")
                if os.path.isdir(logs_dir):
                    for name in sorted(os.listdir(logs_dir)):
                        path = os.path.join(logs_dir, name)
                        if os.path.isfile(path):
                            files.append((path, os.path.join(instance, "logs", name)))
        copied = []
        for source, relative in files:
            dest = os.path.join(run_dir, "logs", "server", relative)
            try:
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                shutil.copy2(source, dest)
            except OSError as exc:
                self.log("[cvtest] split: cannot copy server log %s: %s" % (source, exc))
                continue
            copied.append("logs/server/" + relative.replace(os.sep, "/"))
        return copied

    def _write_split_server_failure(self, job, job_dir, safe_id, message):
        from lanes import run_json_seed
        run_dir = os.path.join(job_dir, safe_id)
        os.makedirs(run_dir, exist_ok=True)
        artifacts = self._copy_split_server_logs(job_dir, run_dir)
        short = message if len(message) <= 600 else message[-600:]
        data = run_json_seed.build(
            safe_id, self.plan["revision"]["commit"], self._image(job),
            self.version, status="deploy_failed",
            message="split server deploy failed: %s" % short)
        data["artifacts"] = artifacts
        path = os.path.join(run_dir, "run.json")
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2)
            handle.write("\n")
        os.replace(tmp, path)

    def _merge_split_server_evidence(self, job_dir, safe_id):
        run_dir = os.path.join(job_dir, safe_id)
        if not os.path.isdir(run_dir):
            return
        artifacts = self._copy_split_server_logs(job_dir, run_dir)
        if not artifacts:
            return
        path = os.path.join(run_dir, "run.json")
        if not os.path.isfile(path):
            return
        try:
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
            if not isinstance(data, dict):
                return
            existing = data.get("artifacts")
            existing = list(existing) if isinstance(existing, list) else []
            for relative in artifacts:
                if relative not in existing:
                    existing.append(relative)
            data["artifacts"] = existing
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump(data, handle, indent=2)
                handle.write("\n")
            os.replace(tmp, path)
        except (OSError, ValueError) as exc:
            self.log("[cvtest] split: cannot update run.json artifacts: %s" % exc)

    def _write_manifest(self, job, path, ports=None):
        # Reuse the phase 1 manifest so cvdeploy sees the same shape it always
        # has; the executor only fills in where the artifact came from.
        from lanes import main_lane
        try:
            data = main_lane.build_manifest(
                {"instance": "m1-lane", "image": self._image(job)},
                self.plan["revision"]["commit"], self.version, "unknown")
        except main_lane.LaneError as exc:
            raise ExecutorError(str(exc))
        data["build"]["dirty"] = self.dirty
        if ports:
            data["ports"] = dict(ports)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2)
            handle.write("\n")
        os.replace(tmp, path)

    # -- evidence -------------------------------------------------------

    def _run_json(self, job_dir, safe_id):
        for path in (os.path.join(job_dir, safe_id, "run.json"),
                     os.path.join(job_dir, "build-failure", "run.json")):
            if os.path.isfile(path):
                return path
        return None

    def _write_lane(self):
        entries = []
        for job in self.plan["jobs"]:
            if job["kind"] == "build":
                continue
            path = self._run_json(self._job_dir(job), _safe(job["id"]))
            if path:
                entries.append((job["id"], path))
        jobs = []
        if entries:
            # lane.aggregate keeps the input order, so names are re-attached
            # from the plan instead of guessed from the evidence directory.
            try:
                aggregated = lane.aggregate([path for _job_id, path in entries])
            except (OSError, ValueError) as exc:
                raise ExecutorError("cannot aggregate run.json evidence: %s" % exc)
            for (job_id, _path), job in zip(entries, aggregated["jobs"]):
                job["name"] = job_id
                job["status"] = RUN_STATUS.get(job["status"], job["status"])
                jobs.append(job)
        covered = {job["name"] for job in jobs}
        for job in self.plan["jobs"]:
            if job["id"] in covered:
                continue
            record = self.results.get(job["id"], {
                "status": "failed", "reason": "not run"})
            entry = {"name": job["id"], "status": record["status"]}
            for key in ("reason", "cached"):
                if key in record:
                    entry[key] = record[key]
            jobs.append(entry)
        jobs.sort(key=lambda item: [
            index for index, job in enumerate(self.plan["jobs"])
            if job["id"] == item["name"]][0])
        document = {
            "schema_version": lane.SCHEMA_VERSION,
            "status": _rollup(jobs),
            "jobs": jobs,
        }
        path = os.path.join(self.root, "lane.json")
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(document, handle, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(tmp, path)
        self.log("[cvtest] lane %s jobs=%d (%s)"
                 % (document["status"], len(jobs), path))
        return document

    # -- helpers --------------------------------------------------------

    def _record(self, job_id, status, reason=None, cached=None):
        record = {"status": status}
        if reason:
            record["reason"] = reason
        if cached is not None:
            record["cached"] = cached
        self.results[job_id] = record

    def _image(self, job):
        return job.get("image") or self.plan.get("image")

    def _cached_version_ok(self):
        """True when the cached dist's build-version names this run's commit."""
        path = os.path.join(self.cache_dir, "dist", "build-version")
        fields = {}
        try:
            with open(path, "r", encoding="utf-8") as handle:
                for line in handle:
                    key, sep, value = line.rstrip("\n").partition("=")
                    if sep:
                        fields[key] = value
        except OSError:
            return False
        commit = fields.get("commit", "")
        expected = self.plan["revision"]["commit"]
        return (fields.get("package_version") == self.version
                and bool(commit) and expected.startswith(commit))

    def _job_dir(self, job):
        # The directory must be safe as a docker -v source: a ':' in an s3
        # style id (ltp:fsx) would split the mount spec into three fields.
        return os.path.join(self.root, "jobs", _safe(job["id"]))

    def _name(self, job):
        return "cvtest-%s-%s" % (self.name_prefix, _safe(job["id"]))
