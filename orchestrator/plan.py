"""Lane plan v1: build, validate and canonicalize `plan.json`.

The plan is the contract between the agent/scheduler and the lane runner. It is
deterministic: the same inputs produce byte-identical JSON, so a plan digest
identifies the night's work. Container execution itself lands in M1.
"""

import hashlib
import json
import re

from orchestrator import modules as registry_mod

SCHEMA_VERSION = 1
BUILD_BUDGET = 3600
MAX_CONCURRENCY = 32
COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
JOB_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._:-]{0,63}$")
# cvdeploy records the image in run.json and only accepts a digest, so a tag
# here would fail deep inside the first container.
IMAGE_RE = re.compile(r"^(sha256:[0-9a-f]{64}|[^\s@]+@sha256:[0-9a-f]{64})$")
KINDS = ("build", "suite", "test", "perf", "chaos")
# Docker --memory/--cpus spellings, kept narrow so a typo fails in the plan
# instead of at `docker run`.
MEMORY_RE = re.compile(r"^[0-9]+[bkmg]?$")
CPUS_RE = re.compile(r"^[0-9]+(\.[0-9]+)?$")


def build_plan(registry, modules, suites=None, commit="", repo="",
               image=None, concurrency=2, resources=None, scenarios=None):
    """Plan one lane: a shared build job, then each selected module's jobs."""
    names = registry_mod.select(registry, modules)
    chosen = registry_mod.select_suites(registry, names, suites)
    chosen_scenarios = registry_mod.select_scenarios(registry, names, scenarios)
    targets = sorted({target for name in names for target in registry[name]["build"]})
    features = sorted({
        feature for name in names
        for feature in (registry[name].get("build_features") or [])
    })
    jobs = []
    if targets or features:
        build_job = {
            "id": "build",
            "kind": "build",
            "module": None,
            "deploy": False,
            "depends_on": [],
            "budget": BUILD_BUDGET,
            "max_parallel": 1,
            "image": image,
        }
        if targets:
            build_job["targets"] = targets
        if features:
            build_job["features"] = features
        jobs.append(build_job)
    for name in names:
        module = registry[name]
        job_image = module.get("image") or image
        depends_on = ["build"] if registry_mod.needs_build(module) else []
        # Module parameters travel with the job so the executor never guesses
        # a profile or feature set; absent params stay out of the job.
        job_params = dict(module.get("params") or {})
        if module["kind"] == "suite":
            for suite in chosen[name]:
                job = {
                    "id": suite,
                    "kind": "suite",
                    "module": name,
                    "deploy": module["deploy"],
                    "depends_on": list(depends_on),
                    "budget": registry_mod.suite_budget(module, suite),
                    "max_parallel": module["max_parallel"],
                    "image": job_image,
                }
                if job_params:
                    job["params"] = job_params
                jobs.append(job)
        elif module["kind"] == "chaos":
            for scenario in chosen_scenarios[name]:
                params = dict(job_params)
                params["scenario"] = scenario
                jobs.append({
                    "id": "%s:%s" % (name, scenario),
                    "kind": "chaos",
                    "module": name,
                    "deploy": module["deploy"],
                    "depends_on": list(depends_on),
                    "budget": registry_mod.scenario_budget(module, scenario),
                    "max_parallel": module["max_parallel"],
                    "image": job_image,
                    "params": params,
                })
        else:
            job = {
                "id": name,
                "kind": module["kind"],
                "module": name,
                "deploy": module["deploy"],
                "depends_on": list(depends_on),
                "budget": module["budget"],
                "max_parallel": module["max_parallel"],
                "image": job_image,
            }
            if job_params:
                job["params"] = job_params
            jobs.append(job)
    revision = {"commit": commit}
    if repo:
        revision["repo"] = repo
    return {
        "schema_version": SCHEMA_VERSION,
        "revision": revision,
        "image": image,
        "concurrency": concurrency,
        "modules": names,
        "jobs": jobs,
        **({"resources": resources} if resources else {}),
    }


def _positive_int(value):
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _has_cycle(deps):
    state = {}

    def visit(node):
        mark = state.get(node, 0)
        if mark == 1:
            return True
        if mark == 2:
            return False
        state[node] = 1
        for dep in deps.get(node, ()):
            if dep in deps and visit(dep):
                return True
        state[node] = 2
        return False

    return any(visit(node) for node in deps if state.get(node, 0) == 0)


