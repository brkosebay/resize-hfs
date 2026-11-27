#!/bin/sh
# SPDX-License-Identifier: MIT
set -eu
task_dir=$(CDPATH= cd -- "$(dirname "$0")" && pwd)
task_build_dir="$task_dir/.build"
mkdir -p "$task_build_dir/tmp" "$task_build_dir/module-cache"
export TMPDIR="$task_build_dir/tmp"
export CLANG_MODULE_CACHE_PATH="$task_build_dir/module-cache"
task_sdk=$(xcrun --sdk iphoneos --show-sdk-path)
for unit in resize_hfs_device mounted_darwin; do
    xcrun --sdk iphoneos clang -std=c11 -arch armv7 -miphoneos-version-min=9.0 \
        -isysroot "$task_sdk" -marm -Os -fno-builtin -Wall -Wextra -Werror \
        -c "$task_dir/$unit.c" -o "$task_build_dir/$unit.o"
done
xcrun --sdk iphoneos clang -arch armv7 -miphoneos-version-min=9.0 -nostdlib \
    "$task_build_dir/resize_hfs_device.o" "$task_build_dir/mounted_darwin.o" \
    "$task_dir/libSystem-armv7.tbd" "$task_dir/IOKit-armv7.tbd" "$task_dir/CoreFoundation-armv7.tbd" \
    -o "$task_build_dir/resize-hfs-device"
python3 "$task_dir/audit.py" --mounted "$task_build_dir/resize-hfs-device" \
    > "$task_build_dir/mounted-binary-audit.json"
echo 'Built unsigned ARMv7 mounted-volume reader.'
