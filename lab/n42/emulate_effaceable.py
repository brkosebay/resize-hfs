#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Power-cut replay of the iOS 8.4.1 (12H321) AppleEffaceableStorage locker commit.

Runs the shipped ARMv7 core of AppleEffaceableStorage (kext 0x80a69000) from a
private, decompressed N42 kernelcache under Unicorn: SetLocker (0x80a6b910),
which rebuilds the locker list from the committed page (0x80a6b704) and commits
(0x80a6b454: new generation into the next group, readback confirmation in
0x80a6aff0, efface of the old group afterwards), plus the copy extractor
(0x80a6adac) and copy validator (0x80a6ae0c) the boot scan uses. The NAND below
the core's group/unit interface is a Python model: erase sets 0xff, a unit can
be programmed once after an erase, and a power cut can tear the unit being
written. Platform services (alloc, mem*, random, checksum, properties, log) are
mocks; the checksum is a CRC32 chain used consistently for writing and checking.

After every cut the "reboot" applies the boot scan's rule (0x80a69df0: the
highest generation among valid copies wins; older groups are effaced) using the
real extractor and validator, and parses the lockers from the winning page.

  emulate_effaceable.py KERNELCACHE_BIN [GROUPS ...]
"""
import json
import struct
import sys
import zlib

from emulate_commit import Emu, Stop, HOOKS, F  # noqa: F401  (shared mapping and kernel mocks)
from unicorn.arm_const import UC_ARM_REG_R0, UC_ARM_REG_R1

SET_LOCKER = 0x80a6b910
EXTRACT_COPY = 0x80a6adac
VALID_COPY = 0x80a6ae0c
TAG_LWVM = 0x4c77564d     # 'LwVM' (LightweightVolumeManager 0x80a740d0)
TAG_BAG1 = 0x42414731     # 'BAG1'
TAG_DKEY = 0x446b6579     # 'Dkey'
P_BASE, D_BASE = HOOKS + 0x100, HOOKS + 0x400
UNITS, UNIT_SIZE = 2, 0x1000      # 2 units of 4 copies per group: a small, honest model


class PowerCut(Exception):
    pass


class EffEmu(Emu):
    def __init__(self, kc, groups):
        super().__init__(kc)
        self.G = groups
        self.nand = {(g, u): bytearray(b'\xff' * UNIT_SIZE) for g in range(groups) for u in range(UNITS)}
        self.ops, self.cut_at, self.tear, self.fail_at = 0, None, True, None
        self.props, self.msgs = {}, []
        self.P = self._table(P_BASE, {4: 'alloc', 8: 'free', 0xc: 'memset', 0x10: 'memcpy', 0x14: 'memcmp',
                                      0x18: 'random', 0x1c: 'p1c', 0x20: 'checksum', 0x24: 'setprop',
                                      0x28: 'p28', 0x2c: 'log'}, 0x40)
        self.D = self._table(D_BASE, {4: 'groups', 8: 'units', 0xc: 'unitsize', 0x10: 'erase',
                                      0x14: 'write', 0x18: 'read'}, 0x40, nulls=(0x1c, 0x20, 0x24))
        S = self.alloc(0x40)
        self.S, self.H = S, self.alloc(4)
        self.w32(self.H, S)
        for off, size in ((0xc, 0x400), (0x10, 0x400), (0x14, 0x400), (0x18, UNIT_SIZE)):
            self.w32(S + off, self.alloc(size))
        self.w32(S + 0x20, 0)
        self.w32(S + 0x24, S + 0x20)
        self.w32(S + 0x28, self.P)
        self.w32(S + 0x2c, self.D)
        self.uc.mem_write(S + 2, b'\x01')            # formatted
        self.w32(S + 4, 0)
        self.w32(S + 8, groups - 1)                  # first commit goes to group 0

    def _table(self, base, names, size, nulls=()):
        t = self.alloc(size)
        for off in range(4, size, 4):
            if off in names:
                self.w32(t + off, (base + off) | 1)
                self.fake[base + off] = names[off]
            elif off in nulls:
                self.w32(t + off, 0)
        return t

    def _hooks(self, uc, address, size, _):
        name = self.fake.get(address)
        if name not in ('alloc', 'free', 'memset', 'memcpy', 'memcmp', 'random', 'checksum', 'setprop',
                        'log', 'p1c', 'p28', 'groups', 'units', 'unitsize', 'erase', 'write', 'read'):
            return super()._hooks(uc, address, size, _)
        a = self.args(6)
        if name == 'alloc':
            self.ret(self.alloc(a[1]))
        elif name in ('free', 'p1c', 'p28'):
            self.ret(0)
        elif name == 'memset':
            uc.mem_write(a[1], bytes([a[2] & 0xff]) * a[3]); self.ret(a[1])
        elif name == 'memcpy':
            uc.mem_write(a[1], self.rd(a[2], a[3])); self.ret(a[1])
        elif name == 'memcmp':
            self.ret(0 if self.rd(a[1], a[3]) == self.rd(a[2], a[3]) else 1)
        elif name == 'random':
            uc.mem_write(a[1], bytes((i * 29 + 7) & 0xff for i in range(a[2]))); self.ret(0)
        elif name == 'checksum':
            acc, buf, n = a[1], a[2], a[3]
            self.ret(0 if buf == 0 else zlib.crc32(self.rd(buf, n), acc))
        elif name == 'setprop':
            self.props[self.cstr(a[1])] = a[2]; self.ret(0)
        elif name == 'log':
            self.msgs.append(self.cstr(self.reg(UC_ARM_REG_R1))); self.ret(0)
        elif name == 'groups':
            self.ret(self.G)
        elif name == 'units':
            self.ret(UNITS)
        elif name == 'unitsize':
            self.ret(UNIT_SIZE)
        elif name == 'read':
            buf, g, u = a[1], a[2], a[3]
            uc.mem_write(buf, bytes(self.nand[(g, u)])); self.ret(0)
        elif name in ('erase', 'write'):
            self.ops += 1
            if self.fail_at == self.ops or (self.fail_at == 'all' and name == 'write'):
                self.ret(5)                      # an I/O error, no power loss
                return
            if name == 'erase':
                g = a[1]
                for u in range(UNITS):
                    if self.cut_at == self.ops and self.tear and u == 1:
                        raise PowerCut('cut during erase of group %d' % g)
                    self.nand[(g, u)][:] = b'\xff' * UNIT_SIZE
                if self.cut_at == self.ops:
                    raise PowerCut('cut after erase of group %d' % g)
                self.ret(0)
            else:
                buf, g, u = a[1], a[2], a[3]
                if self.nand[(g, u)] != b'\xff' * UNIT_SIZE:
                    self.ret(1)                  # NAND: program only after erase
                    return
                data = self.rd(buf, UNIT_SIZE)
                if self.cut_at == self.ops:
                    if self.tear:                # torn page: first half programmed
                        self.nand[(g, u)][:UNIT_SIZE // 2] = data[:UNIT_SIZE // 2]
                    raise PowerCut('cut during write of group %d unit %d' % (g, u))
                self.nand[(g, u)][:] = data
                self.ret(0)

    def set_locker(self, tag, data):
        buf = self.alloc(len(data), data)
        # SetLocker(handle, tag, data, length, untrusted=0, external=0); args 5-6 on the stack.
        uc = self.uc
        from emulate_commit import STACK, STACK_SIZE, RET
        from unicorn.arm_const import UC_ARM_REG_R2, UC_ARM_REG_R3, UC_ARM_REG_SP, UC_ARM_REG_LR
        top = STACK + STACK_SIZE - 0x100
        uc.mem_write(top, struct.pack('<II', 0, 0))
        for r, v in ((UC_ARM_REG_R0, self.H), (UC_ARM_REG_R1, tag), (UC_ARM_REG_R2, buf), (UC_ARM_REG_R3, len(data))):
            uc.reg_write(r, v)
        uc.reg_write(UC_ARM_REG_SP, top)
        uc.reg_write(UC_ARM_REG_LR, RET | 1)
        self.fake[RET] = 'return'
        uc.emu_start(SET_LOCKER | 1, RET, count=50_000_000)
        return uc.reg_read(UC_ARM_REG_R0)

    def boot_lockers(self):
        """The boot scan's choice with the real extractor and validator."""
        best = None
        unit, out = self.alloc(UNIT_SIZE), self.alloc(0x400)
        for g in range(self.G):
            for u in range(UNITS):
                self.uc.mem_write(unit, bytes(self.nand[(g, u)]))
                for c in range(UNIT_SIZE // 0x400):
                    self.call(EXTRACT_COPY, self.H, unit, out, c)
                    if self.call(VALID_COPY, self.H, out) == 1:
                        page = self.rd(out, 0x400)
                        gen = struct.unpack_from('<I', page, 0x38)[0]
                        if best is None or gen > best[0]:
                            best = (gen, g, page)
        if best is None:
            return None, None, {}
        lockers, off, content = {}, 0, best[2][0x40:]
        while off + 8 <= len(content) and content[off:off + 2] == b'kL':
            n, tag = struct.unpack_from('<HI', content, off + 2)
            lockers[tag] = content[off + 8:off + 8 + n]
            off += 8 + n
        return best[0], best[1], lockers


def snapshot(e):
    return {k: bytearray(v) for k, v in e.nand.items()}


def run_case(kc, groups):
    old, new, bag, dkey = b'A' * 80, b'B' * 80, b'X' * 40, b'Y' * 36
    base = EffEmu(kc, groups)
    for tag, data in ((TAG_BAG1, bag), (TAG_DKEY, dkey), (TAG_LWVM, old)):
        r = base.set_locker(tag, data)
        if r:
            # With one group every commit rewrites the live group in place, which a
            # program-once NAND refuses: the store cannot even be updated safely.
            return {'groups': groups, 'setup_failed': {'return': r, 'log': base.msgs[-2:]},
                    'unsafe_outcomes': None}
    gen0, grp0, l0 = base.boot_lockers()
    assert l0.get(TAG_LWVM) == old and l0.get(TAG_BAG1) == bag, l0
    image = snapshot(base)
    state = base.rd(base.S, 0x10)
    page = base.rd(base.r32(base.S + 0xc), 0x400)
    # Count the device mutations of a clean re-store first.
    probe = EffEmu(kc, groups)
    probe.nand = snapshot(base); probe.uc.mem_write(probe.S, state[:0xc])
    probe.uc.mem_write(probe.r32(probe.S + 0xc), page)
    rc = probe.set_locker(TAG_LWVM, new)
    clean = probe.boot_lockers()
    total = probe.ops
    results = {'groups': groups, 'initial': {'generation': gen0, 'group': grp0},
               'clean_restore': {'return': rc, 'generation': clean[0], 'group': clean[1],
                                 'lwvm': 'new' if clean[2].get(TAG_LWVM) == new else 'old',
                                 'device_mutations': total, 'props': probe.props}, 'cuts': [], 'io_errors': []}
    bad = 0
    for mode in ('cut_torn', 'cut_clean', 'io_error'):
        for k in range(1, total + 1):
            e = EffEmu(kc, groups)
            e.nand = {kk: bytearray(v) for kk, v in image.items()}
            e.uc.mem_write(e.S, state[:0xc])
            e.uc.mem_write(e.r32(e.S + 0xc), page)
            if mode == 'io_error':
                e.fail_at = k
            else:
                e.cut_at, e.tear = k, mode == 'cut_torn'
            note = ''
            try:
                rc = e.set_locker(TAG_LWVM, new)
                note = 'returned %d' % rc
            except PowerCut as p:
                note = str(p)
            g, grp, lk = e.boot_lockers()
            lw = 'new' if lk.get(TAG_LWVM) == new else 'old' if lk.get(TAG_LWVM) == old else 'LOST'
            ok = lw != 'LOST' and lk.get(TAG_BAG1) == bag and lk.get(TAG_DKEY) == dkey
            bad += not ok
            (results['io_errors'] if mode == 'io_error' else results['cuts']).append(
                {'mode': mode, 'at_mutation': k, 'event': note, 'boot_generation': g, 'boot_group': grp,
                 'lwvm': lw, 'others_intact': lk.get(TAG_BAG1) == bag and lk.get(TAG_DKEY) == dkey})
    e = EffEmu(kc, groups)
    e.nand = {kk: bytearray(v) for kk, v in image.items()}
    e.uc.mem_write(e.S, state[:0xc]); e.uc.mem_write(e.r32(e.S + 0xc), page)
    e.fail_at = 'all'
    rc = e.set_locker(TAG_LWVM, new)
    g, grp, lk = e.boot_lockers()
    lw = 'new' if lk.get(TAG_LWVM) == new else 'old' if lk.get(TAG_LWVM) == old else 'LOST'
    results['all_writes_fail'] = {'return': rc, 'boot_generation': g, 'boot_group': grp, 'lwvm': lw,
                                  'others_intact': lk.get(TAG_BAG1) == bag and lk.get(TAG_DKEY) == dkey,
                                  'log': e.msgs[-4:]}
    bad += lw == 'LOST' or not results['all_writes_fail']['others_intact']
    results['unsafe_outcomes'] = bad
    return results


def main():
    kc = sys.argv[1]
    groups = [int(x) for x in sys.argv[2:]] or [2, 4]
    print(json.dumps([run_case(kc, g) for g in groups], indent=1))


if __name__ == '__main__':
    main()
