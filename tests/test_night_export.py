import importlib.util
import io
import json
import os
import tarfile
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
STAMP = "20261213T183326Z"
DATE = "2026-12-13"


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


fetch = load("fetch_night", ROOT / "tools" / "nightly" / "fetch_night.py")
publish = load("publish_night", ROOT / "tools" / "nightly" / "publish_night.py")


def make_night(root, stamp=STAMP, report_rc=0, started_at=None):
    night = Path(root) / stamp
    (night / "jobs" / "ltp" / "run").mkdir(parents=True)
    (night / "nightly.json").write_text(json.dumps({
        "report_rc": report_rc, "lane_rc": 0, "commit": "c" * 40}))
    (night / "aggregate.json").write_text(json.dumps({
        "started_at": started_at or time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                                   time.gmtime())}))
    (night / "public-report.md").write_text("# report\n")
    (night / "public-report.json").write_text(json.dumps({
        "date": DATE, "slug": "container-lane",
        "filename": DATE + "-container-lane.md", "verdict": "GO", "bytes": 9}))
    (night / "jobs" / "ltp" / "run" / "run.json").write_text("{}")
    return night


def archive_of(tree, dest):
    with tarfile.open(dest, "w:gz") as tar:
        for path in Path(tree).rglob("*"):
            if path.is_file():
                tar.add(str(path), arcname=str(path.relative_to(tree)))
    return dest


class FetchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_pick_latest_prefers_newest_complete(self):
        stamps = ["20261213T183326Z", "20261212T183523Z", "20261211T183648Z"]
        chosen = fetch.pick_latest(stamps, lambda s: s != stamps[0])
        self.assertEqual(chosen, "20261212T183523Z")
        self.assertIsNone(fetch.pick_latest(stamps, lambda s: False))

    def test_tar_command_carries_metadata_only(self):
        command = fetch.tar_command("/runs", STAMP)
        self.assertIn("cd /runs/" + STAMP, command)
        self.assertIn("nightly.json", command)
        self.assertIn("-name run.json", command)
        self.assertIn("-name result.json", command)
        self.assertIn("-name error_candidates.json", command)
        self.assertIn("-size -4M", command)

    def test_verify_rejects_unrendered_night(self):
        night = make_night(self.base, report_rc=2)
        with self.assertRaises(fetch.FetchError) as raised:
            fetch.verify_tree(night, STAMP)
        self.assertIn("report_rc", str(raised.exception))

    def test_fetch_extracts_and_marks_complete(self):
        night = make_night(self.base)
        archive = archive_of(night, self.base / "night.tar.gz")

        def fake_download(host, remote, stamp, dest):
            Path(dest).write_bytes(archive.read_bytes())

        mirror = self.base / "mirror"
        with mock.patch.object(fetch, "download", side_effect=fake_download):
            dest = fetch.fetch_night("cv103", "/runs", mirror, STAMP)
        self.assertEqual(dest, mirror / STAMP)
        self.assertTrue((dest / ".complete").is_file())
        self.assertTrue((dest / "jobs" / "ltp" / "run" / "run.json").is_file())
        with mock.patch.object(fetch, "download",
                               side_effect=AssertionError("must not refetch")):
            again = fetch.fetch_night("cv103", "/runs", mirror, STAMP)
        self.assertEqual(again, dest)

    def test_stale_night_is_rejected(self):
        night = make_night(self.base, started_at="2026-12-10T18:00:00Z")
        with self.assertRaises(fetch.FetchError) as raised:
            fetch.verify_fresh(night, STAMP, 24)
        self.assertIn("refusing stale", str(raised.exception))
        fetch.verify_fresh(night, STAMP, 0)

    def test_unsafe_archive_member_is_rejected(self):
        evil = self.base / "evil.tar.gz"
        with tarfile.open(evil, "w:gz") as tar:
            data = b"x"
            info = tarfile.TarInfo("../escape")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        mirror = self.base / "mirror"
        with mock.patch.object(fetch, "download",
                               side_effect=lambda h, r, s, d: Path(d).write_bytes(evil.read_bytes())):
            with self.assertRaises(fetch.FetchError) as raised:
                fetch.fetch_night("cv103", "/runs", mirror, STAMP)
        self.assertIn("unsafe", str(raised.exception))
        self.assertFalse((mirror / STAMP).exists())


class PublishTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.night = make_night(self.base)
        self.state = self.base / "state"

    def tearDown(self):
        self.tmp.cleanup()

    def run_publish(self, mode, rc=0, repo="CurvineIO/test-reports",
                    dry_run=False):
        result = SimpleNamespace(returncode=rc, stdout="dispatched", stderr="")
        with mock.patch.dict(os.environ, {"GH_TOKEN": "t"}), \
                mock.patch.object(publish.subprocess, "run",
                                  return_value=result) as runner:
            code = publish.publish(str(self.night), mode, repo, "release",
                                   self.state, dry_run)
        return code, runner

    def marker(self):
        path = self.state / (STAMP + ".json")
        return json.loads(path.read_text()) if path.is_file() else None

    def test_fallback_publishes_once_and_writes_marker(self):
        code, runner = self.run_publish("fallback")
        self.assertEqual(code, 0)
        cmd = runner.call_args.args[0]
        self.assertIn("--report", cmd)
        self.assertIn(str(self.night / "public-report.md"), cmd)
        self.assertIn("--channel", cmd)
        self.assertEqual(self.marker()["mode"], "fallback")
        self.assertEqual(self.marker()["date"], DATE)

    def test_fallback_skips_after_any_publication(self):
        self.run_publish("fallback")
        code, runner = self.run_publish("fallback")
        self.assertEqual(code, 0)
        runner.assert_not_called()

    def test_agent_republishes_over_fallback(self):
        self.run_publish("fallback")
        code, runner = self.run_publish("agent")
        self.assertEqual(code, 0)
        runner.assert_called_once()
        self.assertEqual(self.marker()["mode"], "agent")

    def test_agent_skips_its_own_identical_output(self):
        self.run_publish("agent")
        code, runner = self.run_publish("agent")
        self.assertEqual(code, 0)
        runner.assert_not_called()

    def test_dispatch_failure_leaves_no_marker(self):
        with self.assertRaises(publish.PublishError):
            self.run_publish("fallback", rc=1)
        self.assertIsNone(self.marker())

    def test_default_destination_is_upstream(self):
        self.assertEqual(publish.DEFAULT_REPO, "CurvineIO/test-reports")

    def test_destination_change_publishes_same_night_again(self):
        self.run_publish("agent", repo="szbr00/test-reports")
        self.assertEqual(self.marker()["repo"], "szbr00/test-reports")
        code, runner = self.run_publish("agent", repo="CurvineIO/test-reports")
        self.assertEqual(code, 0)
        runner.assert_called_once()
        self.assertEqual(self.marker()["repo"], "CurvineIO/test-reports")

    def test_dry_run_does_not_write_marker(self):
        code, runner = self.run_publish("fallback", dry_run=True)
        self.assertEqual(code, 0)
        self.assertIn("--dry-run", runner.call_args.args[0])
        self.assertIsNone(self.marker())

    def test_stale_night_is_not_published(self):
        (self.night / "aggregate.json").write_text(json.dumps(
            {"started_at": "2026-12-10T18:00:00Z"}))
        with self.assertRaises(publish.PublishError) as raised:
            publish.publish(str(self.night), "fallback", "szbr00/test-reports",
                            "release", self.state)
        self.assertIn("refusing stale", str(raised.exception))

    def test_unrendered_night_is_rejected(self):
        (self.night / "nightly.json").write_text(json.dumps({"report_rc": 2}))
        with self.assertRaises(publish.PublishError):
            publish.publish(str(self.night), "fallback", "szbr00/test-reports",
                            "release", self.state)

    def test_hosts_token_reads_top_level_oauth_token(self):
        hosts = self.base / "hosts.yml"
        hosts.write_text(
            "github.com:\n"
            "    users:\n"
            "        szbr00:\n"
            "            oauth_token: nested\n"
            "    oauth_token: top-level\n"
            "    git_protocol: https\n")
        self.assertEqual(publish.hosts_token(str(hosts)), "top-level")

    def test_newest_mirror_uses_complete_dirs(self):
        older = self.base / "mirror" / "20261212T183523Z"
        older.mkdir(parents=True)
        (older / ".complete").write_text("1\n")
        self.assertEqual(publish.newest_mirror(self.base / "mirror"), older)
        self.assertIsNone(publish.newest_mirror(self.base / "absent"))
