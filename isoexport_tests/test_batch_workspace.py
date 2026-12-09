"""Tests for transactional batch commits, snapshots and merge."""

from __future__ import annotations

import io
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, "/workspace")
sys.path.insert(0, "/workspace/isoexport_tests")

import pycdlib  # noqa: E402

from isoexport import (  # noqa: E402
    BatchValidationError,
    Workspace,
)
from isoexport.workspace import allocated_bytes  # noqa: E402

SECTOR = 2048
MIB = 1024 * 1024
TESTDATA = "/workspace/isoexport_testdata"


def _read_pycdlib(image_path: str, *, iso_path=None, joliet_path=None) -> bytes:
    iso = pycdlib.PyCdlib()
    iso.open(image_path)
    try:
        buf = io.BytesIO()
        iso.get_file_from_iso_fp(
            buf, iso_path=iso_path, joliet_path=joliet_path
        )
        return buf.getvalue()
    finally:
        iso.close()


def make_joliet_image(path: str, files) -> None:
    """Create a standard PyCdlib ISO with paired ISO/Joliet paths."""

    iso = pycdlib.PyCdlib()
    iso.new(interchange_level=1, joliet=True, vol_ident="BATCHTEST")
    for spec in files:
        data = spec["data"]
        iso.add_fp(
            io.BytesIO(data),
            len(data),
            spec["iso"],
            joliet_path=spec["joliet"],
        )
    iso.write(path)
    iso.close()


