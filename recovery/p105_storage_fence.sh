#!/bin/busybox sh
# SPDX-License-Identifier: MIT
# Fence every P105 internal block node before the recovery transport starts.
set -eu

sys_block=${P105_SYS_BLOCK:-/sys/class/block}
dev_root=${P105_DEV_ROOT:-/dev}
mountinfo=${P105_MOUNTINFO:-/proc/self/mountinfo}
marker=${P105_FENCE_MARKER:-/run/p105-storage-fence}
blockdev=${P105_BLOCKDEV:-blockdev}
sleep_command=${P105_FENCE_SLEEP:-sleep}
wait_seconds=${P105_FENCE_WAIT:-60}

fail()
{
	echo "p105 storage fence: $*" >&2
	exit 1
}

case "$wait_seconds" in
	''|*[!0-9]*) fail "invalid wait bound" ;;
esac
[ "$wait_seconds" -gt 1 ] || fail "wait bound is too short"

whole=
signature=
stable=0
elapsed=0
while [ "$elapsed" -lt "$wait_seconds" ]; do
	whole=
	whole_count=0
	for node in "$sys_block"/applesftl[0-9]*; do
		[ -e "$node/dev" ] || continue
		name=${node##*/}
		suffix=${name#applesftl}
		case "$suffix" in ''|*[!0-9]*) continue ;; esac
		[ ! -e "$node/partition" ] || continue
		whole=$name
		whole_count=$((whole_count + 1))
	done
	[ "$whole_count" -le 1 ] || fail "more than one whole applesftl disk"
	if [ "$whole_count" -eq 1 ]; then
		nodes=
		children=0
		unexpected=0
		for node in "$sys_block"/applesftl*; do
			[ -e "$node/dev" ] || continue
			name=${node##*/}
			if [ "$name" = "$whole" ]; then
				:
			else
				suffix=${name#"$whole"p}
				case "$name:$suffix" in
					"$whole"p*:*[!0-9]*|"$whole"p*:) unexpected=1; continue ;;
					"$whole"p*:*) ;;
					*) unexpected=1; continue ;;
				esac
				[ -e "$node/partition" ] || { unexpected=1; continue; }
				children=$((children + 1))
			fi
			nodes="$nodes $name"
		done
		[ "$unexpected" -eq 0 ] || fail "unexpected applesftl block node"
		current="$whole:$children:$nodes"
		if [ "$children" -ge 2 ] && [ "$current" = "$signature" ]; then
			stable=$((stable + 1))
		else
			stable=0
			signature=$current
		fi
		[ "$stable" -ge 1 ] && break
	fi
	elapsed=$((elapsed + 1))
	"$sleep_command" 1
done
[ -n "$whole" ] && [ "$stable" -ge 1 ] || fail "one settled applesftl disk with two partitions did not appear"

# A holder or mount means the recovery environment no longer owns an idle disk.
for name in $nodes; do
	node=$sys_block/$name
	for holder in "$node"/holders/*; do
		[ ! -e "$holder" ] || fail "$name has an active holder"
	done
	dev=$(cat "$node/dev")
	if awk -v dev="$dev" '$3 == dev { found=1 } END { exit !found }' "$mountinfo"; then
		fail "$name is mounted"
	fi
	path=$dev_root/$name
	if [ "${P105_FENCE_TEST:-0}" = 1 ]; then
		[ -e "$path" ] || fail "$path is missing"
	else
		[ -b "$path" ] || fail "$path is not a block device"
	fi
done

# Fence the parent first, then retain an explicit fence on every current child.
"$blockdev" --setro "$dev_root/$whole"
for name in $nodes; do
	[ "$name" = "$whole" ] || "$blockdev" --setro "$dev_root/$name"
done
for name in $nodes; do
	[ "$(cat "$sys_block/$name/ro")" = 1 ] || fail "$name did not become read-only"
done

umask 077
staged=$marker.tmp.$$
trap 'rm -f "$staged"' EXIT HUP INT TERM
{
	echo resize-hfs.p105-storage-fence.v1
	echo whole=$whole
	for name in $nodes; do echo node=$name; done
} > "$staged"
chmod 600 "$staged"
mv "$staged" "$marker"
trap - EXIT HUP INT TERM
