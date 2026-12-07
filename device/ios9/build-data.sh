#!/bin/sh
# SPDX-License-Identifier: MIT
set -eu
src=$(CDPATH= cd -- "$(dirname "$0")" && pwd)
build="$src/.build"
mkdir -p "$build/data/tmp" "$build/module-cache"
export TMPDIR="$build/data/tmp" CLANG_MODULE_CACHE_PATH="$build/module-cache"
sdk=$(xcrun --sdk iphoneos --show-sdk-path)
set --
for unit in resize_hfs_device mounted_darwin data_layout data_darwin data_cli operation layout shrink_steps; do
    obj="$build/data/$unit.o"
    xcrun --sdk iphoneos clang -arch armv7 -miphoneos-version-min=9.0 -std=c11 \
        -isysroot "$sdk" -marm -Os -fno-builtin -Wall -Wextra -Werror \
        -DRESIZE_HFS_DATA_CLI -c "$src/$unit.c" -o "$obj"
    set -- "$@" "$obj"
done
# ld uses the output basename when deriving the executable UUID.
work=$(mktemp -d "$build/data/link.XXXXXXXX")
bin="$work/resize-hfs"
trap 'rm -f "$bin"; rmdir "$work"' EXIT
xcrun --sdk iphoneos clang -arch armv7 -miphoneos-version-min=9.0 -nostdlib "$@" \
    "$src/libSystem-armv7.tbd" "$src/IOKit-armv7.tbd" "$src/CoreFoundation-armv7.tbd" -o "$bin"
/usr/bin/codesign --force --sign - --identifier ca.resize-hfs.p105 --digest-algorithm=sha1,sha256 "$bin"
/usr/bin/codesign --verify --strict "$bin"
python3 "$src/audit.py" --data-cli "$bin" > "$build/data/binary-audit.json"
chmod 755 "$bin"
mv -f "$bin" "$build/resize-hfs"
echo "Signed ARMv7 iOS 9 CLI: $build/resize-hfs"
