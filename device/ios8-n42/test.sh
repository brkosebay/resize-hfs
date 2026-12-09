#!/bin/sh
# SPDX-License-Identifier: MIT
set -eu
src=$(CDPATH= cd -- "$(dirname "$0")" && pwd)
build=$(mktemp -d)
trap 'rm -rf "$build"' EXIT
if [ "$#" -eq 0 ]; then
    set -- "$src/../../Fixtures/n42/installed.bin" "$src/../../Fixtures/n42/released.bin"
fi
xcrun clang -std=c11 -O1 -Wall -Wextra -Werror -o "$build/test-layout" \
    "$src/test_layout.c" "$src/n42_layout.c"
"$build/test-layout" "$@"
