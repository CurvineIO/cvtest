import os
import shutil
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from cvdeploy import config_patch, manifest  # noqa: E402
from cvdeploy.contract import PATCH_KEYS  # noqa: E402

FIXTURE = os.path.join(ROOT, "tests", "fixtures", "curvine-cluster.toml")
EXAMPLE = os.path.join(ROOT, "manifests", "deploy-local.example.json")
LOGS = "/var/lib/curvine-cvtest/p1-local/logs"
TOPOLOGY = {"role": "server", "master_host": "192.0.2.10", "worker_host": "192.0.2.10", "client_host": "192.0.2.11"}


class PatchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.conf = os.path.join(self.tmp, "curvine-cluster.toml")
        shutil.copyfile(FIXTURE, self.conf)
        self.data, self.ports = manifest.load(EXAMPLE)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def _text(self):
        with open(self.conf, "r", encoding="utf-8") as handle:
            return handle.read()

    def test_patch_reports_whitelist(self):
        self.assertEqual(config_patch.patch(self.conf, self.data, self.ports, TOPOLOGY), PATCH_KEYS)

    def test_patch_rewrites_expected_literals(self):
        config_patch.patch(self.conf, self.data, self.ports, TOPOLOGY)
        text = self._text()
        self.assertIn('meta_dir = "/var/lib/curvine-cvtest/p1-local/meta"', text)
        self.assertIn("rpc_port = 18995", text)
        self.assertIn("web_port = 19001", text)
        self.assertIn("rpc_port = 18996", text)
        self.assertIn('journal_addrs = [{id = 1, hostname = "192.0.2.10", port = 18996}]', text)
        self.assertIn("rpc_port = 18997", text)
        self.assertIn("web_port = 19002", text)
        self.assertIn('data_dir = ["[DISK]/var/lib/curvine-cvtest/p1-local/data"]', text)
        self.assertIn('master_addrs = [{hostname = "192.0.2.10", port = 18995}]', text)
        self.assertIn("short_circuit = false", text)
        self.assertIn("log_dir = %s" % ('"%s"' % LOGS), text)
        self.assertGreaterEqual(text.count('log_dir = "%s"' % LOGS), 4)
        self.assertNotIn("\n]", text)  # no orphaned array terminator

    def test_patched_toml_parses(self):
        try:
            import tomllib
        except ImportError:
            self.skipTest("tomllib requires Python 3.11+")
        config_patch.patch(self.conf, self.data, self.ports, TOPOLOGY)
        with open(self.conf, "rb") as handle:
            parsed = tomllib.load(handle)
        self.assertEqual(parsed["master"]["meta_dir"], "/var/lib/curvine-cvtest/p1-local/meta")
        self.assertEqual(parsed["worker"]["data_dir"], ["[DISK]/var/lib/curvine-cvtest/p1-local/data"])
        self.assertEqual(
            parsed["client"]["master_addrs"],
            [{"hostname": "192.0.2.10", "port": 18995}],
        )
        self.assertIs(parsed["client"]["short_circuit"], False)

    def test_unknown_section_fails(self):
        with open(self.conf, "r", encoding="utf-8") as handle:
            text = handle.read()
        text = text.replace("[client]", "[clients]")
        with open(self.conf, "w", encoding="utf-8") as handle:
            handle.write(text)
        with self.assertRaises(config_patch.PatchError):
            config_patch.patch(self.conf, self.data, self.ports, TOPOLOGY)

    def test_patch_is_idempotent(self):
        config_patch.patch(self.conf, self.data, self.ports, TOPOLOGY)
        first = self._text()
        config_patch.patch(self.conf, self.data, self.ports, TOPOLOGY)
        self.assertEqual(first, self._text())


if __name__ == "__main__":
    unittest.main()
