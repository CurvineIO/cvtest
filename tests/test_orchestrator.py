import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from orchestrator import lane, modules, plan, scheduler

ROOT = Path(__file__).resolve().parent.parent
COMMIT = "a" * 40
REGISTRY = modules.load_registry(ROOT)


def make_plan(module_names=("ltp",), suites=None, **kwargs):
    return plan.build_plan(
        REGISTRY, list(module_names), suites, kwargs.get("commit", COMMIT),
        repo=kwargs.get("repo", ""), image=kwargs.get("image"),
        concurrency=kwargs.get("concurrency", 2),
        resources=kwargs.get("resources"))


class RegistryTest(unittest.TestCase):
    def test_the_phase_one_tools_and_phase_two_suite_tools_are_registered(self):
        self.assertEqual(sorted(REGISTRY),
                         ["chaos", "csi", "curvine-ci", "fuse", "ltp", "nextest",
                          "perf", "pjdfstest", "xfstests"])

    def test_csi_is_a_cluster_free_test_module(self):
        module = REGISTRY["csi"]
        self.assertEqual(module["kind"], "test")
        self.assertFalse(module["deploy"])
        self.assertEqual(module["build"], [])
        self.assertEqual(module["params"], {"race": "0"})
        self.assertEqual(module["budget"], 600)
        self.assertEqual(module["max_parallel"], 1)

    def test_csi_plans_one_source_only_job_without_a_build_job(self):
        data = make_plan(("csi",))
        self.assertEqual([job["id"] for job in data["jobs"]], ["csi"])
        job = data["jobs"][0]
        self.assertEqual(job["kind"], "test")
        self.assertEqual(job["module"], "csi")
        self.assertFalse(job["deploy"])
        self.assertEqual(job["budget"], 600)
        self.assertEqual(job["depends_on"], [])
        self.assertEqual(job["params"], {"race": "0"})
        self.assertEqual(plan.validate(data, REGISTRY), [])

    def test_csi_does_not_wait_for_the_build_job_of_other_modules(self):
        data = make_plan(("csi", "ltp"), suites=["ltp:posix-cv-smoke"])
        by_id = {job["id"]: job for job in data["jobs"]}
        self.assertEqual(by_id["csi"]["depends_on"], [])
        self.assertEqual(by_id["ltp:posix-cv-smoke"]["depends_on"], ["build"])
        self.assertEqual(plan.validate(data, REGISTRY), [])
        self.assertIn("csi", scheduler.waves(data)[0])

    def test_curvine_ci_plans_one_cluster_free_test_job(self):
        data = make_plan(("curvine-ci",))
        self.assertEqual([job["id"] for job in data["jobs"]],
                         ["build", "curvine-ci"])
        self.assertEqual(data["jobs"][0]["targets"], ["core"])
        job = data["jobs"][1]
        self.assertEqual(job["kind"], "test")
        self.assertFalse(job["deploy"])
        self.assertEqual(job["budget"], 3600)
        self.assertEqual(plan.validate(data, REGISTRY), [])

    def test_module_params_travel_with_the_job(self):
        # The executor must not guess a profile: plan params carry it.
        data = make_plan(("nextest", "curvine-ci", "perf"))
        by_id = {job["id"]: job for job in data["jobs"]}
        self.assertEqual(by_id["nextest"]["params"],
                         {"profile": "ci-no-ufs",
                          "features": "curvine-server/fault-injection"})
        self.assertEqual(by_id["curvine-ci"]["params"], {"jobs": "4"})
        self.assertEqual(by_id["perf"]["params"],
                         {"small_file_count": "5000", "threads": "40",
                          "fio_threads": "16", "fio_file_size": "1G",
                          "fio_timeout": "0"})
        self.assertNotIn("params", by_id["build"])
        self.assertEqual(plan.validate(data, REGISTRY), [])

    def test_ltp_suites_match_the_current_nightly_plan(self):
        self.assertEqual(REGISTRY["ltp"]["suites"], [
            "ltp:posix-cv-smoke", "ltp:fs_perms_simple", "ltp:fsx",
            "ltp:fs_bind", "ltp:smoketest", "ltp:io", "ltp:fs-jfs",
            "ltp:syscalls-jfs"])

    def test_extra_suites_run_only_when_requested(self):
        self.assertEqual(REGISTRY["ltp"]["extra_suites"], ["ltp:env-probe"])
        default = modules.select_suites(REGISTRY, ["ltp"], None)
        self.assertNotIn("ltp:env-probe", default["ltp"])
        chosen = modules.select_suites(REGISTRY, ["ltp"], ["ltp:env-probe"])
        self.assertEqual(chosen["ltp"], ["ltp:env-probe"])

    def test_unknown_module_is_rejected(self):
        with self.assertRaises(modules.ContractError):
            modules.select(REGISTRY, ["nope"])

    def test_an_invalid_module_file_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "bad", "module.json")
            os.makedirs(os.path.dirname(path))
            Path(path).write_text('{"schema_version": 1}', encoding="utf-8")
            with self.assertRaises(modules.ContractError):
                modules.load_module(path)

    def test_invalid_module_params_are_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "bad", "module.json")
            os.makedirs(os.path.dirname(path))
            Path(path).write_text(json.dumps({
                "schema_version": 1, "module": "bad", "kind": "test",
                "runner": "x", "deploy": False, "build": ["core"],
                "params": {"jobs": 4}, "budget": 10, "max_parallel": 1}),
                encoding="utf-8")
            with self.assertRaises(modules.ContractError):
                modules.load_module(path)

    def test_only_test_modules_may_declare_an_empty_build_list(self):
        base = {"schema_version": 1, "module": "bad", "runner": "x",
                "deploy": False, "build": [], "budget": 10, "max_parallel": 1}
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "bad", "module.json")
            os.makedirs(os.path.dirname(path))
            Path(path).write_text(json.dumps(dict(base, kind="test")),
                                  encoding="utf-8")
            self.assertEqual(modules.load_module(path)["build"], [])
            Path(path).write_text(json.dumps(dict(base, kind="suite",
                                                   suites=["bad:x"])),
                                  encoding="utf-8")
            with self.assertRaises(modules.ContractError):
                modules.load_module(path)