def validate(data, registry=None):
    """Return a list of contract errors; an empty list means the plan is valid."""
    errors = []

    def bad(message):
        errors.append(message)

    if not isinstance(data, dict):
        return ["plan must be a JSON object"]
    if data.get("schema_version") != SCHEMA_VERSION:
        bad("schema_version must be %d" % SCHEMA_VERSION)

    revision = data.get("revision")
    if not isinstance(revision, dict):
        bad("revision must be an object")
    else:
        commit = revision.get("commit")
        if not (isinstance(commit, str) and COMMIT_RE.match(commit)):
            bad("revision.commit must be 40 lowercase hex characters")
        repo = revision.get("repo")
        if repo is not None and not (isinstance(repo, str) and repo):
            bad("revision.repo must be a non-empty string when present")

    image = data.get("image")
    if image is not None:
        if not (isinstance(image, str) and image):
            bad("image must be a non-empty string or null")
        elif not IMAGE_RE.match(image):
            bad("image must be pinned by sha256 digest "
                "(<ref>@sha256:<64 hex> or sha256:<64 hex>)")

    concurrency = data.get("concurrency")
    if not (_positive_int(concurrency) and concurrency <= MAX_CONCURRENCY):
        bad("concurrency must be an integer in 1..%d" % MAX_CONCURRENCY)

    resources = data.get("resources")
    if resources is not None:
        if not isinstance(resources, dict):
            bad("resources must be an object")
        else:
            unknown = set(resources) - {"memory", "cpus"}
            if unknown:
                bad("resources has unknown keys: %s" % ", ".join(sorted(unknown)))
            memory = resources.get("memory")
            if memory is not None and not (
                    isinstance(memory, str) and MEMORY_RE.match(memory)
                    and int(memory.rstrip("bkmg")) > 0):
                bad("resources.memory must look like '8g', '512m' or '1073741824'")
            cpus = resources.get("cpus")
            if cpus is not None and not (
                    isinstance(cpus, str) and CPUS_RE.match(cpus)
                    and float(cpus) > 0):
                bad("resources.cpus must be a positive number like '4' or '1.5'")

    modules = data.get("modules")
    if not (isinstance(modules, list) and modules
            and all(isinstance(name, str) and name for name in modules)):
        bad("modules must be a non-empty list of strings")
        modules = []
    elif len(set(modules)) != len(modules):
        bad("modules must not repeat")
    if registry is not None:
        for name in modules:
            if name not in registry:
                bad("unknown module %r" % name)

    jobs = data.get("jobs")
    if not (isinstance(jobs, list) and jobs):
        return errors + ["jobs must be a non-empty list"]

    seen = set()
    deps = {}
    build_jobs = 0
    covered = set()
    for index, job in enumerate(jobs):
        label = "jobs[%d]" % index
        if not isinstance(job, dict):
            bad("%s must be an object" % label)
            continue
        job_id = job.get("id")
        if not (isinstance(job_id, str) and JOB_ID_RE.match(job_id)):
            bad("%s.id is invalid" % label)
            continue
        label = "job %r" % job_id
        if job_id in seen:
            bad("%s is duplicated" % label)
            continue
        seen.add(job_id)
        kind = job.get("kind")
        if kind not in KINDS:
            bad("%s.kind must be one of %s" % (label, ", ".join(KINDS)))
        module = job.get("module")
        if kind == "build":
            build_jobs += 1
            if job_id != "build":
                bad("%s: the build job id must be 'build'" % label)
            if module is not None:
                bad("%s: the build job takes no module" % label)
            if job.get("depends_on") != []:
                bad("%s: the build job must not depend on anything" % label)
            targets = job.get("targets")
            if targets is not None and not (
                    isinstance(targets, list) and targets
                    and all(isinstance(item, str) and item for item in targets)):
                bad("%s.targets must be a non-empty list of strings" % label)
            features = job.get("features")
            if features is not None and not (
                    isinstance(features, list) and features
                    and all(isinstance(item, str)
                            and registry_mod.FEATURE_RE.match(item)
                            for item in features)):
                bad("%s.features must be a non-empty list of valid feature names"
                    % label)
        else:
            if not (isinstance(module, str) and module):
                bad("%s.module must be a non-empty string" % label)
            elif module not in modules:
                bad("%s.module %r is not in the plan's modules" % (label, module))
            else:
                covered.add(module)
                if registry is not None and module not in registry:
                    bad("%s.module %r is not registered" % (label, module))
            if kind == "suite":
                if not (isinstance(job_id, str) and job_id.startswith(str(module) + ":")):
                    bad("%s: a suite job id must look like 'tool:name'" % label)
                if registry is not None and isinstance(module, str) and module in registry:
                    if job_id not in registry_mod.declared_suites(registry[module]):
                        bad("%s is not declared by module %r" % (label, module))
            elif kind == "chaos":
                prefix = str(module) + ":"
                scenario = job_id[len(prefix):] if (
                    isinstance(job_id, str) and job_id.startswith(prefix)) else ""
                if not scenario or not registry_mod.SCENARIO_RE.match(scenario):
                    bad("%s: a chaos job id must look like 'tool:scenario'" % label)
                elif registry is not None and isinstance(module, str) and module in registry:
                    if scenario not in registry_mod.declared_scenarios(registry[module]):
                        bad("%s is not a declared scenario of module %r" % (label, module))
        if not isinstance(job.get("deploy"), bool):
            bad("%s.deploy must be a boolean" % label)
        if not _positive_int(job.get("budget")):
            bad("%s.budget must be a positive integer" % label)
        if not _positive_int(job.get("max_parallel")):
            bad("%s.max_parallel must be a positive integer" % label)
        job_image = job.get("image")
        if job_image is not None:
            if not (isinstance(job_image, str) and job_image):
                bad("%s.image must be a non-empty string or null" % label)
            elif not IMAGE_RE.match(job_image):
                bad("%s.image must be pinned by sha256 digest" % label)
        job_params = job.get("params")
        if job_params is not None:
            if not isinstance(job_params, dict):
                bad("%s.params must be an object" % label)
            else:
                for key, value in job_params.items():
                    if not (isinstance(key, str)
                            and registry_mod.PARAM_KEY_RE.match(key)):
                        bad("%s.params key %r is invalid" % (label, key))
                    if not (isinstance(value, str) and value):
                        bad("%s.params[%r] must be a non-empty string"
                            % (label, key))
        depends_on = job.get("depends_on")
        if not (isinstance(depends_on, list)
                and all(isinstance(dep, str) for dep in depends_on)):
            bad("%s.depends_on must be a list of job ids" % label)
            depends_on = []
        if job_id in depends_on:
            bad("%s depends on itself" % label)
        deps[job_id] = depends_on

    if build_jobs > 1:
        bad("the plan needs at most one build job, found %d" % build_jobs)
    if registry is not None:
        build_modules = [name for name in modules
                         if name in registry and registry_mod.needs_build(registry[name])]
        if build_modules and build_jobs == 0:
            bad("the plan needs one build job for modules: %s"
                % ", ".join(build_modules))
        if build_jobs:
            for job in jobs:
                if not isinstance(job, dict) or job.get("kind") == "build":
                    continue
                job_id = job.get("id")
                module = job.get("module")
                if (isinstance(module, str) and module in registry
                        and registry_mod.needs_build(registry[module])
                        and job_id in deps and "build" not in deps[job_id]):
                    bad("job %r must depend on the build job" % job_id)
    for job_id, depends_on in deps.items():
        for dep in depends_on:
            if dep not in seen:
                bad("job %r depends on unknown job %r" % (job_id, dep))
    if deps and _has_cycle(deps):
        bad("job dependencies contain a cycle")
    for name in modules:
        if name not in covered:
            bad("module %r has no job in the plan" % name)
    return errors


def dumps(data):
    """Canonical JSON: sorted keys, stable indentation, trailing newline."""
    return json.dumps(data, indent=2, sort_keys=True) + "\n"


def digest(data):
    return hashlib.sha256(dumps(data).encode("utf-8")).hexdigest()


def load(path):
    with open(str(path), "r", encoding="utf-8") as handle:
        return json.load(handle)
