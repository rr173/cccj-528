"""Validation and malformed-input tests for isoexport.

Every case must raise ExportError naming the affected region/path, must not
leave an output file behind, and must not prevent a later legal export in
the same process.
"""

import os
import sys
import tempfile
import unittest

sys.path.insert(0, "/workspace")
sys.path.insert(0, "/workspace/isoexport_tests")

import imagemaker as im  # noqa: E402

from isoexport import ExportError, export_batch  # noqa: E402

SECTOR = 2048


def _simple_tree(with_file=True):
    files = []
    if with_file:
        files.append(
            im.FileSpec(
                b"F.TXT;1", "文件.txt".encode("utf-16-be"),
                chunks=[b"hello" * 500],
            )
        )
    return im.DirSpec(b"", b"", files=files, subdirs=[
        im.DirSpec(b"D", "目录".encode("utf-16-be")),
    ])


class ErrorInputTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(
            prefix="err_", dir="/workspace/isoexport_testdata"
        )
        self.image = os.path.join(self.tmp, "whole.iso")
        self.out = os.path.join(self.tmp, "out.iso")
        b, _r, self.s, self.e = im.build_batch(0, _simple_tree())
        im.write_image(self.image, b.end(), [b])
        self.total = b.end()

    def _corrupt_sector(self, lba, offset, value):
        with open(self.image, "r+b") as f:
            f.seek(lba * SECTOR + offset)
            f.write(value)

    def _corrupt_both32(self, lba, offset, value):
        """Overwrite a both-endian uint32 (le at offset, be at offset+4)."""
        with open(self.image, "r+b") as f:
            f.seek(lba * SECTOR + offset)
            f.write(value.to_bytes(4, "little"))
            f.seek(lba * SECTOR + offset + 4)
            f.write(value.to_bytes(4, "big"))

    def _assert_no_output(self):
        self.assertFalse(os.path.exists(self.out))

    def test_bad_descriptor_magic(self):
        # PVD lives at start+16; magic field starts one byte after type.
        self._corrupt_sector(self.s + 16, 1, b"XXXX")
        with self.assertRaises(ExportError) as ctx:
            export_batch(self.image, self.s, self.e, self.out)
        self.assertIn("卷描述符格式标识无效", str(ctx.exception))
        self._assert_no_output()

    def test_missing_supplementary_descriptor(self):
        # Overwrite the SVD (start+17) type byte with the terminator type,
        # and turn the real terminator into garbage-free padding by moving
        # terminator earlier: simplest is to blank SVD magic.
        self._corrupt_sector(self.s + 17, 1, b"\x00" * 5)
        with self.assertRaises(ExportError) as ctx:
            export_batch(self.image, self.s, self.e, self.out)
        self.assertIn("卷描述符格式标识无效", str(ctx.exception))
        self._assert_no_output()

    def test_truncated_directory_record(self):
        # Shrink the PVD root directory's declared size so the records it
        # contains run past the directory extent (a truncated record).
        with open(self.image, "rb") as f:
            f.seek((self.s + 16) * SECTOR)
            pvd = bytearray(f.read(SECTOR))
        root_lba = int.from_bytes(pvd[158:162], "little")
        # Root record data length is at PVD offset 166 (both-endian uint32).
        small = 40
        pvd[166:170] = small.to_bytes(4, "little")
        pvd[170:174] = small.to_bytes(4, "big")
        with open(self.image, "r+b") as f:
            f.seek((self.s + 16) * SECTOR)
            f.write(bytes(pvd))
        with self.assertRaises(ExportError) as ctx:
            export_batch(self.image, self.s, self.e, self.out)
        self.assertIn("目录记录截断", str(ctx.exception))
        self._assert_no_output()

    def test_directory_cycle(self):
        # Point a child directory's record back at the root directory LBA.
        with open(self.image, "rb") as f:
            f.seek((self.s + 16) * SECTOR)
            pvd = f.read(SECTOR)
        root_lba = int.from_bytes(pvd[158:162], "little")
        with open(self.image, "rb") as f:
            f.seek(root_lba * SECTOR)
            root_dir = f.read(SECTOR)
        # Locate the record for subdir "D" and rewrite its LBA to root.
        off = 0
        target = None
        while root_dir[off]:
            rl = root_dir[off]
            nl = root_dir[off + 32]
            fid = root_dir[off + 33:off + 33 + nl]
            if fid == b"D":
                target = off
                break
            off += rl
        self.assertIsNotNone(target)
        self._corrupt_both32(root_lba, target + 2, root_lba)
        with self.assertRaises(ExportError) as ctx:
            export_batch(self.image, self.s, self.e, self.out)
        self.assertIn("成环", str(ctx.exception))
        self._assert_no_output()

    def test_unterminated_multiextent_chain(self):
        # Build an image whose sole file has two same-named records but the
        # first lacks the multi-extent flag, so the chain ends early.
        tree = im.DirSpec(b"", b"", files=[
            im.FileSpec(
                b"M.BIN;1", "m.bin".encode("utf-16-be"),
                chunks=[b"a" * 100, b"b" * 100],
            ),
        ])
        b, root, s, e = im.build_batch(0, tree)
        path = os.path.join(self.tmp, "multi.iso")
        im.write_image(path, b.end(), [b])
        file_lba = root.files[0].extents[0][0]
        # The directory holds two records for M.BIN; clear the 0x80 flag on
        # the first one by scanning the ISO root directory sector.
        with open(path, "rb") as f:
            # PVD root LBA
            f.seek(16 * SECTOR)
            pvd = f.read(SECTOR)
        rlba = int.from_bytes(pvd[158:162], "little")
        with open(path, "r+b") as f:
            f.seek(rlba * SECTOR)
            blob = bytearray(f.read(SECTOR))
        off = 0
        fixed = False
        while blob[off]:
            rl = blob[off]
            nl = blob[off + 32]
            fid = blob[off + 33:off + 33 + nl]
            if fid == b"M.BIN;1" and (blob[off + 25] & 0x80):
                blob[off + 25] &= 0x7F
                fixed = True
                break
            off += rl
        self.assertTrue(fixed)
        with open(path, "r+b") as f:
            f.seek(rlba * SECTOR)
            f.write(bytes(blob))
        out2 = os.path.join(self.tmp, "multi.out.iso")
        with self.assertRaises(ExportError) as ctx:
            export_batch(path, s, e, out2)
        self.assertIn("记录链", str(ctx.exception))
        self.assertFalse(os.path.exists(out2))

    def test_chain_flag_still_set_on_last_record(self):
        # Set the multi-extent flag on the FINAL record too: the chain then
        # claims another extent that does not exist.
        tree = im.DirSpec(b"", b"", files=[
            im.FileSpec(
                b"M.BIN;1", "m.bin".encode("utf-16-be"),
                chunks=[b"a" * 100, b"b" * 100],
            ),
        ])
        b, _root, s, e = im.build_batch(0, tree)
        path = os.path.join(self.tmp, "tail.iso")
        im.write_image(path, b.end(), [b])
        with open(path, "rb") as f:
            f.seek(16 * SECTOR)
            rlba = int.from_bytes(f.read(SECTOR)[158:162], "little")
        with open(path, "r+b") as f:
            f.seek(rlba * SECTOR)
            blob = bytearray(f.read(SECTOR))
        # Find the last M.BIN;1 record (the one without the flag) and set it.
        off = 0
        last_off = None
        while blob[off]:
            rl = blob[off]
            nl = blob[off + 32]
            fid = blob[off + 33:off + 33 + nl]
            if fid == b"M.BIN;1":
                last_off = off
            off += rl
        self.assertIsNotNone(last_off)
        self.assertFalse(blob[last_off + 25] & 0x80)
        blob[last_off + 25] |= 0x80
        with open(path, "r+b") as f:
            f.seek(rlba * SECTOR)
            f.write(bytes(blob))
        out2 = os.path.join(self.tmp, "tail.out.iso")
        with self.assertRaises(ExportError) as ctx:
            export_batch(path, s, e, out2)
        self.assertIn("记录链未结束", str(ctx.exception))
        self.assertFalse(os.path.exists(out2))

    def test_record_straddling_sector_boundary(self):
        # Use a real multi-sector directory (many entries), then enlarge a
        # record that sits near a sector boundary until it straddles it.
        import io as _io
        import pycdlib as _pycdlib

        path = os.path.join(self.tmp, "straddle.iso")
        iso = _pycdlib.PyCdlib()
        iso.new(interchange_level=3, joliet=3)
        for i in range(120):
            payload = ("x" * 16).encode()
            iso.add_fp(
                _io.BytesIO(payload), len(payload),
                "/F%04d.DAT;1" % i,
                joliet_path="/文%04d.dat" % i,
            )
        iso.write(path)
        iso.close()
        sectors = os.path.getsize(path) // SECTOR
        with open(path, "rb") as f:
            f.seek(16 * SECTOR)
            root_lba = int.from_bytes(f.read(SECTOR)[158:162], "little")
        # Walk the first two sectors; find the last record that begins in
        # sector 0 and can be enlarged past the boundary.
        with open(path, "r+b") as f:
            f.seek(root_lba * SECTOR)
            blob = bytearray(f.read(2 * SECTOR))
        off = 0
        victim = None
        new_len = None
        while off < SECTOR and blob[off]:
            rl = blob[off]
            # Keep the last record that still fits entirely in sector 0;
            # enlarging it past the boundary needs <=255 bytes.
            if off + rl <= SECTOR and SECTOR - off <= 255:
                victim = off
                new_len = SECTOR - off + 5
            off += rl
        self.assertIsNotNone(victim, "no candidate record near boundary")
        blob[victim] = new_len
        with open(path, "r+b") as f:
            f.seek(root_lba * SECTOR)
            f.write(bytes(blob))
        out2 = os.path.join(self.tmp, "straddle.out.iso")
        with self.assertRaises(ExportError) as ctx:
            export_batch(path, 0, sectors, out2)
        self.assertIn("跨越扇区边界", str(ctx.exception))
        self.assertFalse(os.path.exists(out2))

    def test_file_extent_past_end_of_image(self):
        # Rewrite the file record's LBA to beyond the batch/image end.
        with open(self.image, "rb") as f:
            f.seek((self.s + 16) * SECTOR)
            pvd = f.read(SECTOR)
        root_lba = int.from_bytes(pvd[158:162], "little")
        with open(self.image, "r+b") as f:
            f.seek(root_lba * SECTOR)
            blob = bytearray(f.read(SECTOR))
        off = 0
        target = None
        while blob[off]:
            rl = blob[off]
            nl = blob[off + 32]
            fid = blob[off + 33:off + 33 + nl]
            if fid == b"F.TXT;1":
                target = off
                break
            off += rl
        self.assertIsNotNone(target)
        self._corrupt_both32(root_lba, target + 2, self.total + 100)
        with self.assertRaises(ExportError) as ctx:
            export_batch(self.image, self.s, self.e, self.out)
        self.assertIn("超出镜像", str(ctx.exception))
        self._assert_no_output()

    def test_path_table_before_batch_start_rejected(self):
        # Build a two-batch image, then point batch 2's path table at a
        # sector belonging to batch 1: metadata must stay in its own batch.
        b1, _r1, s1, e1 = im.build_batch(0, _simple_tree())
        b2, _r2, s2, e2 = im.build_batch(e1, _simple_tree())
        path = os.path.join(self.tmp, "two.iso")
        im.write_image(path, b2.end(), [b1, b2])
        bad_lba = s1 + 16  # inside batch 1, before batch 2's start
        with open(path, "r+b") as f:
            f.seek((s2 + 16) * SECTOR + 140)
            f.write(bad_lba.to_bytes(4, "little"))
        out2 = os.path.join(self.tmp, "two.out.iso")
        with self.assertRaises(ExportError) as ctx:
            export_batch(path, s2, e2, out2)
        msg = str(ctx.exception)
        self.assertTrue("起点" in msg or "超出" in msg, msg)
        self.assertFalse(os.path.exists(out2))

    def test_output_path_already_exists(self):
        with open(self.out, "wb") as f:
            f.write(b"occupied")
        with self.assertRaises(ExportError):
            export_batch(self.image, self.s, self.e, self.out)
        # Existing file must be untouched.
        with open(self.out, "rb") as f:
            self.assertEqual(f.read(), b"occupied")

    def test_bad_range_arguments(self):
        for args in [
            (-1, self.e),
            (self.s, self.s),
            (self.e, self.s),
            (self.s, self.total + 50),
        ]:
            with self.subTest(args=args):
                with self.assertRaises(ExportError):
                    export_batch(self.image, args[0], args[1], self.out)
            self._assert_no_output()

    def test_missing_image_file(self):
        with self.assertRaises(ExportError):
            export_batch(
                os.path.join(self.tmp, "nope.iso"),
                self.s, self.e, self.out,
            )
        self._assert_no_output()

    def test_legal_export_recovers_after_failures(self):
        # First trigger a failure, then a legal export must succeed in the
        # same process and leave a valid output.
        self._corrupt_sector(self.s + 16, 1, b"XXXX")
        with self.assertRaises(ExportError):
            export_batch(self.image, self.s, self.e, self.out)
        self._assert_no_output()

        good_image = os.path.join(self.tmp, "good.iso")
        b2, _r, s2, e2 = im.build_batch(0, _simple_tree())
        im.write_image(good_image, b2.end(), [b2])
        result = export_batch(good_image, s2, e2, self.out)
        self.assertTrue(os.path.exists(self.out))
        self.assertEqual(result.output_bytes % SECTOR, 0)

    def test_unwritable_output_leaves_nothing(self):
        # An output path inside a non-existent directory cannot be created.
        bad_out = os.path.join(self.tmp, "no_such_dir", "out.iso")
        with self.assertRaises(ExportError):
            export_batch(self.image, self.s, self.e, bad_out)
        self.assertFalse(os.path.exists(bad_out))
        # The same process can still export to a valid path.
        result = export_batch(self.image, self.s, self.e, self.out)
        self.assertTrue(os.path.exists(self.out))
        self.assertEqual(result.output_bytes % SECTOR, 0)


if __name__ == "__main__":
    unittest.main()
