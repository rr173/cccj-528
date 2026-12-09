"""Byte-budget test against a >=384 MiB multi-batch image.

Layout (all sizes logical; the gap is a sparse hole):

  [batch 1 metadata][24 MiB shared data][........ sparse gap ........]
  [batch 2 metadata][24 MiB new data]

The target batch (batch 2) directory views reference the 24 MiB of batch-1
data from *both* views, plus 24 MiB of freshly burned data.  Data is
deduplicated by whole-disc byte position, so a correct exporter reads 48
MiB of file data plus at most 1 MiB of metadata, never the whole 384 MiB
image and never a second copy of the shared 24 MiB.
"""

import io
import os
import sys
import tempfile
import unittest

sys.path.insert(0, "/workspace")
sys.path.insert(0, "/workspace/isoexport_tests")

import imagemaker as im  # noqa: E402
import pycdlib  # noqa: E402

from isoexport import export_batch  # noqa: E402

SECTOR = 2048
MIB = 1024 * 1024
SHARED_MIB = 24
NEW_MIB = 24
FILE_MIB = 3  # 8 files per group => 24 MiB each
GAP_MIB = 340  # pushes the image past 384 MiB without costing disk


class ByteBudgetTest(unittest.TestCase):
    def test_large_image_read_budget(self):
        tmp = tempfile.mkdtemp(prefix="budget_", dir="/workspace/isoexport_testdata")
        image = os.path.join(tmp, "whole.iso")
        out = os.path.join(tmp, "out.iso")

        n_group = SHARED_MIB // FILE_MIB  # 8

        # ---- Batch 1: metadata + 24 MiB shared data ---------------------
        b1_files = []
        for i in range(n_group):
            b1_files.append(
                im.FileSpec(
                    ("S%d.BIN;1" % i).encode("ascii"),
                    ("共享%d.bin" % i).encode("utf-16-be"),
                    chunks=[bytes([10 + i]) * (FILE_MIB * MIB)],
                )
            )
        tree1 = im.DirSpec(b"", b"", files=b1_files)
        b1, root1, s1, e1 = im.build_batch(0, tree1)
        shared_extents = [f.extents[0] for f in root1.files]
        self.assertEqual(
            sum(sec for _lba, size in shared_extents
                for sec in [(size + SECTOR - 1) // SECTOR]) * SECTOR,
            SHARED_MIB * MIB,
        )

        # ---- Sparse gap, then batch 2 -----------------------------------
        gap_sectors = GAP_MIB * MIB // SECTOR
        b2_base = e1 + gap_sectors

        b2_files = []
        # Shared (batch-1) data referenced from BOTH views.
        for i, ext in enumerate(shared_extents):
            b2_files.append(
                im.FileSpec(
                    ("S%d.BIN;1" % i).encode("ascii"),
                    ("共享%d.bin" % i).encode("utf-16-be"),
                    explicit_extents=[ext],
                )
            )
        # Freshly burned data inside the target batch.
        for i in range(NEW_MIB // FILE_MIB):
            b2_files.append(
                im.FileSpec(
                    ("N%d.BIN;1" % i).encode("ascii"),
                    ("新%d.bin" % i).encode("utf-16-be"),
                    chunks=[bytes([30 + i]) * (FILE_MIB * MIB)],
                )
            )
        tree2 = im.DirSpec(b"", b"", files=b2_files)
        b2, _r2, s2, e2 = im.build_batch(b2_base, tree2)
        total_sectors = b2.end()
        self.assertGreaterEqual(total_sectors * SECTOR, 384 * MIB)
        im.write_image(image, total_sectors, [b1, b2])

        # Logical size is large; physical footprint stays small (sparse).
        logical = os.path.getsize(image)
        self.assertGreaterEqual(logical, 384 * MIB)

        result = export_batch(image, s2, e2, out)

        # ---- Hard metering requirement ----------------------------------
        self.assertLessEqual(
            result.source_bytes_read, 52 * MIB,
            "source read %d bytes exceeds 52 MiB budget"
            % result.source_bytes_read,
        )
        # Sanity: it must still read essentially all 48 MiB of data.
        self.assertGreaterEqual(result.source_bytes_read, 48 * MIB)

        # ---- Output carries a single copy of each distinct extent -------
        # 48 MiB data + small metadata, well under a two-copy (72 MiB) size.
        self.assertLess(
            result.output_bytes, 48 * MIB + 2 * MIB,
            "output %d implies duplicated shared data" % result.output_bytes,
        )

        # ---- The standalone image is fully readable ---------------------
        iso = pycdlib.PyCdlib()
        iso.open(out)
        try:
            # Spot-check shared (old-batch) and new (current-batch) files in
            # both views, including full-byte equality on the first/last MiB.
            for i, code in ((0, 10), (7, 17)):
                buf = io.BytesIO()
                iso.get_file_from_iso_fp(
                    buf, iso_path="/S%d.BIN;1" % i
                )
                data = buf.getvalue()
                self.assertEqual(len(data), FILE_MIB * MIB)
                self.assertEqual(data[:MIB], bytes([code]) * MIB)
                self.assertEqual(data[-MIB:], bytes([code]) * MIB)

                buf = io.BytesIO()
                iso.get_file_from_iso_fp(
                    buf, joliet_path="/共享%d.bin" % i
                )
                self.assertEqual(buf.getvalue()[:4096],
                                 bytes([code]) * 4096)

            buf = io.BytesIO()
            iso.get_file_from_iso_fp(buf, iso_path="/N0.BIN;1")
            self.assertEqual(buf.getvalue()[:4096], bytes([30]) * 4096)
            buf = io.BytesIO()
            iso.get_file_from_iso_fp(buf, joliet_path="/新7.bin")
            self.assertEqual(buf.getvalue()[:4096], bytes([37]) * 4096)
        finally:
            iso.close()

        # Source image untouched.
        self.assertEqual(os.path.getsize(image), logical)


if __name__ == "__main__":
    unittest.main()
