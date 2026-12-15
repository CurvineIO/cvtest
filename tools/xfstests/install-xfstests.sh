#!/usr/bin/env bash
# Install a pinned xfstests tree into a prefix (default /opt/xfstests).
#
# Pinned revision: tag v2026.12.07, commit
# 51346b3cce8c5a8b60b1ad890fa8773b558d0369.
# Why this pin: v2026.12.07 is the newest stable tag upstream cut before
# 2026-12-09, the date the FUSE curation was frozen (suites/xfstests/). The
# commit is verified after cloning so a moved tag fails the install instead of
# silently changing the test corpus. xfstests has no release tarball with a
# generated configure script, so the install builds from a git clone and
# therefore needs autoconf/automake/libtool on top of gcc/make.
#
# The prefix is a complete, self-contained tree: `cd $PREFIX && ./check ...`
# works because check computes `here=$(pwd)` and reads ./common and ./tests.
# The runner (modules/xfstests/runner.py) does exactly that.
#
# Build prerequisites (RHEL/Fedora names):
#   gcc make git autoconf automake libtool pkg-config m4
#   libuuid-devel libacl-devel xfsprogs-devel
# Runtime prerequisites for the curated generic tests:
#   xfsprogs (xfs_io), bc; libattr/getfattr+setfattr for xattr tests
# xfs headers are not needed by generic tests themselves and this precheck
# only warns about them, but upstream configure still hard-requires
# <xfs/xfs.h> and libhandle, so xfsprogs-devel is effectively required to
# build. The warning explains the failure if configure stops there.
#
# Usage: tools/xfstests/install-xfstests.sh [prefix]   (default /opt/xfstests)
# Env:   XFSTESTS_TAG, XFSTESTS_COMMIT, XFSTESTS_REPO, JOBS, XFSTESTS_FORCE=1
set -euo pipefail

XFSTESTS_TAG="${XFSTESTS_TAG:-v2026.12.07}"
XFSTESTS_COMMIT="${XFSTESTS_COMMIT:-51346b3cce8c5a8b60b1ad890fa8773b558d0369}"
XFSTESTS_REPO="${XFSTESTS_REPO:-https://git.kernel.org/pub/scm/fs/xfs/xfstests-dev.git}"
PREFIX="${1:-${XFSTESTS_PREFIX:-/opt/xfstests}}"
JOBS="${JOBS:-$(getconf _NPROCESSORS_ONLN 2>/dev/null || echo 1)}"
CC="${CC:-gcc}"
MARKER="$PREFIX/.cvtest-xfstests-version"
# The EXIT trap runs after main returns, when a `local work` would already be
# out of scope and trip `set -u`, so the build directory lives at file scope.
work=""

die() {
    echo "install-xfstests: $*" >&2
    exit 1
}

warn() {
    echo "install-xfstests: WARNING: $*" >&2
}

have_cmd() {
    command -v "$1" >/dev/null 2>&1
}

require_cmd() {
    have_cmd "$1" || die "missing required tool '$1' (install $2)"
}

# Compile-only probe: the header must exist for the target C compiler.
probe_header() {
    printf '#include <%s>\nint main(void){return 0;}\n' "$1" \
        | "$CC" -x c - -c -o /dev/null >/dev/null 2>&1
}

# Compile-and-link probe for a library plus the headers it needs.
probe_link() {
    local lib="$1"
    shift
    local source
    source="$(printf '%s\n' "$@")"
    printf '%s\nint main(void){return 0;}\n' "$source" \
        | "$CC" -x c - -o /dev/null "-l$lib" >/dev/null 2>&1
}

check_dependencies() {
    require_cmd git "git"
    require_cmd "$CC" "gcc"
    require_cmd make "make"
    require_cmd autoconf "autoconf"
    require_cmd autoheader "autoconf"
    require_cmd aclocal "automake"
    require_cmd automake "automake"
    require_cmd libtoolize "libtool"
    require_cmd pkg-config "pkg-config"
    require_cmd m4 "m4"
    require_cmd awk "gawk"
    require_cmd sed "sed"
    require_cmd tar "tar"
    require_cmd install "coreutils"
    require_cmd mktemp "coreutils"

    probe_link uuid '#include <uuid/uuid.h>' \
        || die "missing libuuid development files (libuuid-devel / uuid-dev); upstream configure requires uuid_compare"
    probe_link acl '#include <sys/acl.h>' '#include <acl/libacl.h>' \
        || die "missing libacl development files (libacl-devel / libacl1-dev); upstream configure requires sys/acl.h"

    if ! probe_header xfs/xfs.h || ! probe_link handle '#include <xfs/xfs.h>'; then
        warn "xfsprogs development files not found (xfs/xfs.h, libhandle)."
        warn "generic tests do not need XFS, but upstream ./configure does;"
        warn "install xfsprogs-devel if the build stops at that check."
    fi
    if ! probe_header attr/xattr.h && ! probe_header sys/xattr.h; then
        warn "no xattr headers found (libattr-devel); attr/acl tests will skip."
    fi
    have_cmd xfs_io || warn "xfs_io not found (xfsprogs); most curated generic tests will skip."
    have_cmd bc || warn "bc not found; several generic tests will skip."
    have_cmd getfattr || warn "getfattr/setfattr not found (attr); xattr tests may skip."
}