class BatchWorkspaceFunctionalTest(unittest.TestCase):
    def setUp(self):
        os.makedirs(TESTDATA, exist_ok=True)
        self.tmp = tempfile.mkdtemp(prefix="batch_ws_", dir=TESTDATA)
        self.image = os.path.join(self.tmp, "archive.iso")
        self.manifest_old = b"M" * (16 * 1024)
        self.check_old = b"C" * (16 * 1024)
        make_joliet_image(
            self.image,
            [
                {
                    "iso": "/MANIFEST.TXT;1",
                    "joliet": "/清单.txt",
                    "data": self.manifest_old,
                },
                {
                    "iso": "/CHECK.TXT;1",
                    "joliet": "/校验和.txt",
                    "data": self.check_old,
                },
                {
                    "iso": "/KEEP.BIN;1",
                    "joliet": "/保留.bin",
                    "data": b"K" * (4 * 1024),
                },
            ],
        )

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_failed_second_path_rejects_whole_batch(self):
        ws = Workspace(self.image)
        try:
            snap0 = ws.snapshot()
            try:
                with self.assertRaises(BatchValidationError) as ctx:
                    ws.commit(
                        {
                            "/MANIFEST.TXT;1": b"m" * (16 * 1024),
                            "/DOES_NOT_EXIST.TXT;1": b"x",
                        }
                    )
                self.assertIn("不存在", str(ctx.exception))
                self.assertEqual(ws.current_seq, 0)
                self.assertEqual(os.listdir(ws.batches_dir), [])
                self.assertEqual(snap0.read("/清单.txt"), self.manifest_old)
                self.assertEqual(snap0.read("/校验和.txt"), self.check_old)
            finally:
                snap0.close()
        finally:
            ws.close()

    def test_commit_snapshot_aliases_merge_and_reopen(self):
        new_manifest = bytes((i * 7 + 1) & 0xFF for i in range(16 * 1024))
        new_check = b"9" * (16 * 1024)

        ws = Workspace(self.image)
        snap0 = ws.snapshot()
        snap_after_bad = None
        try:
            result = ws.commit(
                [
                    ("/MANIFEST.TXT;1", new_manifest),
                    ("/CHECK.TXT;1", new_check),
                ]
            )
            self.assertEqual(result.seq, 1)
            self.assertEqual(result.lengths, (16 * 1024, 16 * 1024))
            self.assertEqual(result.sector_count, 18)  # 16 data + 2 dirs

            snap1 = ws.snapshot()
            try:
                # The pre-commit snapshot is pinned at version zero.
                self.assertEqual(
                    snap0.read("/MANIFEST.TXT;1"), self.manifest_old
                )
                self.assertEqual(snap0.read("/清单.txt"), self.manifest_old)
                self.assertEqual(
                    snap0.read("/CHECK.TXT;1"), self.check_old
                )
                self.assertEqual(snap0.read("/校验和.txt"), self.check_old)
                self.assertEqual(snap0.read("/保留.bin"), b"K" * 4096)

                # Every record sharing an extent sees the same new version.
                self.assertEqual(
                    snap1.read("/MANIFEST.TXT;1"), new_manifest
                )
                self.assertEqual(snap1.read("/清单.txt"), new_manifest)
                self.assertEqual(
                    snap1.read("/CHECK.TXT;1"), new_check
                )
                self.assertEqual(snap1.read("/校验和.txt"), new_check)
                # Repeated reads on one snapshot are identical.
                self.assertEqual(
                    snap1.read("/清单.txt"), snap1.read("/清单.txt")
                )

                # The virtual snapshot is directly readable by PyCdlib.
                with snap1.pycdlib() as iso:
                    buf = io.BytesIO()
                    iso.get_file_from_iso_fp(
                        buf, iso_path="/MANIFEST.TXT;1"
                    )
                    self.assertEqual(buf.getvalue(), new_manifest)
                    buf = io.BytesIO()
                    iso.get_file_from_iso_fp(
                        buf, joliet_path="/校验和.txt"
                    )
                    self.assertEqual(buf.getvalue(), new_check)

                merge_result = ws.merge()
                self.assertEqual(merge_result.merged_seq, 1)
                self.assertGreaterEqual(merge_result.sectors_written, 16)

                # Old snapshots remain readable after the in-place merge.
                self.assertEqual(
                    snap0.read("/MANIFEST.TXT;1"), self.manifest_old
                )
                self.assertEqual(snap0.read("/清单.txt"), self.manifest_old)
                self.assertEqual(
                    snap1.read("/清单.txt"), new_manifest
                )
            finally:
                snap1.close()

            # An ordinary independent reader sees the complete merged version
            # at the original path, in both directory views.
            self.assertEqual(
                _read_pycdlib(self.image, iso_path="/MANIFEST.TXT;1"),
                new_manifest,
            )
            self.assertEqual(
                _read_pycdlib(self.image, joliet_path="/清单.txt"),
                new_manifest,
            )
            self.assertEqual(
                _read_pycdlib(self.image, iso_path="/CHECK.TXT;1"),
                new_check,
            )
            self.assertEqual(
                _read_pycdlib(self.image, joliet_path="/校验和.txt"),
                new_check,
            )
            self.assertEqual(
                _read_pycdlib(self.image, joliet_path="/保留.bin"),
                b"K" * 4096,
            )
        finally:
            snap0.close()
            ws.close()

        # Reopen the workspace: confirmed commit survives and can merge again.
        ws2 = Workspace(self.image)
        try:
            self.assertEqual(ws2.current_seq, 1)
            self.assertEqual(ws2.read("/清单.txt"), new_manifest)
            second_merge = ws2.merge()
            self.assertEqual(second_merge.sectors_written, 0)
            self.assertGreater(second_merge.garbage_batches_removed, 0)
        finally:
            ws2.close()

        self.assertEqual(
            _read_pycdlib(self.image, joliet_path="/清单.txt"),
            new_manifest,
        )

    def test_length_may_change_within_same_sector_allocation(self):
        image = os.path.join(self.tmp, "length.iso")
        make_joliet_image(
            image,
            [
                {
                    "iso": "/SMALL.TXT;1",
                    "joliet": "/小文件.txt",
                    "data": b"old-" * 10,  # 40 bytes, one sector
                }
            ],
        )
        ws = Workspace(image)
        snap0 = ws.snapshot()
        try:
            ws.commit({"/SMALL.TXT;1": b"z" * 2048})
            snap1 = ws.snapshot()
            ws.commit({"/小文件.txt": b"shorter"})
            snap2 = ws.snapshot()

            self.assertEqual(snap0.read("/SMALL.TXT;1"), b"old-" * 10)
            self.assertEqual(len(snap1.read("/小文件.txt")), 2048)
            self.assertEqual(snap2.read("/SMALL.TXT;1"), b"shorter")
            ws.merge()
        finally:
            snap0.close()
            ws.close()

        self.assertEqual(
            _read_pycdlib(image, iso_path="/SMALL.TXT;1"), b"shorter"
        )
        self.assertEqual(
            _read_pycdlib(image, joliet_path="/小文件.txt"), b"shorter"
        )

        ws2 = Workspace(image)
        try:
            with self.assertRaises(BatchValidationError):
                ws2.commit({"/SMALL.TXT;1": b"x" * 2049})  # two sectors
        finally:
            ws2.close()

    def test_multiple_snapshots_span_commits_and_merges(self):
        ws = Workspace(self.image)
        snap_v0 = ws.snapshot()
        patterns = [
            (bytes([65 + i]) * 16384, bytes([80 + i]) * 16384)
            for i in range(3)
        ]
        snapshots = [snap_v0]
        try:
            for i, (manifest, check) in enumerate(patterns, start=1):
                ws.commit(
                    {
                        "/MANIFEST.TXT;1": manifest,
                        "/CHECK.TXT;1": check,
                    }
                )
                snapshots.append(ws.snapshot())
                if i == 2:
                    ws.merge()

            ws.merge()
            # Snapshot indices: v0, v1, v2(after merge at 2), v3.
            self.assertEqual(snapshots[0].read("/清单.txt"), self.manifest_old)
            self.assertEqual(
                snapshots[1].read("/清单.txt"), patterns[0][0]
            )
            self.assertEqual(
                snapshots[2].read("/清单.txt"), patterns[1][0]
            )
            self.assertEqual(
                snapshots[3].read("/清单.txt"), patterns[2][0]
            )
            self.assertEqual(
                snapshots[3].read("/校验和.txt"), patterns[2][1]
            )
        finally:
            for snap in snapshots:
                snap.close()
            ws.close()

        self.assertEqual(
            _read_pycdlib(self.image, iso_path="/MANIFEST.TXT;1"),
            patterns[-1][0],
        )

    def test_recovery_discards_uncommitted_batch_and_rolls_back_failed_merge(self):
        ws = Workspace(self.image)
        try:
            ws.commit({"/MANIFEST.TXT;1": b"R" * 16384})
            ws.close()
        except Exception:
            ws.close()
            raise

        # Simulate a process killed while writing a later, unconfirmed batch.
        stray_batch = os.path.join(ws.state_dir, "batches", "batch-000000000002")
        os.makedirs(stray_batch)
        with open(os.path.join(stray_batch, "sectors.bin.tmp"), "wb") as fp:
            fp.write(b"partial")

        ws = Workspace(self.image)
        try:
            self.assertEqual(ws.current_seq, 1)
            self.assertEqual(os.listdir(ws.batches_dir), ["batch-000000000001"])
            self.assertEqual(ws.read("/清单.txt"), b"R" * 16384)

            # Inject a failure part-way through the first merge's writes.
            real_pwrite = os.pwrite
            calls = {"n": 0}

            def faulty_pwrite(fd, data, offset):
                result = real_pwrite(fd, data, offset)
                calls["n"] += 1
                if calls["n"] >= 3:
                    raise OSError("simulated sudden write failure")
                return result

            with mock.patch("isoexport.workspace.os.pwrite", side_effect=faulty_pwrite):
                with self.assertRaises(OSError):
                    ws.merge()

            # Reopening (or calling merge again) must roll the partial merge
            # back via its anchor and then publish the confirmed batch.
            result = ws.merge()
            self.assertEqual(result.merged_seq, 1)
            self.assertGreaterEqual(result.sectors_written, 1)
            self.assertEqual(ws.read("/清单.txt"), b"R" * 16384)
        finally:
            ws.close()

        self.assertEqual(
            _read_pycdlib(self.image, joliet_path="/清单.txt"),
            b"R" * 16384,
        )

    def test_truncated_state_file_is_rebuilt_from_batch_log(self):
        ws = Workspace(self.image)
        try:
            ws.commit({"/MANIFEST.TXT;1": b"S" * 16384})
        finally:
            ws.close()

        state_path = os.path.join(self.tmp, "archive.iso.workspace", "state.json")
        with open(state_path, "r+b") as fp:
            fp.truncate(20)

        ws = Workspace(self.image)
        try:
            self.assertEqual(ws.current_seq, 1)
            self.assertEqual(ws.read("/清单.txt"), b"S" * 16384)
            result = ws.commit({"/CHECK.TXT;1": b"T" * 16384})
            self.assertEqual(result.seq, 2)
            ws.merge()
        finally:
            ws.close()

        self.assertEqual(
            _read_pycdlib(self.image, joliet_path="/清单.txt"),
            b"S" * 16384,
        )
        self.assertEqual(
            _read_pycdlib(self.image, iso_path="/CHECK.TXT;1"),
            b"T" * 16384,
        )