class PlanTest(unittest.TestCase):
    def test_the_same_inputs_produce_the_same_plan(self):
        first = make_plan(("ltp", "nextest", "perf"))
        second = make_plan(("perf", "nextest", "ltp"))
        self.assertEqual(plan.dumps(first), plan.dumps(second))
        self.assertEqual(plan.digest(first), plan.digest(second))

    def test_one_suite_plan_builds_then_runs_that_suite(self):
        data = make_plan(suites=["ltp:posix-cv-smoke"])
        self.assertEqual([job["id"] for job in data["jobs"]],
                         ["build", "ltp:posix-cv-smoke"])
        suite = data["jobs"][1]
        self.assertEqual(suite["depends_on"], ["build"])
        self.assertEqual(suite["budget"], 1800)
        self.assertTrue(suite["deploy"])
        self.assertEqual(plan.validate(data, REGISTRY), [])

    def test_an_extra_suite_plans_only_when_requested(self):
        data = make_plan(suites=["ltp:env-probe"])
        self.assertEqual([job["id"] for job in data["jobs"]],
                         ["build", "ltp:env-probe"])
        self.assertEqual(data["jobs"][1]["budget"], 600)
        self.assertEqual(plan.validate(data, REGISTRY), [])

    def test_the_nightly_plan_has_build_plus_ten_jobs(self):
        data = make_plan(("ltp", "nextest", "perf"))
        self.assertEqual(data["modules"], ["ltp", "nextest", "perf"])
        self.assertEqual(len(data["jobs"]), 11)
        self.assertEqual(data["jobs"][0]["targets"], ["core", "fuse"])
        by_id = {job["id"]: job for job in data["jobs"]}
        self.assertEqual(by_id["nextest"]["kind"], "test")
        self.assertEqual(by_id["nextest"]["budget"], 7200)
        self.assertFalse(by_id["nextest"]["deploy"])
        self.assertEqual(by_id["perf"]["kind"], "perf")
        self.assertTrue(by_id["perf"]["deploy"])
        self.assertEqual(plan.validate(data, REGISTRY), [])

    def test_a_suite_needs_its_module(self):
        with self.assertRaises(modules.ContractError):
            make_plan(("nextest",), suites=["ltp:fsx"])

    def test_the_plan_image_is_carried_to_every_job(self):
        data = make_plan(("ltp", "perf"), image="registry/curvine-test:1")
        self.assertEqual(data["image"], "registry/curvine-test:1")
        for job in data["jobs"]:
            self.assertEqual(job["image"], "registry/curvine-test:1")

    def test_a_module_can_pin_its_own_image(self):
        registry = copy.deepcopy(REGISTRY)
        module_image = "registry/xfstests@sha256:" + "b" * 64
        registry["xfstests"]["image"] = module_image
        data = plan.build_plan(
            registry, ["xfstests"], None, COMMIT,
            image="registry/base@sha256:" + "a" * 64, concurrency=2)
        by_id = {job["id"]: job for job in data["jobs"]}
        self.assertEqual(by_id["build"]["image"], "registry/base@sha256:" + "a" * 64)
        self.assertEqual(by_id["xfstests:generic"]["image"], module_image)
        self.assertEqual(plan.validate(data, registry), [])

    def test_a_tagged_module_image_is_rejected(self):
        registry = copy.deepcopy(REGISTRY)
        registry["xfstests"]["image"] = "registry/xfstests:latest"
        data = plan.build_plan(
            registry, ["xfstests"], None, COMMIT,
            image="registry/base@sha256:" + "a" * 64, concurrency=2)
        errors = plan.validate(data, registry)
        self.assertTrue(any("digest" in error for error in errors), errors)

    def test_repo_is_optional_but_kept_when_given(self):
        self.assertNotIn("repo", make_plan()["revision"])
        self.assertEqual(make_plan(repo="CurvineIO/curvine")["revision"]["repo"],
                         "CurvineIO/curvine")