check_prefix() {
    if [ -e "$PREFIX" ]; then
        [ -d "$PREFIX" ] || die "prefix $PREFIX exists and is not a directory"
        [ -w "$PREFIX" ] || die "prefix $PREFIX is not writable (re-run with sudo)"
    else
        local parent
        parent="$(dirname "$PREFIX")"
        [ -d "$parent" ] || die "parent of prefix $PREFIX does not exist"
        [ -w "$parent" ] || die "cannot create $PREFIX (re-run with sudo)"
    fi
}

already_installed() {
    [ -z "${XFSTESTS_FORCE:-}" ] || return 1
    [ -x "$PREFIX/check" ] || return 1
    [ -f "$MARKER" ] || return 1
    grep -q "commit=$XFSTESTS_COMMIT" "$MARKER" 2>/dev/null
}

main() {
    check_dependencies
    check_prefix
    if already_installed; then
        echo ">> xfstests $XFSTESTS_TAG already installed at $PREFIX"
        echo ">> (set XFSTESTS_FORCE=1 to rebuild)"
        exit 0
    fi

    work="$(mktemp -d /tmp/cvtest-xfstests-${XFSTESTS_TAG//\//_}.XXXXXX)"
    cleanup() { [ -z "$work" ] || rm -rf "$work"; }
    trap cleanup EXIT

    echo ">> Cloning xfstests $XFSTESTS_TAG from $XFSTESTS_REPO ..."
    git clone --quiet --depth 1 --branch "$XFSTESTS_TAG" \
        "$XFSTESTS_REPO" "$work/src" \
        || die "cannot clone $XFSTESTS_TAG from $XFSTESTS_REPO"

    local head
    head="$(git -C "$work/src" rev-parse HEAD)"
    [ "$head" = "$XFSTESTS_COMMIT" ] \
        || die "tag $XFSTESTS_TAG points at $head, expected commit $XFSTESTS_COMMIT; refusing a moved pin"

    # FSTYP=fuse assumes the helper passes the dummy *_DEV through as the
    # mount source; curvine-fuse hardcodes its own. See the patch header.
    local patch_file
    patch_file="$(cd "$(dirname "$0")" && pwd)/xfstests-fuse.patch"
    [ -f "$patch_file" ] || die "missing $patch_file"
    git -C "$work/src" apply "$patch_file" \
        || die "cannot apply $patch_file to $XFSTESTS_TAG"

    echo ">> Building (make -j$JOBS) ..."
    ( cd "$work/src" && make -j"$JOBS" ) \
        || die "build failed; check gcc/make/autoconf/libtool and xfsprogs-devel, then re-run"

    [ -x "$work/src/check" ] || die "build produced no ./check"
    [ -d "$work/src/tests/generic" ] || die "build produced no tests/generic"
    [ -f "$work/src/tests/generic/group.list" ] \
        || die "build produced no tests/generic/group.list; the group build step failed"

    echo ">> Installing tree into $PREFIX ..."
    install -d "$PREFIX"
    tar -C "$work/src" --exclude=./.git -cf - . \
        | tar -C "$PREFIX" -xf - \
        || die "cannot copy the built tree into $PREFIX"

    printf 'tag=%s\ncommit=%s\ninstalled=%s\n' \
        "$XFSTESTS_TAG" "$XFSTESTS_COMMIT" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
        > "$MARKER"

    [ -x "$PREFIX/check" ] || die "$PREFIX/check missing after install"
    [ -d "$PREFIX/tests/generic" ] || die "$PREFIX/tests/generic missing after install"
    echo ">> xfstests $XFSTESTS_TAG ($XFSTESTS_COMMIT) installed at $PREFIX"
    echo ">> run: cd $PREFIX && ./check generic/001"
}

main "$@"
