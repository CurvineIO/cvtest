"""Content-addressed build cache shared by every job of a lane (M1).

One build per commit + image + build-target set. The artifact is reused across
modules and runs, and every job works on a private writable copy because
deploy writes dist/conf/curvine-cluster.toml in place.

Layout under the lane root:

    <root>/build-cache/<key>/dist/        the reusable artifact
    <root>/build-cache/<key>/build.json   its provenance

A hit needs both: a dist without provenance is rebuilt rather than trusted.
"""

import hashlib
import json
import os
import shutil
import subprocess

SCHEMA_VERSION = 1


def cache_key(commit, image, targets, features=()):
    """Stable key for the build inputs; order does not matter.

    Empty features keep the exact legacy payload so existing caches remain hits.
    """
    payload = "\n".join((str(commit), str(image), ",".join(sorted(targets))))
    feature_list = sorted(str(feature) for feature in (features or ()))
    if feature_list:
        payload += "\n" + ",".join(feature_list)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def cache_path(root, key):
    return os.path.join(str(root), "build-cache", key)


def is_hit(cache_dir):
    return (os.path.isfile(os.path.join(cache_dir, "build.json"))
            and os.path.isfile(os.path.join(cache_dir, "dist", "build-version")))


def publish(src_dist, cache_dir):
    """Copy a finished dist into the cache; stage first, then swap in."""
    dist = os.path.join(cache_dir, "dist")
    staged = dist + ".tmp"
    os.makedirs(cache_dir, exist_ok=True)
    _copy_tree(src_dist, staged)
    shutil.rmtree(dist, ignore_errors=True)
    os.replace(staged, dist)


def write_meta(cache_dir, meta):
    """Write build.json atomically; publish is a hit only with it present."""
    path = os.path.join(cache_dir, "build.json")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(meta, handle, indent=2, sort_keys=True)
        handle.write("\n")
    os.replace(tmp, path)


def materialize(cache_dir, dest):
    """Give one job a private writable dist copy (reflink when supported)."""
    _copy_tree(os.path.join(cache_dir, "dist"), dest)


def _copy_tree(src, dest):
    # `cp -a --reflink=auto` is near-free on the same filesystem and a plain
    # copy elsewhere; the fallback covers hosts without reflink support.
    shutil.rmtree(dest, ignore_errors=True)
    parent = os.path.dirname(dest)
    if parent:
        os.makedirs(parent, exist_ok=True)
    proc = None
    try:
        proc = subprocess.run(
            ["cp", "-a", "--reflink=auto", str(src), str(dest)],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
        )
    except OSError:
        proc = None
    if proc is not None and proc.returncode == 0:
        return
    shutil.rmtree(dest, ignore_errors=True)
    shutil.copytree(str(src), str(dest), symlinks=True)