class ValidateTest(unittest.TestCase):
    def setUp(self):
        self.data = make_plan(("ltp", "nextest", "perf"))

    def errors(self, mutate):
        data = copy.deepcopy(self.data)
        mutate(data)
        return plan.validate(data, REGISTRY)

    def test_bad_commit(self):
        self.assertTrue(self.errors(
            lambda data: data["revision"].update(commit="abc")))

    def test_a_tagged_image_is_rejected(self):
        # cvdeploy only accepts digest-pinned images; catch it at plan time
        # instead of inside the first container.
        def tag_image(data):
            data["image"] = "registry/curvine-test:1"
            for job in data["jobs"]:
                if job["image"] is None:
                    job["image"] = "registry/curvine-test:1"

        errors = self.errors(tag_image)
        self.assertTrue(any("digest" in error for error in errors), errors)

    def test_duplicate_job_id(self):
        self.assertTrue(self.errors(
            lambda data: data["jobs"][2].update(id=data["jobs"][1]["id"])))

    def test_unknown_dependency(self):
        self.assertTrue(self.errors(
            lambda data: data["jobs"][1].update(depends_on=["ghost"])))

    def test_self_dependency(self):
        def mutate(data):
            target = data["jobs"][1]["id"]
            data["jobs"][1]["depends_on"] = [target]
        self.assertTrue(self.errors(mutate))

    def test_dependency_cycle(self):
        def mutate(data):
            first, second = data["jobs"][1]["id"], data["jobs"][2]["id"]
            data["jobs"][1]["depends_on"] = [second]
            data["jobs"][2]["depends_on"] = [first]
        self.assertTrue(self.errors(mutate))

    def test_zero_budget_is_rejected(self):
        self.assertTrue(self.errors(
            lambda data: data["jobs"][1].update(budget=0)))

    def test_bad_concurrency(self):
        self.assertTrue(self.errors(
            lambda data: data.update(concurrency=0)))

    def test_resource_limits_are_carried_and_validated(self):
        data = make_plan(resources={"memory": "8g", "cpus": "1.5"})
        self.assertEqual(data["resources"], {"memory": "8g", "cpus": "1.5"})
        self.assertEqual(plan.validate(data, REGISTRY), [])
        self.assertNotIn("resources", make_plan())

    def test_bad_resources_are_rejected(self):
        for resources in ({"memory": "8G"}, {"memory": "big"},
                          {"memory": 0}, {"cpus": "0"}, {"cpus": "fast"},
                          {"swap": "1g"}, ["8g"]):
            with self.subTest(resources=resources):
                self.assertTrue(self.errors(
                    lambda data, value=resources: data.update(resources=value)))

    def test_unknown_module_listed(self):
        self.assertTrue(self.errors(
            lambda data: data["modules"].append("ghost")))

    def test_suite_outside_its_module(self):
        self.assertTrue(self.errors(
            lambda data: data["jobs"][1].update(id="ltp:nope")))

    def test_the_build_job_must_not_depend_on_anything(self):
        self.assertTrue(self.errors(
            lambda data: data["jobs"][0].update(depends_on=["nextest"])))

    def test_exactly_one_build_job(self):
        self.assertTrue(self.errors(
            lambda data: data.update(
                jobs=[job for job in data["jobs"] if job["kind"] != "build"])))

    def test_a_build_module_job_must_depend_on_the_build_job(self):
        def mutate(data):
            for job in data["jobs"]:
                if job["kind"] != "build":
                    job["depends_on"] = []
                    break
        self.assertTrue(self.errors(mutate))

    def test_two_build_jobs_are_rejected(self):
        def mutate(data):
            extra = copy.deepcopy(data["jobs"][0])
            extra["id"] = "build2"
            data["jobs"].append(extra)
        errors = self.errors(mutate)
        self.assertTrue(any("at most one build job" in error
                            for error in errors), errors)

    def test_a_module_without_jobs_is_rejected(self):
        def mutate(data):
            data["jobs"] = [job for job in data["jobs"]
                            if job.get("module") != "nextest"]
        self.assertTrue(self.errors(mutate))

    def test_bad_job_params_are_rejected(self):
        def bad_key(data):
            nextest = [job for job in data["jobs"]
                       if job["id"] == "nextest"][0]
            nextest["params"] = {"Bad-Key": "x"}
        self.assertTrue(self.errors(bad_key))

        def bad_value(data):
            nextest = [job for job in data["jobs"]
                       if job["id"] == "nextest"][0]
            nextest["params"] = {"profile": 4}
        self.assertTrue(self.errors(bad_value))

        def not_an_object(data):
            nextest = [job for job in data["jobs"]
                       if job["id"] == "nextest"][0]
            nextest["params"] = ["profile"]
        self.assertTrue(self.errors(not_an_object))


