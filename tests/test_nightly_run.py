import contextlib
import importlib.util
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
COMMIT = "d" * 40
IMAGE = "curvine/curvine-tests@sha256:" + "e" * 64


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


nightly = load("nightly_run", ROOT / "tools" / "nightly" / "run.py")


def make_repo(directory, name="head.txt"):
    repo = Path(directory) / "repo"
    repo.mkdir()
    env = ["git", "-C", str(repo), "-c", "user.email=t@example.com",
           "-c", "user.name=t"]
    subprocess.run(env[:3] + ["init", "-q"], check=True)
    (repo / name).write_text("one\n")
    subprocess.run(env[:3] + ["add", name], check=True)
    subprocess.run(env + ["commit", "-qm", "init"], check=True)
    subprocess.run(env[:3] + ["branch", "-M", "main"], check=True)
    return repo


def make_commit(repo, name, text="two\n"):
    env = ["git", "-C", str(repo), "-c", "user.email=t@example.com",
           "-c", "user.name=t"]
    (Path(repo) / name).write_text(text)
    subprocess.run(env[:3] + ["add", name], check=True)
    subprocess.run(env + ["commit", "-qm", "change " + name], check=True)


class RepoStateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = make_repo(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_head_and_clean(self):
        self.assertEqual(len(nightly.repo_head(str(self.repo))), 40)
        nightly.require_clean(str(self.repo))

    def test_dirty_repo_is_rejected(self):
        (self.repo / "head.txt").write_text("two\n")
        with self.assertRaises(nightly.NightlyError) as raised:
            nightly.require_clean(str(self.repo))
        self.assertIn("uncommitted", str(raised.exception))

    def test_missing_repo_is_rejected(self):
        with self.assertRaises(nightly.NightlyError):
            nightly.repo_head(str(Path(self.tmp.name) / "absent"))


class PrepareTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.origin = make_repo(self.tmp.name)
        self.clone = Path(self.tmp.name) / "clone"
        subprocess.run(["git", "clone", "--quiet", str(self.origin),
                        str(self.clone)], check=True)

    def tearDown(self):
        self.tmp.cleanup()

    def test_fetch_moves_clone_to_remote_tip(self):
        make_commit(self.origin, "two.txt")
        tip = nightly.repo_head(str(self.origin))
        nightly.prepare_repo(str(self.clone), True, "main", "origin")
        self.assertEqual(nightly.repo_head(str(self.clone)), tip)

    def test_no_fetch_keeps_clone_tip(self):
        before = nightly.repo_head(str(self.clone))
        make_commit(self.origin, "two.txt")
        nightly.prepare_repo(str(self.clone), False, "main", "origin")
        self.assertEqual(nightly.repo_head(str(self.clone)), before)

    def test_fetch_refuses_local_commits(self):
        make_commit(self.clone, "local.txt")
        with self.assertRaises(nightly.NightlyError) as raised:
            nightly.prepare_repo(str(self.clone), True, "main", "origin")
        self.assertIn("local commit", str(raised.exception))

    def test_invalid_branch_name_is_rejected(self):
        with self.assertRaises(nightly.NightlyError) as raised:
            nightly.prepare_repo(str(self.clone), True, "bad..branch", "origin")
        self.assertIn("invalid branch", str(raised.exception))

    def test_unknown_remote_branch_is_rejected(self):
        with self.assertRaises(nightly.NightlyError):
            nightly.prepare_repo(str(self.clone), True, "missing", "origin")


class CommandTest(unittest.TestCase):
    def test_plan_env_binds_head_and_toggles(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = make_repo(tmp)
            head = nightly.repo_head(str(repo))
            env = nightly.plan_env(str(repo), IMAGE, "ltp:fsx", False, True,
                                   True, 2)
        self.assertEqual(env["COMMIT"], head)
        self.assertEqual(env["IMAGE"], IMAGE)
        self.assertEqual(env["SUITES"], "ltp:fsx")
        self.assertEqual(env["RUN_NEXTEST"], "0")
        self.assertEqual(env["RUN_PERF"], "1")
        self.assertEqual(env["RUN_CURVINE_CI"], "1")
        self.assertEqual(env["RUN_CSI"], "1")
        self.assertEqual(env["CONCURRENCY"], "2")

    def test_plan_env_disables_csi_when_requested(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = make_repo(tmp)
            env = nightly.plan_env(str(repo), IMAGE, "ltp:fsx", True, True,
                                   True, 2, csi=False)
        self.assertEqual(env["RUN_CSI"], "0")

    def test_lane_command_shape(self):
        cmd = nightly.lane_command(Path("/runs/plan.json"), Path("/runs/night"))
        self.assertEqual(cmd[-6:], ["lane", "run", "--plan",
                                    "/runs/plan.json", "--runs", "/runs/night"])
        self.assertTrue(cmd[0].endswith("/cvtest"))

    def test_report_invokes_aggregate_render_validate(self):
        ok = SimpleNamespace(returncode=0, stdout="", stderr="")
        with mock.patch.object(nightly.subprocess, "run", return_value=ok) as run:
            report, meta = nightly.run_report(Path("/runs/night"))
        self.assertEqual(report, Path("/runs/night/public-report.md"))
        self.assertEqual(meta, Path("/runs/night/public-report.json"))
        scripts = [Path(call.args[0][1]).name for call in run.call_args_list]
        self.assertEqual(scripts, ["aggregate_runs.py", "render_public_report.py",
                                   "render_public_report.py"])
        self.assertEqual(run.call_args_list[2].args[0][-2:],
                         ["--validate", "/runs/night/public-report.md"])

    def test_report_failure_surfaces(self):
        bad = SimpleNamespace(returncode=1, stdout="", stderr="no run.json")
        with mock.patch.object(nightly.subprocess, "run", return_value=bad):
            with self.assertRaises(nightly.NightlyError) as raised:
                nightly.run_report(Path("/runs/night"))
        self.assertIn("no run.json", str(raised.exception))


class PruneTest(unittest.TestCase):
    def test_keeps_newest_and_shared_dirs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("20261201T000000Z", "20261202T000000Z",
                         "20261203T000000Z"):
                (root / name).mkdir()
            (root / "build-cache").mkdir()
            (root / "manual").mkdir()
            (root / "notes.txt").write_text("x\n")
            removed = nightly.prune_runs(root, 2)
            self.assertEqual(removed, ["20261201T000000Z"])
            self.assertEqual(sorted(p.name for p in root.iterdir()), [
                "20261202T000000Z", "20261203T000000Z", "build-cache",
                "manual", "notes.txt"])


class MainTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = make_repo(self.tmp.name)
        self.clone = Path(self.tmp.name) / "clone"
        subprocess.run(["git", "clone", "--quiet", str(self.repo),
                        str(self.clone)], check=True)
        self.runs = Path(self.tmp.name) / "night"
        self.runs.mkdir()
        (self.runs / "jobs").mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def call(self, *extra, csi=False):
        argv = ["--repo", str(self.repo), "--image", IMAGE,
                "--runs", str(self.runs), "--no-nextest", "--no-perf",
                "--no-curvine-ci"]
        if not csi:
            argv.append("--no-csi")
        argv.extend(extra)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = nightly.main(argv)
        return code, out.getvalue(), err.getvalue()

    def fake_run(self, lane):
        def run(cmd, **kwargs):
            if cmd[0] == "git":
                out = COMMIT if "rev-parse" in cmd else ""
                return SimpleNamespace(returncode=0, stdout=out + "\n", stderr="")
            return lane
        return run

    def test_happy_path_writes_plan_and_summary(self):
        lane = SimpleNamespace(returncode=0)
        with mock.patch.object(nightly.subprocess, "run",
                               side_effect=self.fake_run(lane)), \
             mock.patch.object(nightly, "run_report",
                               return_value=(self.runs / "public-report.md",
                                             self.runs / "public-report.json")):
            code, _, err = self.call()
        self.assertEqual(code, 0)
        self.assertIn("jobs=%d" % (len(nightly.nightly_plan.DEFAULT_SUITES) + 1),
                      err)
        plan = json.loads((self.runs / "plan.json").read_text())
        self.assertEqual(plan["revision"]["commit"], COMMIT)
        summary = json.loads((self.runs / "nightly.json").read_text())
        self.assertEqual(summary["lane_rc"], 0)
        self.assertEqual(summary["report_rc"], 0)

    def test_csi_module_is_included_unless_disabled(self):
        lane = SimpleNamespace(returncode=0)
        with mock.patch.dict(os.environ, {"RUN_CSI": "1"}), \
             mock.patch.object(nightly.subprocess, "run",
                               side_effect=self.fake_run(lane)), \
             mock.patch.object(nightly, "run_report",
                               return_value=(self.runs / "public-report.md",
                                             self.runs / "public-report.json")):
            code, _, err = self.call(csi=True)
        self.assertEqual(code, 0)
        self.assertIn("jobs=%d" % (len(nightly.nightly_plan.DEFAULT_SUITES) + 2),
                      err)
        plan = json.loads((self.runs / "plan.json").read_text())
        self.assertIn("csi", [job["id"] for job in plan["jobs"]])

    def test_build_cache_is_shared_between_nights(self):
        lane = SimpleNamespace(returncode=0)
        with mock.patch.object(nightly.subprocess, "run",
                               side_effect=self.fake_run(lane)), \
             mock.patch.object(nightly, "run_report",
                               return_value=(self.runs / "public-report.md",
                                             self.runs / "public-report.json")):
            code, _, _ = self.call()
        self.assertEqual(code, 0)
        cache = self.runs / "build-cache"
        self.assertTrue(cache.is_symlink())
        self.assertEqual(os.path.realpath(cache),
                         os.path.realpath(Path(self.tmp.name) / "build-cache"))

    def test_existing_build_cache_is_not_replaced(self):
        cache = self.runs / "build-cache"
        cache.mkdir()
        (cache / "keep").write_text("x\n")
        lane = SimpleNamespace(returncode=0)
        with mock.patch.object(nightly.subprocess, "run",
                               side_effect=self.fake_run(lane)), \
             mock.patch.object(nightly, "run_report",
                               return_value=(self.runs / "public-report.md",
                                             self.runs / "public-report.json")):
            code, _, _ = self.call()
        self.assertEqual(code, 0)
        self.assertFalse(cache.is_symlink())
        self.assertTrue((cache / "keep").exists())

    def test_old_runs_are_pruned_under_runs_root(self):
        for stamp in ("20261201T000000Z", "20261202T000000Z",
                      "20261203T000000Z", "20261204T000000Z"):
            (self.runs / stamp).mkdir()
        lane = SimpleNamespace(returncode=0)
        argv = ["--repo", str(self.repo), "--image", IMAGE,
                "--no-nextest", "--no-perf", "--no-curvine-ci"]
        with mock.patch.dict(os.environ, {"RUNS_ROOT": str(self.runs)}), \
             mock.patch.object(nightly.subprocess, "run",
                               side_effect=self.fake_run(lane)), \
             mock.patch.object(nightly, "run_report",
                               return_value=(self.runs / "public-report.md",
                                             self.runs / "public-report.json")):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), \
                    contextlib.redirect_stderr(err):
                code = nightly.main(argv)
        self.assertEqual(code, 0, err.getvalue())
        kept = sorted(p.name for p in self.runs.iterdir()
                      if nightly.RUN_DIR_RE.fullmatch(p.name))
        self.assertEqual(len(kept), 3)
        self.assertIn("20261203T000000Z", kept)
        self.assertIn("20261204T000000Z", kept)
        self.assertNotIn("20261201T000000Z", kept)
        self.assertIn("pruned 2 old run(s)", err.getvalue())

    def test_lane_failure_is_returned_and_report_kept(self):
        lane = SimpleNamespace(returncode=1)
        with mock.patch.object(nightly.subprocess, "run",
                               side_effect=self.fake_run(lane)), \
             mock.patch.object(nightly, "run_report",
                               return_value=(self.runs / "public-report.md",
                                             self.runs / "public-report.json")):
            code, _, _ = self.call()
        self.assertEqual(code, 1)
        summary = json.loads((self.runs / "nightly.json").read_text())
        self.assertEqual(summary["lane_rc"], 1)

    def test_report_failure_does_not_mask_green_lane(self):
        lane = SimpleNamespace(returncode=0)
        with mock.patch.object(nightly.subprocess, "run",
                               side_effect=self.fake_run(lane)), \
             mock.patch.object(nightly, "run_report",
                               side_effect=nightly.NightlyError("bad report")):
            code, _, err = self.call()
        self.assertEqual(code, 2)
        self.assertIn("bad report", err)

    def test_fetch_updates_the_planned_commit(self):
        make_commit(self.repo, "two.txt")
        tip = nightly.repo_head(str(self.repo))
        lane = SimpleNamespace(returncode=0)
        real = subprocess.run

        def fake(cmd, **kwargs):
            if cmd[0] == "git":
                return real(cmd, **kwargs)
            return lane

        with mock.patch.object(nightly.subprocess, "run", side_effect=fake), \
             mock.patch.object(nightly, "run_report",
                               return_value=(self.runs / "public-report.md",
                                             self.runs / "public-report.json")):
            code, _, err = self.call("--repo", str(self.clone), "--fetch")
        self.assertEqual(code, 0, err)
        plan = json.loads((self.runs / "plan.json").read_text())
        self.assertEqual(plan["revision"]["commit"], tip)
        summary = json.loads((self.runs / "nightly.json").read_text())
        self.assertTrue(summary["fetched"])
        self.assertEqual(summary["branch"], "origin/main")

    def test_missing_image_is_rejected(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = nightly.main(["--repo", str(self.repo), "--runs", str(self.runs)])
        self.assertEqual(code, 2)
        self.assertIn("IMAGE is required", err.getvalue())

    def test_missing_repo_is_rejected(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = nightly.main(["--image", IMAGE])
        self.assertEqual(code, 2)
        self.assertIn("REPO_DIR is required", err.getvalue())

    def test_dirty_repo_is_rejected_before_running(self):
        (self.repo / "head.txt").write_text("dirty\n")
        calls = []
        real = subprocess.run

        def spy(cmd, **kwargs):
            calls.append(cmd)
            return real(cmd, **kwargs)

        with mock.patch.object(nightly.subprocess, "run", side_effect=spy):
            code, _, err = self.call()
        self.assertEqual(code, 2)
        self.assertIn("uncommitted", err)
        self.assertFalse(any(str(cmd[0]).endswith("/cvtest") for cmd in calls))


if __name__ == "__main__":
    unittest.main()
