#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Run iOS 8.4.1 (12H321) LwVM repartition code on a proposed fake-GPT write.

Executes the shipped ARMv7 code of LightweightVolumeManager from a private,
decompressed N42 kernelcache under Unicorn: the header validator, the partition
table rebuild, `_gptLazyRepartition`, `_adjustPartitions`, `_writeMediaHeader`
(minus provider I/O), `_unmapChunkContents` and IOStorageFamily's real
`IOMedia::unmap` validator. Kernel services (allocation, locks, logging, UUID and
memory helpers), the key store and the provider's write/readback are Python
mocks. Firmware bytes and device headers stay outside the repository; pass them
by path.

  emulate_commit.py KERNELCACHE_BIN LWVM_HEADER GPT_REWRITE_8K [EXPECTED_AFTER]
"""
import json
import struct
import sys

from unicorn import Uc, UcError, UC_ARCH_ARM, UC_MODE_THUMB, UC_HOOK_CODE, UC_HOOK_MEM_UNMAPPED
from unicorn.arm_const import (UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R3,
                               UC_ARM_REG_SP, UC_ARM_REG_LR, UC_ARM_REG_PC)

# 12H321 N42 addresses (kernelcache.n42.bin, decompressed).
F = dict(
    validate=0x80a71f30, parts_from_config=0x80a74f64, lazy_repartition=0x80a76c68,
    crypto_ready=0x80a77fb4, copy_key=0x80a786d8, has_effaceable=0x80a73730,
    init_crypto=0x80a73b44, store_keys=0x80a73f8c, write_header_to_media=0x80a77ea0,
)
IOMEDIA_UNMAP = 0x8072e2c4
IOMEDIA_UNMAP_END = 0x8072e388          # literal pool follows
KTEXT = (0x80001000, 0x80465000)
IOSF_TEXT = (0x807279f4, 0x80732ffc)
HEAP, HEAP_SIZE = 0xc0000000, 0x01000000
STACK, STACK_SIZE = 0xbf000000, 0x00100000
HOOKS, HOOKS_SIZE = 0xbe000000, 0x1000          # fake vtable targets
RET = 0xbe000ff0

MEDIA = 16000000000
CHUNK = 16 << 20
BLOCK = 4096
FIRST = 24576
CHUNKS = 953
MAX = FIRST + (CHUNKS - 1) * CHUNK


class Stop(Exception):
    pass


class Emu:
    def __init__(self, kc_path):
        self.D = open(kc_path, 'rb').read()
        if struct.unpack_from('<I', self.D, 0)[0] != 0xfeedface:
            raise SystemExit('need the decompressed 32-bit kernelcache')
        self.syms = self._symbols()
        self.uc = Uc(UC_ARCH_ARM, UC_MODE_THUMB)
        uc = self.uc
        # The kext uses NEON stores: enable CP10/CP11 and the FPU.
        from unicorn.arm_const import UC_ARM_REG_C1_C0_2, UC_ARM_REG_FPEXC
        uc.reg_write(UC_ARM_REG_C1_C0_2, uc.reg_read(UC_ARM_REG_C1_C0_2) | (0xf << 20))
        uc.reg_write(UC_ARM_REG_FPEXC, 0x40000000)
        uc.mem_map(0x80000000, 0x01000000)
        for name, va, vs, fo, fs in self._segments():
            if fs and 0x80000000 <= va < 0x81000000:
                uc.mem_write(va, self.D[fo:fo + fs])
        uc.mem_map(HEAP, HEAP_SIZE)
        uc.mem_map(STACK, STACK_SIZE)
        uc.mem_map(HOOKS, HOOKS_SIZE)
        uc.mem_write(HOOKS, b'\x70\x47' * (HOOKS_SIZE // 2))   # bx lr
        self.brk = HEAP + 0x1000
        self.log, self.writes, self.unmaps, self.driver_unmaps, self.stores = [], [], [], [], []
        self.fake = {}
        self.opts = {}
        uc.hook_add(UC_HOOK_CODE, self._kernel, begin=KTEXT[0], end=KTEXT[1])
        uc.hook_add(UC_HOOK_CODE, self._iosf, begin=IOSF_TEXT[0], end=IOSF_TEXT[1])
        uc.hook_add(UC_HOOK_CODE, self._hooks, begin=HOOKS, end=HOOKS + HOOKS_SIZE)
        for name in ('crypto_ready', 'copy_key', 'has_effaceable', 'init_crypto', 'store_keys',
                     'write_header_to_media'):
            uc.hook_add(UC_HOOK_CODE, self._stub, begin=F[name], end=F[name])
        uc.hook_add(UC_HOOK_MEM_UNMAPPED, self._unmapped)

    # --- image -----------------------------------------------------------------
    def _segments(self):
        out, off = [], 28
        for _ in range(struct.unpack_from('<I', self.D, 16)[0]):
            cmd, size = struct.unpack_from('<II', self.D, off)
            if cmd == 1:
                name = self.D[off + 8:off + 24].split(b'\0')[0].decode()
                out.append((name, *struct.unpack_from('<IIII', self.D, off + 24)))
            off += size
        return out

    def _symbols(self):
        off, syms = 28, {}
        for _ in range(struct.unpack_from('<I', self.D, 16)[0]):
            cmd, size = struct.unpack_from('<II', self.D, off)
            if cmd == 2:
                so, ns, stro, _ = struct.unpack_from('<IIII', self.D, off + 8)
                for i in range(ns):
                    nx, _, _, _, val = struct.unpack_from('<IBBhI', self.D, so + 12 * i)
                    end = self.D.index(b'\0', stro + nx)
                    syms[val & ~1] = self.D[stro + nx:end].decode()
            off += size
        return syms

    # --- memory helpers -----------------------------------------------------------
    def alloc(self, size, data=None):
        p = self.brk
        self.brk += (size + 15) & ~15
        if self.brk > HEAP + HEAP_SIZE:
            raise Stop('heap exhausted')
        self.uc.mem_write(p, data if data is not None else bytes(size))
        return p

    def rd(self, a, n):
        return bytes(self.uc.mem_read(a, n))

    def r32(self, a):
        return struct.unpack('<I', self.rd(a, 4))[0]

    def w32(self, a, v):
        self.uc.mem_write(a, struct.pack('<I', v & 0xffffffff))

    def cstr(self, a):
        out = b''
        while len(out) < 512:
            b = self.rd(a + len(out), 1)
            if b == b'\0':
                break
            out += b
        return out.decode('latin1')

    def reg(self, r):
        return self.uc.reg_read(r)

    def ret(self, value=None):
        if value is not None:
            self.uc.reg_write(UC_ARM_REG_R0, value & 0xffffffff)
        self.uc.reg_write(UC_ARM_REG_PC, self.uc.reg_read(UC_ARM_REG_LR))

    def args(self, n):
        regs = [self.reg(r) for r in (UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R3)]
        sp = self.reg(UC_ARM_REG_SP)
        return (regs + [self.r32(sp + 4 * i) for i in range(max(0, n - 4))])[:n]

    # --- hooks --------------------------------------------------------------------
    def _unmapped(self, uc, access, address, size, value, _):
        raise Stop('unmapped access at 0x%x (pc 0x%x)' % (address, uc.reg_read(UC_ARM_REG_PC)))

    def _stub(self, uc, address, size, _):
        a = self.args(4)
        if address == F['crypto_ready']:
            self.ret(1)
        elif address == F['copy_key']:
            uc.mem_write(a[1], b'\x5a' * 32)       # a dummy 32-byte key into the pending list
            self.ret(1)
        elif address == F['has_effaceable']:
            self.ret(0xffffffff)                   # N42 /defaults lacks no-effaceable-storage
        elif address == F['init_crypto']:
            self.ret(1)
        elif address == F['store_keys']:
            self.stores.append('effaceable key store called (retained-key count from caller stack)')
            self.ret(0 if self.opts.get('store_fails') else 1)
        elif address == F['write_header_to_media']:
            this, off_lo, off_hi, hdr = a
            self.writes.append((off_lo | off_hi << 32, self.rd(hdr, BLOCK)))
            self.ret(0 if self.opts.get('fail_write') == len(self.writes) else 1)

    def _iosf(self, uc, address, size, _):
        if address == IOMEDIA_UNMAP:
            this, client, extents, count = self.args(4)
            raw = [struct.unpack('<QQ', self.rd(extents + 16 * i, 16)) for i in range(min(count, 4))]
            self.unmaps.append({'count': count, 'first_extents': [[s, n] for s, n in raw]})
            return                                  # run Apple's validator
        if IOMEDIA_UNMAP < address < IOMEDIA_UNMAP_END:
            return
        raise Stop('IOStorageFamily code at 0x%x reached unmocked' % address)

    def _hooks(self, uc, address, size, _):
        name = self.fake.get(address)
        a = self.args(4)
        if name == 'driver_unmap':
            this, client, extents, count = a
            self.driver_unmaps.append({'count': count, 'extents': [list(struct.unpack('<QQ', self.rd(extents + 16 * i, 16))) for i in range(count)]})
            self.ret(0)
        elif name == 'get_provider':
            self.ret(self.driver)
        elif name == 'is_writable':
            self.ret(1)
        elif name == 'release':
            self.ret()
        else:
            raise Stop('fake vtable slot 0x%x reached' % address)

    def _kernel(self, uc, address, size, _):
        name = self.syms.get(address)
        a = self.args(4)
        if name is None:
            raise Stop('kernel code at 0x%x without a symbol' % address)
        if name in ('_IOLog', '_kprintf'):
            fmt = self.cstr(a[0])
            arg = self.cstr(a[1]) if '%s' in fmt else ''
            self.log.append((fmt.replace('%s', arg, 1) if arg else fmt).strip())
            self.ret(0)
        elif name == '_panic':
            raise Stop('panic: ' + self.cstr(a[0]) + ' ' + self.cstr(a[1]))
        elif name in ('__Znwm', '__Znam', '__ZN8OSObjectnwEm', '_IOMalloc', '_kalloc'):
            self.ret(self.alloc(a[0]))
        elif name in ('__ZdlPv', '__ZdaPv', '__ZN8OSObjectdlEPvm', '_IOFree'):
            self.ret(0)
        elif name in ('_lck_rw_lock_exclusive', '_lck_rw_lock_shared', '_lck_rw_done'):
            self.ret(0)
        elif name in ('__ZN8OSObjectC2EPK11OSMetaClass', '__ZNK11OSMetaClass19instanceConstructedEv'):
            self.ret(a[0])
        elif name == '__ZN8OSObject4initEv':
            self.ret(1)
        elif name in ('__ZNK8OSObject7releaseEv', '__ZNK8OSObject7releaseEi', '__ZNK15OSMetaClassBase7releaseEv'):
            self.ret(0)
        elif name == '__ZN24IOCPUInterruptController15enableInterruptEP9IOServicei':
            self.ret(0)                             # n42tool unmapguard's stub: movs r0,#0; bx lr
        elif name == '__ZNK9IOService10isInactiveEv':
            self.ret(0)
        elif name == '_memcmp':
            x, y = self.rd(a[0], a[2]), self.rd(a[1], a[2])
            self.ret(0 if x == y else (1 if x > y else 0xffffffff))
        elif name in ('_memmove', '_memcpy', '_bcopy'):
            src, dst = (a[0], a[1]) if name == '_bcopy' else (a[1], a[0])
            uc.mem_write(dst, self.rd(src, a[2]))
            self.ret(a[0])
        elif name == '_bzero':
            uc.mem_write(a[0], bytes(a[1]))
            self.ret(0)
        elif name == '_memset':
            uc.mem_write(a[0], bytes([a[1] & 0xff]) * a[2])
            self.ret(a[0])
        elif name == '_uuid_is_null':
            self.ret(1 if self.rd(a[0], 16) == bytes(16) else 0)
        elif name == '_uuid_compare':
            x, y = self.rd(a[0], 16), self.rd(a[1], 16)
            self.ret(0 if x == y else (1 if x > y else 0xffffffff))
        elif name == '_uuid_copy':
            uc.mem_write(a[0], self.rd(a[1], 16))
            self.ret(0)
        elif name == '_read_random':
            uc.mem_write(a[0], b'\xa5' * a[1])
            self.ret(0)
        elif name == '_crc32':
            import zlib
            self.ret(zlib.crc32(self.rd(a[1], a[2]), a[0]))
        elif name == '___stack_chk_fail':
            raise Stop('stack check failed')
        else:
            raise Stop('kernel function %s (0x%x) is not mocked' % (name, address))

    # --- calls --------------------------------------------------------------------
    def call(self, fn, *args):
        uc = self.uc
        sp = STACK + STACK_SIZE - 0x100
        for i, v in enumerate(args[:4]):
            uc.reg_write((UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R3)[i], v)
        uc.reg_write(UC_ARM_REG_SP, sp)
        uc.reg_write(UC_ARM_REG_LR, RET | 1)
        self.fake[RET] = 'return'
        uc.emu_start(fn | 1, RET, count=50_000_000)
        return uc.reg_read(UC_ARM_REG_R0)

    def vtable(self, slots):
        """A fake object whose vtable slots (byte offset -> name) land in the hook page."""
        vt = self.alloc(0x400)
        for i in range(0, 0x400, 4):
            self.w32(vt + i, (HOOKS + 0x800 + i) | 1)
            self.fake.setdefault(HOOKS + 0x800 + i, 'unexpected@0x%x' % i)
        for off, value in slots.items():
            if isinstance(value, str):
                self.w32(vt + off, (HOOKS + 0x800 + off) | 1)
                self.fake[HOOKS + 0x800 + off] = value
            else:
                self.w32(vt + off, value)
        obj = self.alloc(0x100)
        self.w32(obj, vt)
        return obj


UNMAP_GUARD_STUB = 0x8032061c   # IOCPUInterruptController::enableInterrupt


def run(kc, header, rewrite, expected=None, mutate=None, **opts):
    e = Emu(kc)
    e.opts = opts
    # IOMedia-like disk0: Apple's unmap validator at 0x8072e2c4 runs on it.
    e.driver = e.vtable({0x364: 'driver_unmap'})
    unmap_slot = (UNMAP_GUARD_STUB | 1) if opts.get('guard') else (IOMEDIA_UNMAP | 1)
    provider = e.vtable({0x364: unmap_slot, 0x1cc: 'get_provider', 0x394: 'is_writable'})
    e.w32(provider + 0x60, 0); e.w32(provider + 0x64, 0)                  # base
    e.w32(provider + 0x68, MEDIA & 0xffffffff); e.w32(provider + 0x6c, MEDIA >> 32)
    e.w32(provider + 0x70, 3)                                             # open level
    e.uc.mem_write(provider + 0x5d, b'\x01')                              # writable
    e.w32(provider + 0x7c, BLOCK); e.w32(provider + 0x80, 0)
    L = e.alloc(0x200)
    hdr = e.alloc(BLOCK, header)
    e.w32(L + 0x58, hdr)
    e.w32(L + 0x5c, e.alloc(0x40))
    e.w32(L + 0x70, provider)
    for off, val in ((0x80, MEDIA & 0xffffffff), (0x84, MEDIA >> 32), (0x88, (MAX - FIRST) & 0xffffffff),
                     (0x8c, (MAX - FIRST) >> 32), (0x90, CHUNKS), (0x94, BLOCK), (0x98, 12),
                     (0x9c, CHUNK), (0xa0, 24), (0xe0, FIRST), (0xe4, 0), (0xe8, MAX & 0xffffffff),
                     (0xec, MAX >> 32)):
        e.w32(L + off, val)
    out = {}
    out['validator_on_current_header'] = e.call(F['validate'], L + 0x80, hdr)
    out['partitions_from_current_header'] = e.call(F['parts_from_config'], L)
    e.w32(L + 0x100, struct.unpack_from('<I', header, 0x28)[0])
    gpt_hdr, gpt_ent = bytearray(rewrite[:0x5c]), bytearray(rewrite[BLOCK:BLOCK + 0x400])
    if mutate:
        mutate(gpt_hdr, gpt_ent)
    e.w32(L + 0xf0, e.alloc(0x5c, bytes(gpt_hdr)))
    e.w32(L + 0xf4, e.alloc(0x400, bytes(gpt_ent)))
    e.log.clear()
    try:
        out['lazy_repartition_return'] = '0x%x' % e.call(F['lazy_repartition'], L)
    except (Stop, UcError) as err:
        out['stopped'] = str(err)
    out['lockout_flag'] = e.rd(L + 0xf8, 1)[0]
    out['log'] = e.log
    out['effaceable_store'] = e.stores
    out['header_writes'] = [{'offset': o, 'sha256': __import__('hashlib').sha256(b).hexdigest()} for o, b in e.writes]
    out['iomedia_unmap_calls'] = e.unmaps
    out['driver_unmap_calls'] = e.driver_unmaps
    if e.writes:
        written = e.writes[0][1]
        out['copies_identical'] = all(b == written for _, b in e.writes)
        if expected is not None:
            out['matches_model'] = written == expected
        out['_after'] = written
    out['new_table_in_memory'] = __import__('hashlib').sha256(e.rd(e.r32(L + 0x58), BLOCK)).hexdigest()
    return out


def main():
    kc, header, rewrite = sys.argv[1], open(sys.argv[2], 'rb').read()[:BLOCK], open(sys.argv[3], 'rb').read()
    expected = open(sys.argv[4], 'rb').read() if len(sys.argv) > 4 else None
    cases = {'proposed': None}

    def drop_encryption(h, ent):
        ent[0x80 + 48 + 6] &= ~1                      # Data attributes byte 6, bit 48
    def end_too_high(h, ent):
        struct.pack_into('<Q', ent, 0x80 + 40, MAX // BLOCK)
    def garbage_entries(h, ent):
        ent[:] = bytes((i * 37 + 11) & 0xff for i in range(0x400))
    def bad_signature(h, ent):
        h[0:8] = b'EFI PARX'
    cases.update({'drop_data_encryption': drop_encryption, 'data_end_past_limit': end_too_high,
                  'torn_entries': garbage_entries, 'bad_signature': bad_signature})
    report = {}
    failures = {
        'store_fails': dict(store_fails=True),
        'primary_write_fails': dict(fail_write=1),
        'primary_write_fails_guarded': dict(fail_write=1, guard=True),
        'backup_write_fails': dict(fail_write=2),
        'backup_write_fails_guarded': dict(fail_write=2, guard=True),
        'proposed_guarded': dict(guard=True),
    }
    for name, o in failures.items():
        cases[name] = o
    for name, mutate in cases.items():
        o = mutate if isinstance(mutate, dict) else {}
        r = run(kc, header, rewrite, expected, None if isinstance(mutate, dict) else mutate, **o)
        after = r.pop('_after', None)
        if name == 'proposed' and after is not None and len(sys.argv) > 5:
            open(sys.argv[5], 'wb').write(after)
        report[name] = r
    print(json.dumps(report, indent=1))


if __name__ == '__main__':
    main()
