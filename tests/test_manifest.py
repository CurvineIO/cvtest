import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from cvdeploy import manifest  # noqa: E402

EXAMPLES = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "manifests", "deploy-local.example.json")


def build_dir_manifest(commit="dec55ca3" + "0" * 32, version="main-dec55ca3"):
    data = base_manifest()
    data["artifact"] = {
        "source": "build_dir",
        "version": version,
        "path": "/workspace/build/dist",
        "arch": "x86_64",
    }
    data["build"] = {
        "commit": commit,
        "image": "curvine/curvine-tests@sha256:" + "b" * 64,
        "toolchain": "rustc 1.98.1 (x86_64-unknown-linux-gnu)",
        "dirty": False,
    }
    return data


def base_manifest():
    return {
        "schema_version": 1,
        "instance": {
            "id": "p1-local",
            "work_dir": "/var/lib/curvine-cvtest/p1-local",
            "mount_path": "/mnt/curvine-p1",
            "worker_count": 1,
            "reset_policy": "restart",
        },
        "artifact": {
            "source": "release_url",
            "version": "0.6.1-alpha",
            "url": "https://example.invalid/curvine.tar.gz",
            "sha256": "a" * 64,
            "arch": "x86_64",
        },
        "ports": {"master_rpc": 18995, "worker_rpc": 18997, "web": 19001},
        "dirs": {
            "meta": "/var/lib/curvine-cvtest/p1-local/meta",
            "journal": "/var/lib/curvine-cvtest/p1-local/journal",
            "worker_data": ["/var/lib/curvine-cvtest/p1-local/data"],
            "logs": "/var/lib/curvine-cvtest/p1-local/logs",
        },
        "fuse": {"enabled": True, "mount_options": []},
        "timeouts": {"startup": 180, "readiness": 120, "teardown": 60},
    }


class ValidateTest(unittest.TestCase):
    def test_example_file_is_valid(self):
        data, ports = manifest.load(EXAMPLES)
        self.assertEqual(data["schema_version"], 1)
        self.assertEqual(ports["journal_rpc"], 18996)
        self.assertEqual(ports["worker_web"], 19002)

    def test_base_manifest_has_no_errors(self):
        self.assertEqual(manifest.validate(base_manifest()), [])

    def test_schema_version_is_fixed(self):
        data = base_manifest()
        data["schema_version"] = 2
        self.assertTrue(manifest.validate(data))

    def test_unknown_key_rejected(self):
        data = base_manifest()
        data["extra"] = 1
        self.assertTrue(manifest.validate(data))

    def test_relative_path_rejected(self):
        data = base_manifest()
        data["instance"]["work_dir"] = "relative/path"
        self.assertTrue(manifest.validate(data))

    def test_parent_segment_rejected(self):
        data = base_manifest()
        data["dirs"]["meta"] = "/var/lib/curvine-cvtest/p1-local/../secret"
        self.assertTrue(manifest.validate(data))

    def test_dirs_must_stay_under_work_dir(self):
        data = base_manifest()
        data["dirs"]["logs"] = "/var/lib/curvine-cvtest/other/logs"
        self.assertTrue(manifest.validate(data))

    def test_null_port_rejected(self):
        data = base_manifest()
        data["ports"]["master_rpc"] = None
        self.assertTrue(manifest.validate(data))

    def test_worker_count_is_one_in_p1(self):
        data = base_manifest()
        data["instance"]["worker_count"] = 2
        self.assertTrue(manifest.validate(data))

    def test_floating_version_rejected(self):
        for version in ("latest", "main"):
            data = base_manifest()
            data["artifact"]["version"] = version
            self.assertTrue(manifest.validate(data), version)

    def test_checksum_must_be_lowercase_hex(self):
        data = base_manifest()
        data["artifact"]["sha256"] = "A" * 64
        self.assertTrue(manifest.validate(data))

    def test_source_file_requires_path(self):
        data = base_manifest()
        data["artifact"] = {
            "source": "file",
            "version": "0.6.1-alpha",
            "path": "/srv/curvine.tar.gz",
            "sha256": "a" * 64,
            "arch": "x86_64",
        }
        self.assertEqual(manifest.validate(data), [])

    def test_source_file_rejects_url(self):
        data = base_manifest()
        data["artifact"] = {
            "source": "file",
            "version": "0.6.1-alpha",
            "url": "https://example.invalid/x.tar.gz",
            "path": "/srv/curvine.tar.gz",
            "sha256": "a" * 64,
            "arch": "x86_64",
        }
        self.assertTrue(manifest.validate(data))

    def test_release_url_must_be_https(self):
        data = base_manifest()
        data["artifact"]["url"] = "http://example.invalid/x.tar.gz"
        self.assertTrue(manifest.validate(data))

    def test_mount_options_may_not_override_deploy_args(self):
        for option in ("--mnt-path=/tmp/x", "--conf=/tmp/x", "-c", "-c=/tmp/x"):
            data = base_manifest()
            data["fuse"]["mount_options"] = [option]
            self.assertTrue(manifest.validate(data), option)

    def test_env_whitelist(self):
        data = base_manifest()
        data["env"] = {"PATH": "/tmp"}
        self.assertTrue(manifest.validate(data))
        data["env"] = {"RUST_LOG": "debug"}
        self.assertEqual(manifest.validate(data), [])


