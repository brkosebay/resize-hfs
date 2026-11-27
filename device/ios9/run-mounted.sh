#!/bin/sh
# SPDX-License-Identifier: MIT
# Run from a local iPad terminal after transferring the signed reader by AFC.
set -u
cd "$(dirname "$0")" || exit 1
output=$(mktemp ./mounted-result.XXXXXX) || exit 1
(
    chmod u+x ./resize-hfs-device && ./resize-hfs-device inspect
) > "$output" 2>&1
status=$?
cat "$output"
mv -f "$output" mounted-result.txt || exit 1
exit "$status"
