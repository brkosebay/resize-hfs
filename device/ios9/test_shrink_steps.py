# SPDX-License-Identifier: MIT
"""Compare the native HFS tail sampler with individual allocation bits in sparse files."""
import ctypes
from pathlib import Path
import struct
import subprocess
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
BLOCK = 4096
MIB = 1 << 20


class ShrinkSteps(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        work = tempfile.TemporaryDirectory()
        cls.addClassCleanup(work.cleanup)
        lib = Path(work.name)/"steps.so"
        subprocess.run(["cc","-std=c11","-Wall","-Wextra","-Werror","-shared","-fPIC",
                        HERE/"shrink_steps.c","-o",lib],check=True)
        cls.native = ctypes.CDLL(str(lib))
        cls.native.hfs_bitmap_boundary.argtypes = [ctypes.c_int,ctypes.c_char_p,ctypes.c_uint64,
            ctypes.c_uint64,ctypes.c_uint64,ctypes.POINTER(ctypes.c_uint64)]
        cls.native.shrink_adjust_budget.argtypes = [ctypes.c_uint64,ctypes.c_uint]
        cls.native.shrink_adjust_budget.restype = ctypes.c_uint64

    def setUp(self):
        self.volume = tempfile.TemporaryFile()
        self.addCleanup(self.volume.close)
        self.blocks = 65549
        self.h = bytearray(512)
        self.h[:4] = b"HX\0\5"
        struct.pack_into(">II",self.h,40,BLOCK,self.blocks)
        self.bitmap = bytes((i*37+13) & 255 for i in range(3*BLOCK))
        struct.pack_into(">QII",self.h,112,(self.blocks+7)//8,BLOCK,3)
        for i, start in enumerate((4,38,14)):
            struct.pack_into(">II",self.h,128+i*8,start,1)
            self.volume.seek(start*BLOCK)
            self.volume.write(self.bitmap[i*BLOCK:(i+1)*BLOCK])
        self.volume.flush()

    def boundary(self,floor,budget):
        out = ctypes.c_uint64()
        ok = self.native.hfs_bitmap_boundary(self.volume.fileno(),bytes(self.h),self.blocks*BLOCK,
                                              floor*BLOCK,budget*BLOCK,ctypes.byref(out))
        return out.value//BLOCK if ok else None

    def test_fragmented_fork_and_partial_bytes_match_each_bit(self):
        for floor,budget in [(65538,1),(32001,700),(31,18000),(21,65549)]:
            with self.subTest(floor=floor,budget=budget):
                cursor, remaining = self.blocks,budget
                while cursor > floor:
                    block = cursor-1
                    if self.bitmap[block//8] & (0x80 >> (block%8)):
                        if remaining == 0:
                            break
                        remaining -= 1
                    cursor -= 1
                self.assertEqual(self.boundary(floor,budget),cursor)

    def test_rejects_missing_overlapping_and_out_of_volume_extents(self):
        original = bytes(self.h)
        for offset,value in [(124,4),(136,4),(144,self.blocks),(140,0),(120,0)]:
            self.h[:] = original
            struct.pack_into(">I",self.h,offset,value)
            if offset == 120:  # Fork clump size may be zero. Truncate its logical length instead.
                struct.pack_into(">Q",self.h,112,1)
            self.assertIsNone(self.boundary(1000,50))
        self.h[:] = original
        self.volume.truncate(14*BLOCK)
        self.assertIsNone(self.boundary(1000,50))

    def test_timing_changes_only_the_next_budget_within_bounds(self):
        adjust = self.native.shrink_adjust_budget
        for budget,seconds,expected in [(256,3,512),(256,45,256),(256,61,128),(64,90,64),(4096,1,4096)]:
            self.assertEqual(adjust(budget*MIB,seconds),expected*MIB)
