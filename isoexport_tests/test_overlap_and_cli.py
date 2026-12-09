"""Tests for data/metadata overlap rejection and the CLI entry point."""

import os
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, "/workspace")
sys.path.insert(0, "/workspace/isoexport_tests")

import imagemaker as im  # noqa: E402

from isoexport import ExportError, export_batch  # noqa: E402

SECTOR = 2048


def _tree():
    return im.DirSpec(b"", b"", files=[
        im.FileSpec(
            b"F.TXT;1", "文件.txt".encode("utf-16-be"),
            chunks=[b"payload" * 400],
        ),
    ])


class OverlapTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(
            prefix="ovl_", dir="/workspace/isoexport_testdata"
        )
        self.image = os.path.join(self.tmp, "whole.iso")
        self.out = os.path.join(self.tmp, "out.iso")

    def test_file_data_overlapping_path_table_rejected(self):
        b, _r, s, e = im.build_batch(0, _tree())
        im.write_image(self.image, b.end(), [b])
        # The path table region starts at batch+19 (16 system + 3 VD).
        pt_lba = s + 19
        with open(self.image, "rb") as f:
            f.seek((s + 16) * SECTOR)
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
        # Point both-endian LBA of the file at the path table sector.
        blob[target + 2:target + 6] = pt_lba.to_bytes(4, "little")
        blob[target + 6:target + 10] = pt_lba.to_bytes(4, "big")
        with open(self.image, "r+b") as f:
            f.seek(root_lba * SECTOR)
            f.write(bytes(blob))
        with self.assertRaises(ExportError) as ctx:
            export_batch(self.image, s, e, self.out)
        self.assertIn("重叠", str(ctx.exception))
        self.assertFalse(os.path.exists(self.out))

    def test_iso_file_overlapping_joliet_only_directory_rejected(self):
        # Regression for an ordering bug: the ISO view is parsed first, so a
        # file whose extent lands on a Joliet-only directory sector must
        # still be rejected once both views' metadata is registered.
        tree = im.DirSpec(b"", b"", files=[
            im.FileSpec(
                b"F.TXT;1", "文件.txt".encode("utf-16-be"),
                chunks=[b"p" * 100],  # single sector
            ),
        ], subdirs=[
            im.DirSpec(
                b"X", "仅J目录".encode("utf-16-be"), joliet_only=True
            ),
        ])
        b, root, s, e = im.build_batch(0, tree)
        im.write_image(self.image, b.end(), [b])

        # The Joliet-only directory has a Joliet extent but no ISO extent.
        (jonly,) = root.subdirs
        jol_sector = jonly.jol_lba

        # Rewrite the ISO file record's LBA to that Joliet directory sector.
        with open(self.image, "rb") as f:
            f.seek((s + 16) * SECTOR)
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
        blob[target + 2:target + 6] = jol_sector.to_bytes(4, "little")
        blob[target + 6:target + 10] = jol_sector.to_bytes(4, "big")
        with open(self.image, "r+b") as f:
            f.seek(root_lba * SECTOR)
            f.write(bytes(blob))

        with self.assertRaises(ExportError) as ctx:
            export_batch(self.image, s, e, self.out)
        self.assertIn("重叠", str(ctx.exception))
        self.assertFalse(os.path.exists(self.out))


class CliTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(
            prefix="cli_", dir="/workspace/isoexport_testdata"
        )
        self.image = os.path.join(self.tmp, "whole.iso")
        self.out = os.path.join(self.tmp, "out.iso")
        b, _r, self.s, self.e = im.build_batch(0, _tree())
        im.write_image(self.image, b.end(), [b])

    def test_cli_success(self):
        proc = subprocess.run(
            [
                sys.executable, "-m", "isoexport",
                self.image, str(self.s), str(self.e), self.out,
            ],
            cwd="/workspace",
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(os.path.exists(self.out))
        self.assertIn("已导出", proc.stdout)

    def test_cli_failure_leaves_no_output(self):
        proc = subprocess.run(
            [
                sys.executable, "-m", "isoexport",
                self.image, str(self.s), str(self.s), self.out,
            ],
            cwd="/workspace",
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("导出失败", proc.stderr)
        self.assertFalse(os.path.exists(self.out))


if __name__ == "__main__":
    unittest.main()
