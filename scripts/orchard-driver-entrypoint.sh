#!/bin/sh
# SPDX-License-Identifier: MIT
set -eu

case $0 in
	*/*) entry=$0 ;;
	*) entry=./$0 ;;
esac
directory=${entry%/*}
root=$(CDPATH= cd -P "$directory/.." && pwd -P)
exec /usr/bin/python3 -I -S -B "$root/libexec/orchard-driver-launcher.py" "$@"