class SchedulerTest(unittest.TestCase):
    def test_build_starts_first_and_every_job_runs_once(self):
        data = make_plan(("ltp", "nextest", "perf"))
        waves = scheduler.waves(data)
        self.assertEqual(waves[0], ["build"])
        flat = [job for batch in waves for job in batch]
        self.assertEqual(len(flat), len(data["jobs"]))
        self.assertEqual(len(set(flat)), len(flat))
        for batch in waves:
            self.assertLessEqual(len(batch), data["concurrency"])

    def test_module_caps_limit_a_batch_and_perf_runs_alone(self):
        data = make_plan(("ltp", "nextest", "perf"), concurrency=8)
        waves = scheduler.waves(data)
        self.assertEqual(waves[1], [
            "ltp:posix-cv-smoke", "ltp:fs_perms_simple", "nextest"])
        for batch in waves:
            if "perf" in batch:
                self.assertEqual(batch, ["perf"])

    def test_perf_is_not_batched_with_correctness_jobs(self):
        data = make_plan(("xfstests", "nextest", "perf"),
                         suites=["xfstests:generic"], concurrency=2)
        waves = scheduler.waves(data)
        self.assertEqual(waves[1], ["nextest", "xfstests:generic"])
        self.assertEqual(waves[2], ["perf"])

    def test_a_cycle_is_refused(self):
        data = make_plan()
        first = data["jobs"][1]["id"]
        data["jobs"][1]["depends_on"] = [first]
        with self.assertRaises(ValueError):
            scheduler.waves(data)


