import json
import os
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCHEMAS = os.path.join(ROOT, "schemas")


def load(name):
    with open(os.path.join(SCHEMAS, name), "r", encoding="utf-8") as handle:
        return json.load(handle)


class DeployManifestSchemaTest(unittest.TestCase):
    def setUp(self):
        self.schema = load("deploy-manifest.schema.json")

    def test_build_dir_is_a_source(self):
        artifact = self.schema["properties"]["artifact"]
        self.assertIn("build_dir", artifact["properties"]["source"]["enum"])
        self.assertNotIn("sha256", artifact["required"])
        self.assertIn("build", self.schema["properties"])

    def test_build_dir_conditions_exist(self):
        branches = json.dumps(self.schema["properties"]["artifact"]["allOf"])
        self.assertIn('"const": "build_dir"', branches)
        top = json.dumps(self.schema["allOf"])
        self.assertIn("build_dir", top)

    def test_branch_version_pattern_is_build_dir_only(self):
        text = json.dumps(self.schema["properties"]["artifact"]["allOf"])
        self.assertIn("[0-9a-f]{7,40}", text)
        release = self.schema["properties"]["artifact"]["allOf"][0]
        self.assertNotIn("7,40", json.dumps(release))


class ClusterSchemaTest(unittest.TestCase):
    def test_digest_is_optional_and_build_is_recorded(self):
        artifact = load("cluster.schema.json")["properties"]["artifact"]
        self.assertEqual(artifact["required"], ["version", "build_version"])
        self.assertIn("build", artifact["properties"])


