import hashlib
import io
import json
import os
import sys
import tarfile
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from cvdeploy import lifecycle  # noqa: E402

VERSION = "0.6.1-alpha"


def _entry(name, data=b"", mode=0o644):
    info = tarfile.TarInfo(name)
    info.size = len(data)
    info.mode = mode
    return info, io.BytesIO(data)


def make_tarball(path, fuse=True, version=VERSION):
    with tarfile.open(path, "w:gz") as archive:
        files = [
            ("build-version", b"version=%s\npackage_version=%s\n" % (version.encode(), version.encode())),
            ("conf/curvine-cluster.toml", b"[master]\nnodes = []\n"),
            ("lib/curvine-server", b"server"),
        ]
        if fuse:
            files.append(("lib/curvine-fuse", b"fuse"))
        for name, data in files:
            info, handle = _entry(name, data, 0o755)
            archive.addfile(info, handle)
    return path


def sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


class PrepareArtifactTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.install = os.path.join(self.tmp, "install")
        self.tar = os.path.join(self.tmp, "artifact.tar.gz")
        self.paths = {"install": self.install}

    def tearDown(self):
        import shutil

        shutil.rmtree(self.tmp)

    def _manifest(self, fuse=True):
        return {
            "artifact": {
                "source": "file",
                "path": self.tar,
                "version": VERSION,
                "sha256": sha256(self.tar),
            },
            "fuse": {"enabled": fuse},
        }

    def _prepare(self, manifest):
        lifecycle.prepare_artifact(manifest, self.paths, lambda _msg: None)

    def _write_stale_install(self):
        os.makedirs(os.path.join(self.install, "lib"))
        os.makedirs(os.path.join(self.install, "conf"))
        with open(os.path.join(self.install, "build-version"), "w") as handle:
            handle.write("version=%s\npackage_version=%s\n" % (VERSION, VERSION))
        with open(os.path.join(self.install, "conf", "curvine-cluster.toml"), "w") as handle:
            handle.write("[master]\n")
        with open(os.path.join(self.install, "lib", "curvine-server"), "w") as handle:
            handle.write("server")

    def test_same_version_new_sha_replaces_install(self):
        # An install from an older tarball of the same version must not win.
        self._write_stale_install()
        make_tarball(self.tar, fuse=True)
        self._prepare(self._manifest())
        self.assertTrue(os.path.exists(os.path.join(self.install, "lib", "curvine-fuse")))

    def test_same_sha_is_reused(self):
        make_tarball(self.tar, fuse=True)
        manifest = self._manifest()
        self._prepare(manifest)
        sentinel = os.path.join(self.install, "keep-me")
        with open(sentinel, "w") as handle:
            handle.write("x")
        self._prepare(manifest)
        self.assertTrue(os.path.exists(sentinel))

    def test_fuse_binary_required_when_enabled(self):
        make_tarball(self.tar, fuse=False)
        with self.assertRaises(lifecycle.DeployFailure) as caught:
            self._prepare(self._manifest(fuse=True))
        self.assertEqual(caught.exception.reason, "artifact_extract_failed")

    def test_checksum_mismatch(self):
        make_tarball(self.tar, fuse=True)
        manifest = self._manifest()
        manifest["artifact"]["sha256"] = "0" * 64
        with self.assertRaises(lifecycle.DeployFailure) as caught:
            self._prepare(manifest)
        self.assertEqual(caught.exception.reason, "artifact_checksum_mismatch")


class BuildDirPrepareTest(unittest.TestCase):
    COMMIT = "dec55ca3" + "0" * 32

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.dist = os.path.join(self.tmp, "dist")
        self.paths = {"install": os.path.join(self.tmp, "install")}
        self._write_dist()

    def tearDown(self):
        import shutil

        shutil.rmtree(self.tmp)

    def _write_dist(self, commit="dec55ca3", package="main-dec55ca3", fuse=True):
        os.makedirs(os.path.join(self.dist, "conf"))
        os.makedirs(os.path.join(self.dist, "lib"))
        with open(os.path.join(self.dist, "build-version"), "w", encoding="utf-8") as handle:
            handle.write(
                "commit=%s\nversion=%s\npackage_version=%s\n" % (commit, VERSION, package)
            )
        with open(
            os.path.join(self.dist, "conf", "curvine-cluster.toml"), "w", encoding="utf-8"
        ) as handle:
            handle.write("[master]\n")
        with open(os.path.join(self.dist, "lib", "curvine-server"), "w", encoding="utf-8") as handle:
            handle.write("server")
        if fuse:
            with open(
                os.path.join(self.dist, "lib", "curvine-fuse"), "w", encoding="utf-8"
            ) as handle:
                handle.write("fuse")

    def _manifest(self, version="main-dec55ca3", fuse=True):
        return {
            "artifact": {
                "source": "build_dir",
                "path": self.dist,
                "version": version,
            },
            "build": {
                "commit": self.COMMIT,
                "image": "curvine/curvine-tests@sha256:" + "b" * 64,
                "toolchain": "rustc test",
                "dirty": False,
            },
            "fuse": {"enabled": fuse},
        }

    def _prepare(self, manifest=None):
        return lifecycle.prepare_artifact(
            manifest or self._manifest(), self.paths, lambda _msg: None
        )

    def test_uses_dist_in_place_without_digest(self):
        sentinel = os.path.join(self.dist, "keep-me")
        with open(sentinel, "w", encoding="utf-8") as handle:
            handle.write("x")
        result = self._prepare()
        self.assertNotIn("sha256", result)
        self.assertEqual(result["version"], "main-dec55ca3")
        self.assertEqual(result["build_version"], VERSION)
        self.assertEqual(result["build"]["commit"], self.COMMIT)
        self.assertEqual(self.paths["install"], self.dist)
        self.assertTrue(self.paths["conf"].startswith(self.dist + os.sep))
        self.assertTrue(os.path.exists(sentinel))

    def test_missing_dir_is_attributed_to_build(self):
        self.dist = os.path.join(self.tmp, "absent")
        manifest = self._manifest()
        manifest["artifact"]["path"] = self.dist
        with self.assertRaises(lifecycle.DeployFailure) as caught:
            self._prepare(manifest)
        self.assertEqual(caught.exception.phase, "build")
        self.assertEqual(caught.exception.reason, "build_dir_missing")

    def test_missing_build_version_is_unreadable(self):
        os.unlink(os.path.join(self.dist, "build-version"))
        with self.assertRaises(lifecycle.DeployFailure) as caught:
            self._prepare()
        self.assertEqual(caught.exception.phase, "build")
        self.assertEqual(caught.exception.reason, "build_version_unreadable")

    def test_package_version_mismatch_is_unreadable(self):
        with self.assertRaises(lifecycle.DeployFailure) as caught:
            self._prepare(self._manifest(version="main-0000000"))
        self.assertEqual(caught.exception.reason, "build_version_unreadable")

    def test_commit_mismatch_is_unreadable(self):
        manifest = self._manifest()
        manifest["build"]["commit"] = "a" * 40
        with self.assertRaises(lifecycle.DeployFailure) as caught:
            self._prepare(manifest)
        self.assertEqual(caught.exception.reason, "build_version_unreadable")

    def test_missing_fuse_binary_is_artifact_failure(self):
        os.unlink(os.path.join(self.dist, "lib", "curvine-fuse"))
        with self.assertRaises(lifecycle.DeployFailure) as caught:
            self._prepare()
        self.assertEqual(caught.exception.phase, "artifact")
        self.assertEqual(caught.exception.reason, "artifact_extract_failed")


if __name__ == "__main__":
    unittest.main()
