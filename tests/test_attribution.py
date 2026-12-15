import importlib.util
import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

try:
    import jsonschema
except ImportError:  # the unit-test job installs it; local runs may not
    jsonschema = None

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SPEC = importlib.util.spec_from_file_location(
    "attribute_failures", os.path.join(ROOT, "lanes", "attribute_failures.py")
)
attribution = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(attribution)

KNOWN = "curvine-server::journal_test::test_master_restart_with_snapshot_recovery"
NEW = "curvine-server::journal_test::test_new_regression"
OLD_GROUP = "g-nextest-curvine-server"


def write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(data, handle)


def make_run(tmp, failed_cases=None, groups=None, classification=None,
             cases=None, with_failed_cases=True):
    run_dir = os.path.join(tmp, "run")
    suite_dir = os.path.join(run_dir, "suites", "nextest_ci")
    os.makedirs(suite_dir)
    classification = classification or {
        "failed": 2, "known": 1, "new": 1,
        "known_cases": [KNOWN], "new_cases": [NEW], "stale_entries": [],
    }
    write_json(os.path.join(suite_dir, "known_failures.json"), classification)
    write_json(os.path.join(suite_dir, "test_summary.json"), {
        "total_tests": 10, "passed_tests": 8, "failed_tests": 2, "skipped_tests": 0,
        "test_cases": cases if cases is not None else [
            {"package": "curvine-server", "test_file": "journal_test",
             "test_case": KNOWN.split("::")[-1], "status": "FAILED",
             "log": "logs/known.log"},
            {"package": "curvine-server", "test_file": "journal_test",
             "test_case": NEW.split("::")[-1], "status": "FAILED",
             "log": "logs/new.log"},
        ],
    })
    os.makedirs(os.path.join(suite_dir, "logs"))
    for name in ("known.log", "new.log"):
        with open(os.path.join(suite_dir, "logs", name), "w", encoding="utf-8") as handle:
            handle.write("thread 'main' panicked: snapshot marker rebuild failed\n")
    write_json(os.path.join(suite_dir, "result.json"), {"status": "passed"})

    failed = failed_cases if failed_cases is not None else [
        {"case": KNOWN, "suite": "nextest:ci", "status": "FAIL",
         "error": "snapshot marker rebuild failed", "group": OLD_GROUP},
        {"case": NEW, "suite": "nextest:ci", "status": "FAIL",
         "error": "unexpected journal offset", "group": OLD_GROUP},
    ]
    if groups is None:
        groups = [{
            "id": OLD_GROUP, "class": "unknown_failure", "layer": "product",
            "confidence": "low", "hypothesis": "curvine-server reports 2 failing tests",
            "recommendation": "rerun curvine-server and check it against the baseline",
            "cases": [KNOWN, NEW],
        }]
    entry = {
        "tool": "nextest", "suite": "nextest:ci", "status": "passed",
        "json_path": "suites/nextest_ci/result.json",
        "log_path": "suites/nextest_ci/run.log",
        "counts": {"total": 10, "passed": 8, "failed": 2, "skipped": 0},
        "success_rate": 0.8, "duration_ms": 1000,
        "classification": {"known": 1, "new": 1, "stale": 0},
    }
    if with_failed_cases:
        entry["failed_cases"] = failed
    run = {
        "schema_version": 3, "run_id": "20261208_012057-p1-main",
        "status": "known_failures", "failure_attribution": None,
        "suites": [entry], "failure_groups": groups, "risks": [],
    }
    write_json(os.path.join(run_dir, "run.json"), run)
    return os.path.join(run_dir, "run.json"), run_dir, run


class DiscoverRunsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_nested_run_directories_are_found(self):
        # The container writes runs/<id>/<id>/run.json; a scan of
        # runs/<id>/run.json alone left every real night with no attribution.
        profile = os.path.join(self.tmp, "20261208_012057-p1-main")
        _, run_dir, _ = make_run(profile)
        inner = os.path.join(profile, "20261208_012057-p1-main")
        os.rename(run_dir, inner)
        self.assertEqual(
            attribution.discover_runs(self.tmp),
            [os.path.join(inner, "run.json")])

    def test_run_directory_one_level_down_is_found(self):
        path, _, _ = make_run(self.tmp)
        self.assertEqual(attribution.discover_runs(self.tmp), [path])

    def test_missing_root_is_reported_as_none(self):
        self.assertIsNone(attribution.discover_runs(os.path.join(self.tmp, "absent")))


def reply(groups):
    return json.dumps({"groups": groups})


class AttributionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _read(self, path):
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)

    def test_model_group_replaces_generic_group_and_keeps_verdict(self):
        run_json, _, before = make_run(self.tmp)
        text = reply([{
            "id": "g-known-snapshot",
            "class": "pre_existing_failure",
            "layer": "product",
            "confidence": "high",
            "hypothesis": "snapshot marker is rebuilt after restart",
            "recommendation": "rerun the recovery test once the fix lands",
            "issue": "needs_human",
            "cases": [KNOWN],
        }])
        with mock.patch.object(attribution, "_allowed_issues", return_value={"1701"}):
            stats = attribution.attribute_run(
                run_json, env={}, caller=lambda prompt, env: text)

        run = self._read(run_json)
        self.assertEqual(stats["records"], 2)
        self.assertEqual(run["status"], before["status"])
        self.assertEqual(run["failure_attribution"], before["failure_attribution"])
        self.assertEqual(run["suites"][0]["counts"], before["suites"][0]["counts"])
        known = next(case for case in run["suites"][0]["failed_cases"]
                     if case["case"] == KNOWN)
        self.assertEqual(known["group"], "g-known-snapshot")
        group = next(item for item in run["failure_groups"]
                     if item["id"] == "g-known-snapshot")
        self.assertEqual(group["class"], "pre_existing_failure")
        self.assertEqual(group["confidence"], "high")
        self.assertLessEqual(len(group["hypothesis"]), 80)

    def test_xfstests_group_prefixed_case_is_attributed(self):
        run_dir = os.path.join(self.tmp, "xfstests")
        write_json(os.path.join(run_dir, "suites", "xfstests_generic", "result.json"), {
            "test_cases": [
                {"name": "generic/001", "status": "PASSED"},
                {"name": "generic/035", "status": "FAILED"},
            ],
        })
        run = {
            "schema_version": 3, "run_id": "20261213_183326-container",
            "status": "known_failures", "failure_attribution": None,
            "failure_groups": [],
            "suites": [{
                "tool": "xfstests", "suite": "xfstests:generic",
                "status": "passed",
                "json_path": "suites/xfstests_generic/result.json",
                "counts": {"total": 2, "passed": 1, "failed": 1, "skipped": 0},
            }],
        }
        path = os.path.join(run_dir, "run.json")
        write_json(path, run)
        text = reply([{
            "id": "g-xfstests-known",
            "class": "pre_existing_failure",
            "layer": "environment",
            "confidence": "low",
            "hypothesis": "known FUSE mount limits on generic cases",
            "recommendation": "keep the baseline entries and recheck",
            "issue": "needs_human",
            "cases": ["generic/035"],
        }])
        with mock.patch.object(attribution, "_allowed_issues", return_value=set()):
            stats = attribution.attribute_run(
                path, env={}, caller=lambda prompt, env: text)
        updated = self._read(path)
        self.assertEqual(stats["records"], 1)
        group = next(item for item in updated["failure_groups"]
                     if item["id"] == "g-xfstests-known")
        self.assertEqual(group["cases"], ["generic/035"])

    def test_invented_case_and_issue_are_dropped(self):
        run_json, _, _ = make_run(self.tmp)
        text = reply([{
            "id": "g-made-up",
            "class": "product_failure",
            "layer": "product",
            "confidence": "high",
            "hypothesis": "journal offset is wrong",
            "recommendation": "fix the offset math",
            "issue": 999999,
            "cases": [KNOWN, "invented::case::name"],
        }])
        with mock.patch.object(attribution, "_allowed_issues", return_value={"1701"}):
            attribution.attribute_run(run_json, env={}, caller=lambda prompt, env: text)

        run = self._read(run_json)
        group = next(item for item in run["failure_groups"] if item["id"] == "g-made-up")
        self.assertEqual(group["cases"], [KNOWN])
        self.assertEqual(group["issue"], "needs_human")
        for case in run["suites"][0]["failed_cases"]:
            self.assertIn(case["group"],
                          {item["id"] for item in run["failure_groups"]})

    def test_unusable_reply_leaves_run_untouched(self):
        run_json, _, before = make_run(self.tmp)
        stats = attribution.attribute_run(
            run_json, env={}, caller=lambda prompt, env: "not json at all")
        self.assertIsNone(stats)
        self.assertEqual(self._read(run_json), before)

    def test_missing_credential_skips_without_changing_run(self):
        run_json, _, before = make_run(self.tmp)
        stats = attribution.attribute_run(run_json, env={}, caller=None)
        self.assertIsNone(stats)
        self.assertEqual(self._read(run_json), before)

    def test_uncovered_case_falls_back_to_declared_group(self):
        run_json, _, _ = make_run(self.tmp)
        text = reply([{
            "id": "g-known-snapshot",
            "class": "pre_existing_failure",
            "layer": "product",
            "confidence": "high",
            "hypothesis": "snapshot marker is rebuilt after restart",
            "recommendation": "rerun the recovery test",
            "issue": "needs_human",
            "cases": [KNOWN],
        }])
        with mock.patch.object(attribution, "_allowed_issues", return_value=set()):
            attribution.attribute_run(run_json, env={}, caller=lambda prompt, env: text)
        run = self._read(run_json)
        declared = {item["id"] for item in run["failure_groups"]}
        self.assertEqual(len(declared), 2)
        for case in run["suites"][0]["failed_cases"]:
            self.assertIn(case["group"], declared)

    def test_group_cap_reassigns_dropped_cases(self):
        cases = ["pkg::test_file::case_%02d" % index for index in range(45)]
        failed = [{"case": name, "suite": "nextest:ci", "status": "FAIL"}
                  for name in cases]
        run = {
            "status": "failed",
            "suites": [{"suite": "nextest:ci", "failed_cases": failed}],
            "failure_groups": [],
        }
        records = [{"suite": "nextest:ci", "case": name, "classification": "new",
                    "error": "", "old_group": ""} for name in cases]
        raw = [{"id": "g-cause-%02d" % index, "class": "product_failure",
                "layer": "product", "confidence": "high",
                "hypothesis": "cause %02d" % index,
                "recommendation": "fix it", "issue": "needs_human",
                "cases": [name]} for index, name in enumerate(cases)]
        attribution.apply_groups(run, records, raw, set())
        declared = [item["id"] for item in run["failure_groups"]]
        self.assertEqual(len(declared), 40)
        self.assertEqual(len(declared), len(set(declared)))
        for case in failed:
            self.assertIn(case["group"], declared)

    def test_unsafe_hypothesis_is_dropped_and_falls_back(self):
        run_json, _, _ = make_run(self.tmp)
        text = reply([{
            "id": "g-bad",
            "class": "product_failure",
            "layer": "product",
            "confidence": "high",
            "hypothesis": "crates/common/curvine-proto/x.rs panicked",
            "recommendation": "open /home/myles/secret",
            "issue": "needs_human",
            "cases": [KNOWN],
        }])
        with mock.patch.object(attribution, "_allowed_issues", return_value=set()):
            attribution.attribute_run(run_json, env={}, caller=lambda prompt, env: text)
        run = self._read(run_json)
        for group in run["failure_groups"]:
            self.assertNotIn("crates/", group["hypothesis"])
            self.assertNotIn("/home", group["recommendation"])
        for case in run["suites"][0]["failed_cases"]:
            self.assertIn(case["group"],
                          {item["id"] for item in run["failure_groups"]})

    def test_prompt_redacts_paths_from_case_errors(self):
        failed = [{"case": KNOWN, "suite": "nextest:ci", "status": "FAIL",
                   "error": "failed at /data/cvtest-migrate/x.rs:12"}]
        run_json, _, _ = make_run(self.tmp, failed_cases=failed)
        seen = {}

        def caller(prompt, env):
            seen["prompt"] = prompt
            return reply([{
                "id": "g-known", "class": "pre_existing_failure",
                "layer": "product", "confidence": "high",
                "hypothesis": "snapshot marker is rebuilt", "recommendation": "rerun",
                "issue": "needs_human", "cases": [KNOWN],
            }])

        with mock.patch.object(attribution, "_allowed_issues", return_value=set()):
            attribution.attribute_run(run_json, env={}, caller=caller)
        self.assertIn(KNOWN, seen["prompt"])
        self.assertNotIn("/data", seen["prompt"])

    @unittest.skipUnless(jsonschema, "jsonschema is not installed")
    def test_written_fields_match_the_run_schema(self):
        run_json, _, _ = make_run(self.tmp)
        text = reply([{
            "id": "g-known-snapshot", "class": "pre_existing_failure",
            "layer": "product", "confidence": "high",
            "hypothesis": "snapshot marker is rebuilt after restart",
            "recommendation": "rerun the recovery test", "issue": "needs_human",
            "cases": [KNOWN],
        }])
        with mock.patch.object(attribution, "_allowed_issues", return_value=set()):
            attribution.attribute_run(run_json, env={}, caller=lambda prompt, env: text)
        run = self._read(run_json)
        schema = self._read(os.path.join(ROOT, "schemas", "run.schema.json"))

        def validate(key, value):
            jsonschema.validate(value, {"$defs": schema["$defs"],
                                        **schema["properties"][key]})

        validate("failure_groups", run["failure_groups"])
        validate("risks", run["risks"])
        for entry in run["suites"]:
            if "failed_cases" in entry:
                jsonschema.validate(
                    entry["failed_cases"],
                    {"$defs": schema["$defs"],
                     **schema["properties"]["suites"]["items"]["properties"]["failed_cases"]})

    def test_old_run_without_failed_cases_is_supplemented_from_summary(self):
        run_json, _, _ = make_run(self.tmp, with_failed_cases=False)
        records = attribution.build_records(
            self._read(run_json), os.path.dirname(run_json))
        by_name = {record["case"]: record for record in records}
        self.assertEqual(set(by_name), {KNOWN, NEW})
        self.assertEqual(by_name[KNOWN]["classification"], "known")
        self.assertEqual(by_name[NEW]["classification"], "new")
        self.assertTrue(by_name[KNOWN]["error"])

    def test_candidate_lines_ride_along_with_the_record(self):
        run_json, run_dir, _ = make_run(self.tmp)
        write_json(
            os.path.join(run_dir, "suites", "nextest_ci", "error_candidates.json"),
            {"suite": "nextest:ci", "cases": {
                KNOWN: {"error": "snapshot marker rebuild failed",
                        "context": ["snapshot marker rebuild failed",
                                    "writers finished before the kill"]},
            }})
        records = attribution.build_records(
            self._read(run_json), os.path.dirname(run_json))
        by_name = {record["case"]: record for record in records}
        self.assertEqual(by_name[KNOWN]["context"], [
            "snapshot marker rebuild failed",
            "writers finished before the kill",
        ])
        # A case without a sidecar entry keeps the old record shape.
        self.assertNotIn("context", by_name[NEW])


