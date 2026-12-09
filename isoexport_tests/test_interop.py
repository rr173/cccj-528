"""Tests against images produced by the independent pycdlib writer.

These exercise structures the hand-built imagemaker does not emit, notably
real multi-sector directories with records laid across sector boundaries.
"""

import io
import os
import sys
import tempfile
import unittest

sys.path.insert(0, "/workspace")
sys.path.insert(0, "/workspace/isoexport_tests")

import pycdlib  # noqa: E402

from isoexport import export_batch  # noqa: E402

SECTOR = 2048


class PycdlibInteropTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(
            prefix="interop_", dir="/workspace/isoexport_testdata"
        )
        self.src = os.path.join(self.tmp, "src.iso")
        self.out = os.path.join(self.tmp, "out.iso")

    def test_multisector_directory_roundtrip(self):
        n = 120  # forces the root directory across several sectors
        iso = pycdlib.PyCdlib()
        iso.new(interchange_level=3, joliet=3, vol_ident="MULTISECT")
        payloads = {}
        for i in range(n):
            payload = ("content-%d" % i).encode() * 3
            payloads[i] = payload
            iso.add_fp(
                io.BytesIO(payload), len(payload),
                "/FILE%04d.DAT;1" % i,
                joliet_path="/文件%04d.dat" % i,
            )
        iso.add_directory("/DIR001", joliet_path="/目录一")
        nested = b"nested\x00"
        iso.add_fp(
            io.BytesIO(nested), len(nested),
            "/DIR001/INNER.TXT;1",
            joliet_path="/目录一/内部.txt",
        )
        iso.write(self.src)
        iso.close()

        sectors = os.path.getsize(self.src) // SECTOR
        with open(self.src, "rb") as f:
            f.seek(16 * SECTOR)
            pvd = f.read(SECTOR)
        root_size = int.from_bytes(pvd[166:170], "little")
        self.assertGreaterEqual((root_size + SECTOR - 1) // SECTOR, 2)

        result = export_batch(self.src, 0, sectors, self.out)
        self.assertEqual(result.output_bytes % SECTOR, 0)

        out_iso = pycdlib.PyCdlib()
        out_iso.open(self.out)
        try:
            iso_count = sum(
                len(files)
                for _p, _d, files in out_iso.walk(iso_path="/")
            )
            jol_count = sum(
                len(files)
                for _p, _d, files in out_iso.walk(joliet_path="/")
            )
            self.assertEqual(iso_count, n + 1)
            self.assertEqual(jol_count, n + 1)

            for i in (0, 59, n - 1):
                buf = io.BytesIO()
                out_iso.get_file_from_iso_fp(
                    buf, iso_path="/FILE%04d.DAT;1" % i
                )
                self.assertEqual(buf.getvalue(), payloads[i])
                buf = io.BytesIO()
                out_iso.get_file_from_iso_fp(
                    buf, joliet_path="/文件%04d.dat" % i
                )
                self.assertEqual(buf.getvalue(), payloads[i])

            buf = io.BytesIO()
            out_iso.get_file_from_iso_fp(
                buf, joliet_path="/目录一/内部.txt"
            )
            self.assertEqual(buf.getvalue(), nested)
        finally:
            out_iso.close()

    def test_single_empty_directory_image(self):
        iso = pycdlib.PyCdlib()
        iso.new(joliet=3, vol_ident="EMPTY")
        iso.write(self.src)
        iso.close()
        sectors = os.path.getsize(self.src) // SECTOR
        export_batch(self.src, 0, sectors, self.out)

        out_iso = pycdlib.PyCdlib()
        out_iso.open(self.out)
        try:
            seen = [
                d
                for _p, dirs, _f in out_iso.walk(iso_path="/")
                for d in dirs
            ]
            self.assertEqual(seen, [])
        finally:
            out_iso.close()


if __name__ == "__main__":
    unittest.main()