class RunSchemaTest(unittest.TestCase):
    def setUp(self):
        self.schema = load("run.schema.json")

    def test_reads_old_versions_and_writes_v3(self):
        self.assertEqual(self.schema["properties"]["schema_version"]["enum"], [1, 2, 3])

    def test_known_failures_status_and_tests_attribution(self):
        props = self.schema["properties"]
        self.assertIn("known_failures", props["status"]["enum"])
        attribution = props["failure_attribution"]["oneOf"][1]
        self.assertIn("tests", attribution["properties"]["phase"]["enum"])
        reasons = attribution["properties"]["reason"]["enum"]
        for reason in ("test_failures", "test_harness_failed"):
            self.assertIn(reason, reasons)
        self.assertIn("lane", props)

    def test_case_names_allow_a_relative_group_prefix(self):
        import re as _re
        pattern = self.schema["$defs"]["caseName"]["pattern"]
        self.assertIsNotNone(_re.match(pattern, "generic/035"))
        self.assertIsNone(_re.match(pattern, "/abs/generic/035"))

    def test_local_image_id_is_allowed(self):
        image = self.schema["properties"]["build"]["properties"]["image"]
        self.assertIn("sha256:[0-9a-f]{64}", image["pattern"])
        kinds = self.schema["properties"]["build"]["properties"]["image_kind"]["enum"]
        self.assertEqual(kinds, ["digest", "local"])

    def test_build_failed_status_and_attribution(self):
        props = self.schema["properties"]
        self.assertIn("build_failed", props["status"]["enum"])
        attribution = props["failure_attribution"]["oneOf"][1]
        self.assertIn("build", attribution["properties"]["phase"]["enum"])
        reasons = attribution["properties"]["reason"]["enum"]
        for reason in ("build_failed", "build_dir_missing", "build_version_unreadable"):
            self.assertIn(reason, reasons)

    def test_build_provenance_and_conditional_requirement(self):
        props = self.schema["properties"]
        self.assertIn("build", props)
        self.assertEqual(
            props["build"]["required"], ["commit", "image", "toolchain", "package_version"]
        )
        text = json.dumps(self.schema["allOf"])
        self.assertIn('"const": "build_failed"', text)
        self.assertIn('"required": ["build"]', text)

    def test_suite_ids_cover_upstream_ltp_names(self):
        props = self.schema["properties"]["suites"]["items"]["properties"]
        for name in ("posix-cv-smoke", "fs_perms_simple", "fcntl-locktests", "syscalls-jfs"):
            self.assertRegex("ltp:" + name, props["suite"]["pattern"])
        self.assertRegex("nextest", props["tool"]["pattern"])
        for bad in ("LTP:posix", "ltp:../../etc", "ltp:posix cv", "ltp:"):
            self.assertNotRegex(bad, props["suite"]["pattern"])

    def test_counts_carry_the_ltp_detail(self):
        counts = self.schema["properties"]["suites"]["items"]["properties"]["counts"]
        self.assertEqual(counts["required"], ["total", "passed", "failed", "skipped"])
        for name in ("real_failed", "report_errors"):
            self.assertEqual(counts["properties"][name]["type"], "integer")
            self.assertEqual(counts["properties"][name]["minimum"], 0)

    def test_expected_suite_list_is_optional_and_id_shaped(self):
        props = self.schema["properties"]
        self.assertIn("suites_expected", props)
        self.assertNotIn("suites_expected", self.schema["required"])
        self.assertRegex("ltp:fs_perms_simple", props["suites_expected"]["items"]["pattern"])
        self.assertNotRegex("ltp:../../etc", props["suites_expected"]["items"]["pattern"])

    def test_performance_block_is_optional_and_measured_only(self):
        props = self.schema["properties"]
        self.assertIn("performance", props)
        self.assertNotIn("performance", self.schema["required"])
        perf = props["performance"]
        self.assertEqual(perf["required"], ["status", "metadata", "fio"])
        self.assertFalse(perf["additionalProperties"])
        self.assertIn("report_only", perf["properties"]["gate_mode"]["enum"])
        for table in ("metadata", "fio"):
            row = perf["properties"][table]["items"]
            self.assertEqual(row["required"], ["item"])
            self.assertFalse(row["additionalProperties"])
            # Baseline values stay in config/full-chain-perf-baseline.json.
            self.assertNotIn("baseline", row["properties"])
            self.assertNotIn("status", row["properties"])
            for number in ("samples", "errors"):
                self.assertIn(number, row["properties"])

    def test_attribution_evidence_is_optional(self):
        props = self.schema["properties"]
        for name in ("failure_groups", "risks"):
            self.assertIn(name, props)
            self.assertNotIn(name, self.schema["required"])
        self.assertEqual(props["risks"]["maxItems"], 8)
        self.assertEqual(props["risks"]["items"]["maxLength"], 160)
        group = props["failure_groups"]["items"]
        self.assertEqual(group["required"], ["id"])
        self.assertFalse(group["additionalProperties"])
        keys = group["properties"]
        self.assertEqual(keys["id"]["$ref"], "#/$defs/groupId")
        self.assertRegex("g-ltp-eio", self.schema["$defs"]["groupId"]["pattern"])
        self.assertNotRegex("/data/g-ltp", self.schema["$defs"]["groupId"]["pattern"])
        self.assertEqual(keys["class"]["enum"],
                         ["pre_existing_failure", "harness_failure",
                          "unknown_failure", "product_failure"])
        self.assertEqual(keys["layer"]["enum"],
                         ["build", "product", "config", "environment", "harness"])
        self.assertEqual(keys["confidence"]["enum"], ["low", "medium", "high"])
        # A URL cannot reach the report, so the schema rejects one at the door.
        self.assertNotRegex("https://github.com/x/issues/1", keys["issue"]["pattern"])
        self.assertRegex("1701", keys["issue"]["pattern"])
        self.assertEqual(keys["cases"]["items"]["$ref"], "#/$defs/caseName")

    def test_per_case_detail_is_bounded(self):
        entry = self.schema["properties"]["suites"]["items"]["properties"]
        self.assertIn("failed_cases", entry)
        cases = entry["failed_cases"]
        self.assertEqual(cases["type"], "array")
        self.assertEqual(cases["maxItems"], 200)
        item = cases["items"]
        self.assertEqual(item["required"], ["case"])
        self.assertFalse(item["additionalProperties"])
        self.assertEqual(item["properties"]["error"]["maxLength"], 200)
        self.assertEqual(item["properties"]["case"]["$ref"], "#/$defs/caseName")
        self.assertRegex("inode02", self.schema["$defs"]["caseName"]["pattern"])
        self.assertNotRegex("/data/inode02", self.schema["$defs"]["caseName"]["pattern"])
        self.assertEqual(entry["counts"]["properties"]["source_failed"]["type"], "integer")


if __name__ == "__main__":
    unittest.main()
