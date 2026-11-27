#!/bin/sh
# SPDX-License-Identifier: MIT
# Stage as /var/mobile/Media/resize-hfs-<32 lowercase hex>/capture.sh.
# For the measured iPad2,5/13G36 with a 64 GB disk and 40 GiB mounted Data.
PATH=/usr/bin:/bin:/usr/sbin:/sbin
export PATH LC_ALL=C
umask 077
media=/var/mobile/Media
nodes=/dev

fail() {
    { printf 'error: %s\n' "$1" > status.tmp && mv -f status.tmp status.txt; } ||
        printf 'error: %s\n' "$1" > status.txt
    printf '%s\n' "$1" >&2
    exit 1
}

stage=${0%/*}
nonce=${stage##*/resize-hfs-}
if [ "$#" != 0 ] || [ "$0" != "$media/resize-hfs-$nonce/capture.sh" ] ||
   [ "${#nonce}" != 32 ] || [ -L "$stage" ]; then
    echo 'Run the staged capture.sh using its full path.' >&2
    exit 1
fi
case $nonce in *[!0123456789abcdef]*) echo 'Invalid capture nonce.' >&2; exit 1;; esac
cd "$stage" && mkdir result && cd result || exit 1
printf '%s\n' "$nonce" > nonce.txt && printf 'running\n' > status.txt || exit 1
trap 'fail "Capture interrupted."' HUP INT TERM

# This named disk was independently observed on the paired P105. A check
# here can report EACCES even if this terminal lacks df. It selects no
# input for dd; all metadata reads use the mounted names below.
block_node() { [ ! -L "$1" ] && [ -b "$1" ]; }
if block_node "$nodes/disk0"; then
    ( : 3< "$nodes/disk0" ) 2>/dev/null ||
        fail "The current terminal account cannot open $nodes/disk0 for reading."
fi

# Parse strict, unwrapped POSIX df rows. Both mounts must belong to the
# same diskNsM provider and match the measured filesystem sizes.
mounts() {
    df -kP / /private/var > "$1" || return 1
    system= data=
    while read -r device total used available percent mount extra; do
        case "$device" in
            Filesystem) continue;;
            /dev/disk*) ;;
            *) return 1;;
        esac
        [ -z "$extra" ] || return 1
        bsd=${device#/dev/}
        parts=${bsd#disk}
        unit=${parts%%s*}
        parts=${parts#*s}
        container=${parts%%s*}
        slice=${parts#*s}
        for part in "$unit" "$container" "$slice"; do
            case "$part" in ''|*[!0-9]*) return 1;; esac
        done
        [ "$bsd" = "disk${unit}s${container}s${slice}" ] || return 1
        case "$mount" in
            /) [ -z "$system" ] && [ "$total" = 2652500 ] || return 1; system=$bsd;;
            /private/var) [ -z "$data" ] && [ "$total" = 41943040 ] || return 1; data=$bsd;;
            *) return 1;;
        esac
    done < "$1"
    [ -n "$system" ] && [ -n "$data" ] && [ "$system" != "$data" ] &&
        [ "${system%s*}" = "${data%s*}" ] || return 1
    data_parent=${data%s*}
    whole=${data_parent%s*}
}

command -v df >/dev/null || fail 'Required command missing: df.'
mounts df-before.txt || fail 'Expected mounted System and 40 GiB Data on the same P105 container in df -kP.'
initial_data=$data
initial_system=$system
initial_whole=$whole

# Open for reading before requiring optional registry inspection utilities.
# The subshell contains any fatal redirection error from a special builtin.
for bsd in "$whole" "$data"; do
    node=$nodes/$bsd
    block_node "$node" || fail "Expected a block device at $node."
    ( : 3< "$node" ) 2>/dev/null ||
        fail "The current terminal account cannot open $node for reading."
done
for tool in sysctl ioreg stat od tr dd cmp wc cp cat mv; do
    command -v "$tool" >/dev/null || fail "Required command missing: $tool."
done

identity() {
    sysctl -n hw.machine kern.osversion > "$1" &&
        [ "$(cat "$1")" = "$(printf 'iPad2,5\n13G36')" ]
}
registry() {
    # Limit the size of each inventory file. POSIX ulimit -f uses 512-byte
    # units. The importer also enforces a 16 MiB limit and parses the tree.
    ( ulimit -f 32768 &&
      { ioreg -a -i -l -p IOService -r -c IOMedia > "$1" 2>/dev/null ||
        ioreg -a -l -p IOService -r -c IOMedia > "$1"; } ) && [ -s "$1" ]
}
identity identity-before.txt || fail 'Expected sysctl to identify iPad2,5 on build 13G36.'
registry ioreg-before.plist || fail 'An IOMedia archive from ioreg -a is required.'

