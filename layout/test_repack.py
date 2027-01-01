"""Small synthetic ABI fixtures. Run from the repository root."""
import os
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path

REPACK = os.environ.get("TEST_REPACK", ".build/repack")
BASE, INCR = 1 << 45, 0x210000000000


def region(base, root, data, version=2):
    buf = bytearray(96 if version == 2 else 104)
    buf[:6] = b"olean" + bytes([version])
    struct.pack_into("<Q", buf, 80, base)
    if version == 3:
        struct.pack_into("<Q", buf, 88, len(data)+8)
    struct.pack_into("<Q", buf, len(buf)-8, root)
    return bytes(buf) + data


def ctor(*fields, scalar=0):
    return struct.pack("<IHBB" + "Q"*(len(fields)+1), 0, 16+8*len(fields),
                       len(fields), 0, *fields, scalar)


def word(data, x):
    return struct.unpack_from("<Q", data, x)[0]


class TestRepack(unittest.TestCase):
    def run_plan(self, plan, ok=True):
        # The MPZ at 248 spans a block boundary and its pointer is interior.
        a = BASE+248
        b = BASE+320+96
        root = ctor(a, b, 7, scalar=a)
        mpz = struct.pack("<IHBBiiQQ", 0, 32, 0, 250, 1, 1, a+24, 42)
        first = region(BASE, a, root + ctor()*7 + mpz)
        second = region(BASE+320, b, ctor(a, scalar=b))
        self.assertEqual(len(first), 280)
        snapshot = region(INCR, INCR+104, ctor(a, b, scalar=b), 3) + b"trailer"
        with tempfile.TemporaryDirectory() as d:
            src, inc, sizes, order, out, new = [Path(d)/str(i) for i in range(6)]
            src.write_bytes((first.ljust(320, b"\0")+second).ljust(16384, b"\0"))
            inc.write_bytes(snapshot)
            sizes.write_text(f"{len(first)}\n{len(second)}\n")
            order.write_text(plan)
            result = subprocess.run([REPACK, src, inc, sizes, order, out, new],
                                    capture_output=True)
            if ok:
                self.assertEqual(result.returncode, 0, result.stderr)
                return out.read_bytes(), new.read_bytes()
            self.assertEqual(result.returncode, 2)
            self.assertFalse(out.exists())

    def test_move(self):
        blob, snapshot = self.run_plan("256\n1\n")
        a, b = BASE+16384, BASE+16384+32
        self.assertEqual(len(blob), 32768)
        self.assertEqual(word(blob, 88), a)
        self.assertEqual(word(blob, 320+88), b)
        self.assertEqual(word(blob, 104), a)
        self.assertEqual(word(blob, 112), b)
        self.assertEqual(word(blob, 120), 7)
        self.assertEqual(word(blob, 128), BASE+248)
        self.assertEqual(blob[248:280], bytes(32))
        self.assertEqual(word(blob, 16384+16), a+24)
        self.assertEqual(word(blob, 16384+24), 42)
        self.assertEqual(word(blob, 16384+32+8), a)
        self.assertEqual(word(snapshot, 112), a)
        self.assertEqual(word(snapshot, 120), b)
        self.assertEqual(word(snapshot, 128), BASE+416)
        self.assertTrue(snapshot.endswith(b"trailer"))

    def test_string_alias_and_ir_ids(self):
        def string(ch):
            return struct.pack("<IHBBQQQ", 0, 0, 0, 249, 2, 2, 1) + ch + bytes(7)

        with tempfile.TemporaryDirectory() as d:
            src, inc, sizes, plan, ids, out, new = [Path(d)/str(i) for i in range(7)]
            root = ctor(BASE+136, BASE+176, BASE+216)
            body = root + string(b"a") + string(b"a") + string(b"b")
            blob = region(BASE, BASE+176, body)
            self.assertEqual(len(blob), 256)
            src.write_bytes(blob.ljust(16384, b"\0"))
            inc.write_bytes(region(INCR, INCR+104, ctor(BASE+176, BASE+216), 3))
            sizes.write_text("256\n")
            plan.write_text("256\n0\n")
            args = [REPACK, src, inc, sizes, plan, out, new]

            def run(flags):
                out.unlink(missing_ok=True)
                new.unlink(missing_ok=True)
                subprocess.run(args + flags, capture_output=True, check=True)
                return out.read_bytes(), new.read_bytes()

            first = BASE+16384
            plain, _ = run([])
            self.assertEqual(struct.unpack_from("<3Q", plain, 104), (first,first+40,first+80))
            # The last string gets priority. The identical pair shares the other slot.
            ids.write_bytes(struct.pack("<I", 216//8))
            merged, snap = run(["--strings", ids])
            self.assertEqual(struct.unpack_from("<3Q", merged, 104), (first+40,first+40,first))
            self.assertEqual(word(merged,88), first+40)
            self.assertEqual(merged[16384:16384+80], string(b"b")+string(b"a"))
            self.assertEqual(struct.unpack_from("<2Q", snap,112), (first+40,first))
            out.unlink()
            new.unlink()
            for bad in [b"", b"x", struct.pack("<I",18), struct.pack("<II",17,17)]:
                ids.write_bytes(bad)
                result = subprocess.run(args + ["--strings", ids], capture_output=True)
                self.assertEqual(result.returncode, 2)
                self.assertFalse(out.exists())

    def test_bad_plans(self):
        for plan in ["256\n1\n1\n", "256\n64\n", "3\n1\n", "256\n"]:
            self.run_plan(plan, ok=False)


if __name__ == "__main__":
    unittest.main()