class BuildDirManifestTest(unittest.TestCase):
    def test_build_dir_manifest_is_valid(self):
        self.assertEqual(manifest.validate(build_dir_manifest()), [])

    def test_tagged_semver_version_is_valid(self):
        data = build_dir_manifest(version="0.6.1-alpha-488e9da36")
        self.assertEqual(manifest.validate(data), [])

    def test_build_block_is_required(self):
        data = build_dir_manifest()
        data.pop("build")
        self.assertTrue(manifest.validate(data))

    def test_sha256_is_forbidden(self):
        data = build_dir_manifest()
        data["artifact"]["sha256"] = "a" * 64
        self.assertTrue(manifest.validate(data))

    def test_dirty_tree_is_rejected(self):
        data = build_dir_manifest()
        data["build"]["dirty"] = True
        self.assertTrue(manifest.validate(data))

    def test_branch_version_must_match_commit(self):
        data = build_dir_manifest(commit="a" * 40, version="main-dec55ca3")
        self.assertTrue(manifest.validate(data))

    def test_build_block_is_forbidden_for_release_url(self):
        data = base_manifest()
        data["build"] = build_dir_manifest()["build"]
        self.assertTrue(manifest.validate(data))

    def test_build_dir_requires_absolute_path(self):
        data = build_dir_manifest()
        data["artifact"]["path"] = "build/dist"
        self.assertTrue(manifest.validate(data))

    def test_image_must_be_digest_pinned(self):
        data = build_dir_manifest()
        data["build"]["image"] = "curvine/curvine-tests:rocky9"
        self.assertTrue(manifest.validate(data))


class PortDerivationTest(unittest.TestCase):
    def test_derived_ports(self):
        data, ports = manifest.load(EXAMPLES)
        self.assertEqual(
            ports,
            {
                "master_rpc": 18995,
                "journal_rpc": 18996,
                "worker_rpc": 18997,
                "master_web": 19001,
                "worker_web": 19002,
            },
        )

    def test_conflict_detected(self):
        data = base_manifest()
        data["ports"]["web"] = 18994  # worker_web becomes 18995 == master_rpc
        _, errors = manifest.derive_ports(data)
        self.assertTrue(errors)

    def test_out_of_range_derivation(self):
        data = base_manifest()
        data["ports"]["web"] = 65535
        _, errors = manifest.derive_ports(data)
        self.assertTrue(errors)

    def test_bad_manifest_raises(self):
        data = base_manifest()
        data["ports"]["master_rpc"] = 70000
        self.assertTrue(manifest.validate(data))


if __name__ == "__main__":
    unittest.main()