class GroupsFileTest(unittest.TestCase):
    """Offline attribution: the analysis arrives from a local file."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _analysis(self, text):
        path = os.path.join(self.tmp, "analysis.json")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)
        return path

    def _read(self, path):
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)

    def test_local_file_needs_no_endpoint(self):
        run_json, _, _ = make_run(self.tmp)
        groups = self._analysis(reply([{
            "id": "g-jfs-eio", "class": "pre_existing_failure", "layer": "product",
            "confidence": "medium", "hypothesis": "fuse flush returns EIO",
            "recommendation": "rerun once the fix lands", "issue": "needs_human",
            "cases": [NEW],
        }]))
        with mock.patch.object(attribution, "_allowed_issues", return_value=set()):
            stats = attribution.attribute_run(
                run_json, env={}, caller=attribution._static_caller(groups))
        self.assertEqual(stats["records"], 2)
        group = next(item for item in self._read(run_json)["failure_groups"]
                     if item["id"] == "g-jfs-eio")
        self.assertEqual(group["cases"], [NEW])
        self.assertEqual(group["confidence"], "medium")

    def test_unusable_file_leaves_the_run_untouched(self):
        run_json, _, before = make_run(self.tmp)
        for text in ("no json here", ""):
            groups = self._analysis(text)
            stats = attribution.attribute_run(
                run_json, env={}, caller=attribution._static_caller(groups))
            self.assertIsNone(stats)
            self.assertEqual(self._read(run_json), before)

    def test_cli_applies_one_file_to_every_run(self):
        root = os.path.join(self.tmp, "runs")
        first, _, _ = make_run(os.path.join(root, "20261208_010000-p1-main"))
        second, _, _ = make_run(os.path.join(root, "20261208_020000-p2-jfs"))
        groups = self._analysis(reply([{
            "id": "g-jfs-eio", "class": "pre_existing_failure", "layer": "product",
            "confidence": "medium", "hypothesis": "fuse flush returns EIO",
            "recommendation": "rerun once the fix lands", "issue": "needs_human",
            "cases": [NEW],
        }]))
        with mock.patch.object(attribution, "_allowed_issues", return_value=set()):
            self.assertEqual(attribution.main([root, "--groups-file", groups]), 0)
        for path in (first, second):
            ids = {item["id"] for item in self._read(path)["failure_groups"]}
            self.assertIn("g-jfs-eio", ids)

    def test_cli_without_a_file_still_uses_the_caller(self):
        run_json, _, before = make_run(self.tmp)
        root = os.path.join(self.tmp, "runs")
        nested = os.path.join(root, "p1", "run")
        os.makedirs(os.path.join(root, "p1"))
        os.rename(os.path.dirname(run_json), nested)
        with mock.patch.object(attribution, "_call_model",
                               side_effect=RuntimeError("no endpoint configured")) as called:
            self.assertEqual(attribution.main([root]), 0)
        called.assert_called_once()
        self.assertEqual(self._read(os.path.join(nested, "run.json")), before)


class EndpointGuardTest(unittest.TestCase):
    """The endpoint route stays opt-in: nothing is reachable by default."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_no_default_target_means_no_request(self):
        with mock.patch.object(attribution.urllib.request, "urlopen") as urlopen:
            with self.assertRaises(RuntimeError):
                attribution._call_model("prompt", {"GH_TOKEN": "x"})
        urlopen.assert_not_called()

    def test_a_credential_alone_never_reaches_out(self):
        run_json, _, before = make_run(self.tmp)
        with mock.patch.object(attribution.urllib.request, "urlopen") as urlopen:
            stats = attribution.attribute_run(run_json, env={"GH_TOKEN": "x"})
        self.assertIsNone(stats)
        urlopen.assert_not_called()
        with open(run_json, "r", encoding="utf-8") as handle:
            self.assertEqual(json.load(handle), before)


if __name__ == "__main__":
    unittest.main()
