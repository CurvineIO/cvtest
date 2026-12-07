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


if __name__ == "__main__":
    unittest.main()