# Darwin stat with no pathname fstats stdin. %Hp is 6 for a block device.
fd_identity() { stat -f '%Hp:%Hr:%Lr'; }
device_number() {
    number=$(fd_identity < "$1") || return 1
    case "$number" in 6:*:*) ;; *) return 1;; esac
    pair=${number#6:}
    major=${pair%:*}
    minor=${pair#*:}
    case "$major:$minor" in :*|*:|*[!0-9:]*) return 1;; esac
    [ "$pair" = "$major:$minor" ] && printf '%s\n' "$number"
}
whole_number=$(device_number "$nodes/$whole") &&
    data_number=$(device_number "$nodes/$data") &&
    [ "$whole_number" != "$data_number" ] || fail 'Could not identify distinct System disk and Data block devices using BSD stat.'
printf 'whole %s %s\ndata %s %s\n' "$whole" "$whole_number" "$data" "$data_number" > devices.txt ||
    fail 'Could not save block device numbers.'

# Each aligned 4 KiB input has its own newly opened and checked descriptor.
# Only the actual 512-byte HFS header exits the trimming pipeline.
block() (
    bsd=$1 expected=$2 skip=$3
    block_node "$nodes/$bsd" && exec 3< "$nodes/$bsd" || exit 1
    [ "$(fd_identity <&3)" = "$expected" ] || exit 1
    dd bs=4096 skip="$skip" count=1 <&3 2>/dev/null
)
whole_header() {
    block "$whole" "$whole_number" "$1" > "$2" && [ "$(stat -f '%z' "$2")" = 4096 ]
}
hfs_header() {
    # Consume the whole input to prevent a broken pipe. The second dd saves
    # only the requested header; wc verifies the unneeded suffix arrived.
    block "$data" "$data_number" "$1" | (
        dd bs=512 count="$2" of=/dev/null 2>/dev/null &&
        dd bs=512 count=1 > "$3" 2>/dev/null &&
        bytes=$(wc -c) && [ "$((bytes + 0))" = "$((4096 - 512 * ($2 + 1)))" ]
    ) && [ "$(stat -f '%z' "$3")" = 512 ]
}
hex() { od -An -tx1 -j "$1" -N "$2" "$3" | tr -d '[:space:]'; }

whole_header 0 lwvm-primary.bin || fail 'Could not read the entire primary LwVM header.'
[ "$(hex 0 16 lwvm-primary.bin)" = 6a9088cf8afd630ae351e24887e0b98b ] &&
    [ "$(hex 32 8 lwvm-primary.bin)" = 0080b2e60e000000 ] ||
    fail 'The disk does not have the expected 64,000,000,000-byte LwVM header.'
whole_header 16383 lwvm-backup.bin && cmp -s lwvm-primary.bin lwvm-backup.bin ||
    fail 'The 64 GB LwVM backup header is missing or differs.'
hfs_header 0 2 hfs-primary.bin || fail 'Could not read the primary Data volume header.'
[ "$(hex 0 4 hfs-primary.bin)" = 48580005 ] &&
    [ "$(hex 40 8 hfs-primary.bin)" = 0000100000a00000 ] ||
    fail 'Mounted Data does not have the expected 40 GiB HFSX block geometry.'
hfs_header 10485759 6 hfs-alternate.bin && cp hfs-alternate.bin hfs-provider-alternate.bin ||
    fail 'Could not read the 40 GiB alternate Data header.'

hfs_header 0 2 hfs-primary-after.bin &&
    whole_header 0 lwvm-primary-after.bin && whole_header 16383 lwvm-backup-after.bin ||
    fail 'Could not repeat the primary Data and both LwVM header reads.'
cmp -s lwvm-primary.bin lwvm-primary-after.bin && cmp -s lwvm-backup.bin lwvm-backup-after.bin ||
    fail 'LwVM changed during capture.'
mounts df-after.txt && [ "$data" = "$initial_data" ] && [ "$system" = "$initial_system" ] &&
    [ "$whole" = "$initial_whole" ] || fail 'System or Data mounts changed during capture.'
identity identity-after.txt && registry ioreg-after.plist || fail 'Could not repeat the device and provider inventory.'
printf 'complete\n' > status.tmp && mv -f status.tmp status.txt || exit 1
printf '%s\n' 'Captured headers. The host importer will check the providers, headers and physical map.'
