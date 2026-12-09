"""Functional tests for isoexport.export_batch.

These build synthetic multi-batch whole-disc images with imagemaker, export
a chosen batch, and open the result with the independent pycdlib reader.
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
from pycdlib.pycdlibexception import PyCdlibInvalidInput  # noqa: E402

from isoexport import ExportError, export_batch  # noqa: E402

SECTOR = 2048


def _list_iso(iso):
    out = []
    for path, _dirs, files in iso.walk(iso_path="/"):
        for f in files:
            out.append((path + "/" + f).replace("//", "/"))
    return sorted(out)


def _list_joliet(iso):
    out = []
    for path, _dirs, files in iso.walk(joliet_path="/"):
        for f in files:
            out.append((path + "/" + f).replace("//", "/"))
    return sorted(out)


def _dirs_iso(iso):
    out = []
    for path, dirs, _files in iso.walk(iso_path="/"):
        for d in dirs:
            out.append((path + "/" + d).replace("//", "/"))
    return sorted(out)


def _dirs_joliet(iso):
    out = []
    for path, dirs, _files in iso.walk(joliet_path="/"):
        for d in dirs:
            out.append((path + "/" + d).replace("//", "/"))
    return sorted(out)


def _read(iso, *, iso_path=None, joliet_path=None):
    buf = io.BytesIO()
    iso.get_file_from_iso_fp(
        buf, iso_path=iso_path, joliet_path=joliet_path
    )
    return buf.getvalue()


class ExportFunctionalTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(
            prefix="fn_", dir="/workspace/isoexport_testdata"
        )
        self.image = os.path.join(self.tmp, "whole.iso")
        self.out = os.path.join(self.tmp, "out.iso")

    def _two_batch_image(self):
        tree1 = im.DirSpec(b"", b"", files=[
            im.FileSpec(
                b"OLD.TXT;1", "旧文件.txt".encode("utf-16-be"),
                chunks=[b"old-one\n" * 200],
            ),
        ], subdirs=[
            im.DirSpec(b"OLDDIR", "旧目录".encode("utf-16-be"), files=[
                im.FileSpec(
                    b"KEEP.DAT;1", "保留.dat".encode("utf-16-be"),
                    chunks=[b"K" * 3000],
                ),
            ]),
        ])
        b1, root1, s1, e1 = im.build_batch(0, tree1)
        old_ext = root1.files[0].extents[0]
        keep_ext = root1.subdirs[0].files[0].extents[0]

        tree2 = im.DirSpec(b"", b"", files=[
            im.FileSpec(
                b"NEW.TXT;1", "新文件.txt".encode("utf-16-be"),
                chunks=[b"new-two\n" * 60],
            ),
            im.FileSpec(
                b"REF.TXT;1", "引用.txt".encode("utf-16-be"),
                explicit_extents=[old_ext],
            ),
            im.FileSpec(
                b"MULTI.BIN;1", "多区间.bin".encode("utf-16-be"),
                chunks=[b"A" * 2100, b"B" * 300, b"C" * 5],
            ),
            im.FileSpec(
                b"EMPTY.;1", "空文件".encode("utf-16-be"), chunks=[]
            ),
            im.FileSpec(
                b"IONLY.;1", "仅ISO文件".encode("utf-16-be"),
                chunks=[b"iso-only"], iso_only=True,
            ),
            im.FileSpec(
                b"JONLY.;1", "仅Joliet文件".encode("utf-16-be"),
                chunks=[b"jol-only"], joliet_only=True,
            ),
        ], subdirs=[
            im.DirSpec(b"SUBDIR", "子目录".encode("utf-16-be"), files=[
                im.FileSpec(
                    b"KEEP.DAT;1", "保留.dat".encode("utf-16-be"),
                    explicit_extents=[keep_ext],
                ),
            ]),
            im.DirSpec(b"EMPTYDIR", "空目录".encode("utf-16-be")),
        ])
        b2, _root2, s2, e2 = im.build_batch(e1, tree2)
        im.write_image(self.image, b2.end(), [b1, b2])
        return (s1, e1), (s2, e2)

    def test_export_second_batch_full_content(self):
        _b1, (s2, e2) = self._two_batch_image()
        result = export_batch(self.image, s2, e2, self.out)
        self.assertTrue(os.path.exists(self.out))
        # Output must be a whole number of sectors and start with a system
        # area so ordinary readers can open it at sector zero.
        self.assertEqual(result.output_bytes % SECTOR, 0)
        with open(self.out, "rb") as f:
            self.assertEqual(f.read(16), b"\x00" * 16)

        iso = pycdlib.PyCdlib()
        iso.open(self.out)
        try:
            self.assertEqual(
                _list_iso(iso),
                sorted([
                    "/EMPTY.;1",
                    "/IONLY.;1",
                    "/MULTI.BIN;1",
                    "/NEW.TXT;1",
                    "/REF.TXT;1",
                    "/SUBDIR/KEEP.DAT;1",
                ]),
            )
            self.assertEqual(
                _list_joliet(iso),
                sorted([
                    "/空文件",
                    "/新文件.txt",
                    "/引用.txt",
                    "/多区间.bin",
                    "/仅Joliet文件",
                    "/子目录/保留.dat",
                ]),
            )
            self.assertEqual(_dirs_iso(iso), ["/EMPTYDIR", "/SUBDIR"])
            self.assertEqual(_dirs_joliet(iso), ["/子目录", "/空目录"])

            # File contents across both views, including old-batch extents
            # and multi-extent chains.
            self.assertEqual(
                _read(iso, iso_path="/NEW.TXT;1"), b"new-two\n" * 60
            )
            self.assertEqual(
                _read(iso, iso_path="/REF.TXT;1"), b"old-one\n" * 200
            )
            self.assertEqual(
                _read(iso, iso_path="/MULTI.BIN;1"),
                b"A" * 2100 + b"B" * 300 + b"C" * 5,
            )
            self.assertEqual(_read(iso, iso_path="/EMPTY.;1"), b"")
            self.assertEqual(
                _read(iso, iso_path="/SUBDIR/KEEP.DAT;1"), b"K" * 3000
            )
            self.assertEqual(
                _read(iso, joliet_path="/引用.txt"), b"old-one\n" * 200
            )
            self.assertEqual(
                _read(iso, joliet_path="/多区间.bin"),
                b"A" * 2100 + b"B" * 300 + b"C" * 5,
            )
            self.assertEqual(_read(iso, joliet_path="/空文件"), b"")
            self.assertEqual(
                _read(iso, joliet_path="/子目录/保留.dat"), b"K" * 3000
            )
            self.assertEqual(
                _read(iso, joliet_path="/仅Joliet文件"), b"jol-only"
            )

            # Batch-1-only paths must not exist in either view.
            with self.assertRaises(PyCdlibInvalidInput):
                iso.get_record(iso_path="/OLD.TXT;1")
            with self.assertRaises(PyCdlibInvalidInput):
                iso.get_record(joliet_path="/旧文件.txt")
            with self.assertRaises(PyCdlibInvalidInput):
                iso.get_record(iso_path="/OLDDIR")
        finally:
            iso.close()

    def test_views_can_have_different_hierarchy(self):
        # A directory present only in one view, and a file placed in
        # differently named nested directories per view.
        tree = im.DirSpec(b"", b"", subdirs=[
            im.DirSpec(b"ISODIR", "JOL目录".encode("utf-16-be"), files=[
                im.FileSpec(
                    b"F.;1", "f.txt".encode("utf-16-be"),
                    chunks=[b"shared-bytes"],
                ),
            ]),
            im.DirSpec(
                b"IONLYDIR", b"x", iso_only=True,
            ),
            im.DirSpec(
                b"X", "仅J目录".encode("utf-16-be"), joliet_only=True,
            ),
        ])
        b, _r, s, e = im.build_batch(0, tree)
        im.write_image(self.image, b.end(), [b])
        export_batch(self.image, s, e, self.out)

        iso = pycdlib.PyCdlib()
        iso.open(self.out)
        try:
            self.assertEqual(_dirs_iso(iso), ["/IONLYDIR", "/ISODIR"])
            self.assertEqual(
                _dirs_joliet(iso),
                sorted(["/JOL目录", "/仅J目录"]),
            )
            self.assertEqual(_read(iso, iso_path="/ISODIR/F.;1"),
                             b"shared-bytes")
            self.assertEqual(
                _read(iso, joliet_path="/JOL目录/f.txt"), b"shared-bytes"
            )
            with self.assertRaises(PyCdlibInvalidInput):
                iso.get_record(iso_path="/仅J目录")
        finally:
            iso.close()

    def test_shared_extent_used_by_both_views(self):
        payload = b"same-extent-data" * 100
        tree = im.DirSpec(b"", b"", files=[
            im.FileSpec(
                b"A.;1", "a.txt".encode("utf-16-be"), chunks=[payload]
            ),
        ])
        b, root, s, e = im.build_batch(0, tree)
        ext = root.files[0].extents[0]
        # A second file in a subdirectory points at the same extent.
        tree2 = im.DirSpec(b"", b"", subdirs=[
            im.DirSpec(b"D", "目录".encode("utf-16-be"), files=[
                im.FileSpec(
                    b"B.;1", "b.txt".encode("utf-16-be"),
                    explicit_extents=[ext],
                ),
            ]),
        ])
        # Merge into one tree by rebuilding with both files referencing ext.
        merged = im.DirSpec(b"", b"", files=[
            im.FileSpec(
                b"A.;1", "a.txt".encode("utf-16-be"),
                explicit_extents=[ext],
            ),
        ], subdirs=[
            im.DirSpec(b"D", "目录".encode("utf-16-be"), files=[
                im.FileSpec(
                    b"B.;1", "b.txt".encode("utf-16-be"),
                    explicit_extents=[ext],
                ),
            ]),
        ])
        b2, _r, s2, e2 = im.build_batch(b.end(), merged)
        im.write_image(self.image, b2.end(), [b, b2])
        result = export_batch(self.image, s2, e2, self.out)

        iso = pycdlib.PyCdlib()
        iso.open(self.out)
        try:
            self.assertEqual(_read(iso, iso_path="/A.;1"), payload)
            self.assertEqual(_read(iso, iso_path="/D/B.;1"), payload)
            # The shared payload occupies one extent; output must not carry
            # two copies.  Output sectors = metadata + one data extent.
            data_sectors = (len(payload) + SECTOR - 1) // SECTOR
            self.assertLessEqual(
                result.output_sectors,
                40 + data_sectors,  # generous metadata ceiling
            )
        finally:
            iso.close()

    def test_source_image_is_unchanged(self):
        _b1, (s2, e2) = self._two_batch_image()
        with open(self.image, "rb") as f:
            before = f.read()
        export_batch(self.image, s2, e2, self.out)
        with open(self.image, "rb") as f:
            after = f.read()
        self.assertEqual(before, after)

    def test_export_first_batch_standalone(self):
        (s1, e1), _b2 = self._two_batch_image()
        export_batch(self.image, s1, e1, self.out)
        iso = pycdlib.PyCdlib()
        iso.open(self.out)
        try:
            self.assertEqual(
                _list_iso(iso), ["/OLD.TXT;1", "/OLDDIR/KEEP.DAT;1"]
            )
            self.assertEqual(
                _read(iso, iso_path="/OLD.TXT;1"), b"old-one\n" * 200
            )
        finally:
            iso.close()


if __name__ == "__main__":
    unittest.main()