class LaneReportTest(unittest.TestCase):
    def write_run(self, root, name, status, **fields):
        path = Path(root) / name / "run.json"
        path.parent.mkdir(parents=True)
        payload = {"status": status}
        payload.update(fields)
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def test_failed_run_turns_the_lane_red(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.write_run(tmp, "a", "completed", suite="s1")
            self.write_run(tmp, "b", "known_failures", suite="s2")
            self.write_run(tmp, "c", "deploy_failed", suite="s3")
            data = lane.aggregate(lane.find_runs(tmp))
        self.assertEqual(data["status"], "failed")
        self.assertEqual([job["name"] for job in data["jobs"]], ["a", "b", "c"])

    def test_known_failures_only_stay_green(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.write_run(tmp, "a", "completed")
            self.write_run(tmp, "b", "known_failures")
            data = lane.aggregate(lane.find_runs(tmp))
        self.assertEqual(data["status"], "known_failures")

    def test_nested_run_directories_are_found(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.write_run(tmp, "lane/run-a", "completed")
            self.assertEqual(len(lane.find_runs(tmp)), 1)


class CliTest(unittest.TestCase):
    def cvtest(self, *args):
        return subprocess.run(
            [sys.executable, str(ROOT / "cvtest")] + list(args),
            cwd=str(ROOT), capture_output=True, text=True)

    def test_plan_emits_reproducible_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = os.path.join(tmp, "plan1.json")
            second = os.path.join(tmp, "plan2.json")
            for out in (first, second):
                proc = self.cvtest(
                    "plan", "--module", "ltp", "--suite", "ltp:posix-cv-smoke",
                    "--commit", COMMIT, "--out", out)
                self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(Path(first).read_text(), Path(second).read_text())
            data = json.loads(Path(first).read_text())
            self.assertEqual(len(data["jobs"]), 2)
            check = self.cvtest("plan", "--check", first)
            self.assertEqual(check.returncode, 0, check.stderr)

    def test_plan_rejects_a_short_commit(self):
        proc = self.cvtest("plan", "--module", "ltp", "--commit", "abc")
        self.assertEqual(proc.returncode, 2)

    def test_plan_carries_resource_limits(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "plan.json")
            proc = self.cvtest(
                "plan", "--module", "ltp", "--suite", "ltp:posix-cv-smoke",
                "--commit", COMMIT, "--memory", "8g", "--cpus", "1.5",
                "--out", out)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            data = json.loads(Path(out).read_text())
            self.assertEqual(data["resources"], {"memory": "8g", "cpus": "1.5"})
            bad = self.cvtest("plan", "--module", "ltp", "--commit", COMMIT,
                              "--memory", "lots")
            self.assertEqual(bad.returncode, 2)

    def test_lane_run_dry_run_prints_waves(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "plan.json")
            self.assertEqual(self.cvtest(
                "plan", "--module", "ltp", "--suite", "ltp:posix-cv-smoke",
                "--commit", COMMIT, "--out", out).returncode, 0)
            dry = self.cvtest("lane", "run", "--plan", out, "--dry-run")
            self.assertEqual(dry.returncode, 0, dry.stderr)
            self.assertIn("wave 1: build", dry.stdout)
            real = self.cvtest("lane", "run", "--plan", out)
            self.assertEqual(real.returncode, 2)

    def test_lane_report_writes_the_aggregate(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "runs" / "run-a"
            run_dir.mkdir(parents=True)
            (run_dir / "run.json").write_text(
                json.dumps({"status": "completed", "suite": "s"}), encoding="utf-8")
            out = os.path.join(tmp, "lane.json")
            proc = self.cvtest("lane", "report", "--runs",
                               str(Path(tmp) / "runs"), "--out", out)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(json.loads(Path(out).read_text())["status"],
                             "completed")


if __name__ == "__main__":
    unittest.main()