class DiskAccountingTest(unittest.TestCase):
    def test_state_usage_is_small_for_two_files(self):
        tmp = tempfile.mkdtemp(prefix="batch_account_", dir=TESTDATA)
        image = os.path.join(tmp, "small.iso")
        make_joliet_image(
            image,
            [
                {"iso": "/A.TXT;1", "joliet": "/a.txt", "data": b"A" * 16384},
                {"iso": "/B.TXT;1", "joliet": "/b.txt", "data": b"B" * 16384},
            ],
        )
        initial_allocated = allocated_bytes(image)
        ws = Workspace(image)
        try:
            snaps = [ws.snapshot(), ws.snapshot()]
            for i in range(16):
                ws.commit(
                    {
                        "/A.TXT;1": bytes([65 + (i % 26)]) * 16384,
                        "/B.TXT;1": bytes([97 + (i % 26)]) * 16384,
                    }
                )
                if i == 7:
                    snaps.append(ws.snapshot())
                if i in (9, 15):
                    ws.merge()
            for snap in snaps:
                snap.close()
            ws.merge()
            state_used = allocated_bytes(ws.state_dir)
            image_used = allocated_bytes(image)
        finally:
            ws.close()
            shutil.rmtree(tmp, ignore_errors=True)

        self.assertGreaterEqual(initial_allocated, 2 * 16 * 1024 + 2 * SECTOR)
        # All batch sector images plus anchors/metadata are only a few MiB.
        self.assertLess(state_used, 8 * MIB, state_used)
        # In-place merge never replaces the large image with a full copy.
        self.assertLess(image_used - initial_allocated, SECTOR)


if __name__ == "__main__":
    unittest.main(verbosity=2)
