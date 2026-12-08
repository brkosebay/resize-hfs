# N42 LwVM commit replay

`emulate_commit.py` runs the iPhone 5 (N42) iOS 8.4.1 (12H321) LightweightVolumeManager
code on a proposed fake-GPT write under Unicorn and reports what the kernel would do:
return value, lock-out flag, key-store call, both header writes, and every unmap
request with IOStorageFamily's own `IOMedia::unmap` validation. It also replays four
bad proposals that must be refused before any write.

```sh
python3 -m venv venv && venv/bin/pip install unicorn
sh device/ios8-n42/build.sh
device/ios8-n42/.build/host-dryrun CAPTURE OUT 3221225472
venv/bin/python -I lab/n42/emulate_commit.py KERNELCACHE.bin CAPTURE/l0.bin \
    OUT/gpt-rewrite-3221225472.bin OUT/lwvm-after-3221225472.bin OUT/emu-after.bin
```

The kernelcache (decompressed Mach-O) and the device headers are private inputs;
nothing from them is stored here.

`emulate_effaceable.py KERNELCACHE.bin [GROUPS...]` runs the shipped
AppleEffaceableStorage SetLocker/commit and copy validator against a modelled
program-once NAND, cutting power (torn and clean) and failing I/O at every device
mutation of an `LwVM` locker re-store, then applies the boot scan's
highest-generation rule. It reports whether the `LwVM`, `BAG1` and `Dkey` lockers
survive each case.

`emulate_commit.py --roundtrip KERNELCACHE.bin CAPTURE/l0.bin OUT/gpt-rewrite-3221225472.bin`
runs the commit with the shipped key copy and `_setEffaceableKeys`, then the shipped
`_loadPartitionKeys`/`_getEffaceableKeys` on the rebuilt partitions (AES and the
effaceable store mocked consistently), and checks that the new Data partition gets
the same key back.
