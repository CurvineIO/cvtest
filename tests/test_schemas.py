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

    def test_reads_v1_and_writes_v2(self):
        self.assertEqual(self.schema["properties"]["schema_version"]["enum"], [1, 2])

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


if __name__ == "__main__":
    unittest.main()
