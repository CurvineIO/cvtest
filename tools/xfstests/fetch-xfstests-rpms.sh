#!/usr/bin/env bash
# Fetch the exact RPMs the pinned curvine-tests image lacks for xfstests.
# The image's dnf repos hang behind the gateway, so the overlay installs these
# pinned files with rpm(8) instead of resolving from metadata at build time.
set -euo pipefail

DEST="${1:-/tmp/xfstests-rpms}"
BASE="https://dl.rockylinux.org/pub/rocky/9"
PACKAGES=(
  "64f72c119f61019dce9b66c2f6f6795d9e928e317613beeb7578bebaafe7d946 $BASE/BaseOS/x86_64/os/Packages/a/attr-2.6.0-2.el9.x86_64.rpm"
  "5542409e4afb408523c79061e5c830387178e08e36ef9a65600261c35dde99ba $BASE/BaseOS/x86_64/os/Packages/b/bc-1.07.1-14.el9.x86_64.rpm"
  "79640ebf65ec87e759b4db3cc39f27fa22f488376e3c622fca97577873d3a0f7 $BASE/BaseOS/x86_64/os/Packages/d/device-mapper-1.02.207-6.el9.x86_64.rpm"
  "0bd07d9a284fcf6b71293f0ee70d8c7476ff35f1bda2c201efa34d60641b0d65 $BASE/BaseOS/x86_64/os/Packages/d/device-mapper-libs-1.02.207-6.el9.x86_64.rpm"
  "db6de0d12290515bae943edf31084a8e1061872f32c9af0323e1025cd6c3620e $BASE/BaseOS/x86_64/os/Packages/i/inih-49-6.el9.x86_64.rpm"
  "4ea3de23137bf95ecd76f8909d83ea31f7f98554a5ebecb6c18d00ad4b68c350 $BASE/BaseOS/x86_64/os/Packages/l/libacl-2.4.0-2.el9.x86_64.rpm"
  "d634ab430bbf633f1fe9c3a9c419391158db6a7dfac69c2e3b74568dc252ec17 $BASE/BaseOS/x86_64/os/Packages/l/libattr-2.6.0-2.el9.x86_64.rpm"
  "9115f3ec621316ccc39d7dbf09652236316f348d4c33d295eddf5a50080c0eef $BASE/BaseOS/x86_64/os/Packages/u/userspace-rcu-0.12.1-6.el9.x86_64.rpm"
  "6a31f0b71f7d8ebc4099c50ad9093a9ed5dd8766ab036b8640290308146ab3f8 $BASE/BaseOS/x86_64/os/Packages/x/xfsprogs-6.4.0-10.el9_9.x86_64.rpm"
  "b1d5e78f41bde31f8962a5b72c474cfa48ec12e05a41d87df4072529d2cedcb7 $BASE/AppStream/x86_64/os/Packages/l/libacl-devel-2.4.0-2.el9.x86_64.rpm"
  "d2b686e348f22db60a736d6bb4488abd1ac4d510d7999002cd75822752948d73 $BASE/AppStream/x86_64/os/Packages/l/libattr-devel-2.6.0-2.el9.x86_64.rpm"
  "25d09c8ce52f068180e1440c8fedced1a91cc3b63938c617407748c1278fa98a $BASE/AppStream/x86_64/os/Packages/x/xfsprogs-devel-6.4.0-10.el9_9.x86_64.rpm"
)

mkdir -p "$DEST"
for entry in "${PACKAGES[@]}"; do
    sha="${entry%% *}"
    url="${entry#* }"
    name="$(basename "$url")"
    if [ -f "$DEST/$name" ] && echo "$sha  $DEST/$name" | sha256sum -c - >/dev/null 2>&1; then
        continue
    fi
    curl -fsSL --retry 3 --connect-timeout 20 -o "$DEST/$name" "$url"
    echo "$sha  $DEST/$name" | sha256sum -c -
done
