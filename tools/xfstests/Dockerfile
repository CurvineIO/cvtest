# Overlay that unblocks xfstests: the pinned curvine-tests image lacks
# libacl-devel and xfsprogs, so tools/xfstests/install-xfstests.sh aborts.
# The base digest is the one M1/M2 lanes pin, and the extra RPMs are fetched
# with checksums because the image's own dnf repos hang behind the gateway.
# Internal hosts cannot resolve the Docker Hub digest; override BASE with the
# locally loaded image's tag (--build-arg BASE=curvine/curvine-tests:cloud).
ARG BASE=curvine/curvine-tests@sha256:7f756193ea488421699421eaaae451210f20cbb06a6ef6f17d6628f241d7a892
FROM ${BASE}

COPY tools/xfstests/fetch-xfstests-rpms.sh /tmp/fetch-xfstests-rpms.sh
RUN bash /tmp/fetch-xfstests-rpms.sh /tmp/rpms \
    && rpm -Uvh --replacepkgs --nodeps /tmp/rpms/*.rpm \
    && ldconfig \
    && rm -rf /tmp/rpms /tmp/fetch-xfstests-rpms.sh \
    && xfs_io -V \
    && test -f /usr/include/sys/acl.h \
    && test -f /usr/include/xfs/xfs.h

COPY tools/xfstests/xfstests-fuse.patch /tmp/xfstests-fuse.patch
COPY tools/xfstests/install-xfstests.sh /tmp/install-xfstests.sh
RUN bash /tmp/install-xfstests.sh /opt/xfstests \
    && rm -f /tmp/install-xfstests.sh /tmp/xfstests-fuse.patch
