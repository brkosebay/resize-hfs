#!/bin/sh
# SPDX-License-Identifier: MIT
# Build resize-hfs-n42 for the iPhone 5 (armv7, iOS 8.4.1 12H321) and the host dry run.
# iOS 8 accepts only SHA-1 code directories, so the binary is signed with ldid -Hsha1
# (as scripts/a6/build-n42tool.sh in linux-a9 does for kloader-class tools).
set -eu
src=$(CDPATH= cd -- "$(dirname "$0")" && pwd)
build="$src/.build"
mkdir -p "$build"
sdk=$(xcrun --sdk iphoneos --show-sdk-path)
set --
for unit in "$src/n42_layout.c" "$src/n42_darwin.c" "$src/n42_cli.c" \
            "$src/../ios9/mounted_darwin.c" "$src/../ios9/resize_hfs_device.c"; do
    obj="$build/$(basename "$unit" .c).o"
    # -marm: Xcode's linker writes LC_MAIN without the Thumb bit on armv7.
    xcrun clang -target armv7-apple-ios8.0 -isysroot "$sdk" -marm -Os -std=c11 -fno-builtin \
        -U_FORTIFY_SOURCE -D_FORTIFY_SOURCE=0 -Wall -Wextra -Werror -DRESIZE_HFS_DATA_CLI \
        -c "$unit" -o "$obj"
    set -- "$@" "$obj"
done
bin="$build/resize-hfs-n42.tmp"
xcrun clang -target armv7-apple-ios8.0 -isysroot "$sdk" -nostdlib "$@" \
    "$src/libSystem-armv7.tbd" "$src/../ios9/IOKit-armv7.tbd" "$src/../ios9/CoreFoundation-armv7.tbd" -o "$bin"
ldid -Hsha1 -Ica.resize-hfs.n42 -S "$bin"
# Every import must come from libSystem, IOKit or CoreFoundation as iOS 8 ships them.
otool -L "$bin"
nm -u "$bin" | tr '\n' ' '; echo
entry=$(otool -l "$bin" | awk '/entryoff/ {print $2}')
[ $((entry & 1)) = 0 ] || { echo "error: odd LC_MAIN entry" >&2; exit 1; }
chmod 755 "$bin"
mv -f "$bin" "$build/resize-hfs-n42"
xcrun clang -std=c11 -O1 -Wall -Wextra -Werror -o "$build/host-dryrun" "$src/host_dryrun.c" "$src/n42_layout.c"
shasum -a 256 "$build/resize-hfs-n42" "$build/host-dryrun"
echo "Signed ARMv7 iOS 8 helper: $build/resize-hfs-n42"
