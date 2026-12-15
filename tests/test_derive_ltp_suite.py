import importlib.util
import os
import tempfile
import unittest
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


derive_mod = load("derive_ltp_suite", os.path.join(ROOT, "tools", "derive_ltp_suite.py"))


def entries(path):
    lines = Path(path).read_text(encoding="utf-8").splitlines()
    return [line for line in lines if line.strip() and not line.strip().startswith("#")]


class DeriveTest(unittest.TestCase):
    def test_removes_excluded_tags_and_reports_absent_ones(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "fs"
            exclude = Path(tmp) / "rm_fs"
            source.write_text(
                "# comment\n"
                "gf01 growfiles\n"
                "inode02 inode02\n"
                "fs_fill fs_fill\n", encoding="utf-8")
            exclude.write_text(
                "# header\n"
                "gf01 growfiles\n"
                "fs_fill fs_fill\n"
                "file_attr05 file_attr05\n", encoding="utf-8")
            lines, total, kept, excluded, missing = derive_mod.derive(
                str(source), str(exclude), "fs-jfs", "20250930", "test suite")
        self.assertEqual(total, 3)
        self.assertEqual(kept, 1)
        self.assertEqual(excluded, 3)
        self.assertEqual(missing, ["file_attr05"])
        self.assertTrue(lines[0].startswith("#DESCRIPTION:"))
        self.assertTrue(lines[1].startswith("# Generated from LTP 20250930"))
        self.assertEqual(lines[3:], ["inode02 inode02"])

    def test_strict_mode_fails_on_missing_exclusion(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "fs"
            exclude = Path(tmp) / "rm_fs"
            source.write_text("inode02 inode02\n", encoding="utf-8")
            exclude.write_text("never_there never_there\n", encoding="utf-8")
            out = Path(tmp) / "fs-jfs"
            rc = derive_mod.main([
                "--source", str(source), "--exclude", str(exclude),
                "--name", "fs-jfs", "--ltp-version", "20250930",
                "--out", str(out), "--strict",
            ])
        self.assertEqual(rc, 1)


class VendoredSuiteTest(unittest.TestCase):
    def test_fs_jfs_matches_historical_size(self):
        lines = entries(os.path.join(ROOT, "suites", "ltp", "runtest", "fs-jfs"))
        self.assertEqual(len(lines), 29)
        tags = {line.split()[0] for line in lines}
        self.assertIn("inode02", tags)
        self.assertIn("ftest01", tags)
        self.assertNotIn("gf01", tags)
        # JuiceFS drops fs_fill because it needs a block device.
        self.assertNotIn("fs_fill", tags)

    def test_syscalls_jfs_is_the_filtered_stock_suite(self):
        lines = entries(os.path.join(ROOT, "suites", "ltp", "runtest", "syscalls-jfs"))
        self.assertGreater(len(lines), 1000)
        tags = {line.split()[0] for line in lines}
        self.assertIn("flock02", tags)
        self.assertIn("fcntl32", tags)
        self.assertNotIn("alarm02", tags)


if __name__ == "__main__":
    unittest.main()
