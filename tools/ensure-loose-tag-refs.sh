#!/usr/bin/env bash
# curvine-sys/build.rs watches `.git/refs/tags/<tag>` for every tag it lists,
# including tags stored in packed-refs. After a clone, fetch, or `git pack-refs`
# those loose files are absent, cargo treats the build script as permanently
# stale, and every invocation recompiles the workspace and relinks all test
# binaries (tens of minutes on the build disk). Recreate the missing loose refs
# with their current values. Existing refs, including their values, are left
# untouched, so this is safe to run on every lane start.
#
# Usage: ensure-loose-tag-refs.sh [REPO_DIR]
# Prints the number of refs restored on stdout.

set -Eeuo pipefail

repo=${1:-.}
cd "$repo"

if ! git rev-parse --git-dir >/dev/null 2>&1; then
  echo "not a git repository: $repo" >&2
  exit 1
fi

common_dir=$(git rev-parse --path-format=absolute --git-common-dir)
tags_dir="$common_dir/refs/tags"

restored=0
while read -r oid ref; do
  [ -n "$oid" ] || continue
  name=${ref#refs/tags/}
  # Tags with slashes (v1/rc1) need nested directories; update-ref creates them.
  [ -f "$tags_dir/$name" ] && continue
  if git update-ref -d "$ref" && git update-ref "$ref" "$oid"; then
    restored=$((restored + 1))
  else
    echo "warning: could not restore loose ref $ref" >&2
  fi
done < <(git for-each-ref --format='%(objectname) %(refname)' refs/tags)

echo "$restored"
