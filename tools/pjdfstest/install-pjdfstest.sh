#!/usr/bin/env bash
# Install a pinned pjdfstest tree into a target prefix (default /opt/pjdfstest).
#
# Pinned upstream commit: 85a8aea9e685999ef0540392fd80535f873d7ff7 (0.1 + later
# fixes). Pin by commit, not by the 0.1 tag: the tag is lightweight and can be
# moved, while the CI gate must be reproducible.
#
# Prereqs: gcc, make, autoconf >= 2.61, automake >= 1.15, perl + TAP::Harness
# (the `prove` command), and root for the test run itself.
#
# Layout matters: tests/misc.sh walks up from the .t file to find the
# `pjdfstest` binary and tests/conf, so the compiled binary must sit at the
# prefix root and the tests must stay in <prefix>/tests/.
#
# Usage: tools/pjdfstest/install-pjdfstest.sh [prefix]   (default /opt/pjdfstest)
set -euo pipefail

PJDFSTEST_COMMIT="${PJDFSTEST_COMMIT:-85a8aea9e685999ef0540392fd80535f873d7ff7}"
PJDFSTEST_SHA256="${PJDFSTEST_SHA256:-2005cdd83b76204177cf136792b1f2058a7418b4fc5b203f51274a698547d754}"
PREFIX="${1:-/opt/pjdfstest}"
TARBALL="pjdfstest-${PJDFSTEST_COMMIT}.tar.gz"
URL="https://github.com/pjd/pjdfstest/archive/${PJDFSTEST_COMMIT}.tar.gz"
WORKDIR="$(mktemp -d /tmp/cvtest-pjdfstest-${PJDFSTEST_COMMIT}.XXXXXX)"

cleanup() { rm -rf "$WORKDIR"; }
trap cleanup EXIT

echo ">> Downloading pjdfstest ${PJDFSTEST_COMMIT} ..."
curl -fsSL --retry 8 --retry-all-errors --retry-delay 5 \
    -o "${WORKDIR}/${TARBALL}" "$URL"
echo "${PJDFSTEST_SHA256}  ${WORKDIR}/${TARBALL}" | sha256sum -c -

echo ">> Building ..."
tar -xzf "${WORKDIR}/${TARBALL}" -C "$WORKDIR"
cd "${WORKDIR}/pjdfstest-${PJDFSTEST_COMMIT}"
autoreconf -ifs
./configure > /dev/null
make pjdfstest

echo ">> Installing into ${PREFIX} ..."
install -d -m 0755 "$PREFIX"
install -m 0755 pjdfstest "${PREFIX}/pjdfstest"
install -d -m 0755 "${PREFIX}/tests"
cp -a tests/. "${PREFIX}/tests/"

test -x "${PREFIX}/pjdfstest" || { echo "ERROR: ${PREFIX}/pjdfstest missing" >&2; exit 1; }
test -r "${PREFIX}/tests/conf" || { echo "ERROR: ${PREFIX}/tests/conf missing" >&2; exit 1; }
echo ">> pjdfstest ${PJDFSTEST_COMMIT} installed at ${PREFIX}"
