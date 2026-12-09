import io
import os
import sys
import tempfile

sys.path.insert(0, "/workspace")
sys.path.insert(0, "/workspace/isoexport_tests")

import imagemaker as im
import pycdlib
from pycdlib.pycdlibexception import PyCdlibInvalidInput
from isoexport import export_batch

d = tempfile.mkdtemp(prefix="smoke_", dir="/workspace/isoexport_testdata")
img = os.path.join(d, "whole.iso")
out = os.path.join(d, "batch2.iso")

tree1 = im.DirSpec(b"", b"", files=[
    im.FileSpec(b"OLD.TXT;1", "旧文件.txt".encode("utf-16-be"),
                chunks=[b"old-batch-one-data\n" * 100]),
], subdirs=[
    im.DirSpec(b"OLDDIR", "旧目录".encode("utf-16-be"), files=[
        im.FileSpec(b"KEEP.DAT;1", "保留.dat".encode("utf-16-be"),
                    chunks=[b"x" * 2500]),
    ]),
])
b1, root1, s1, e1 = im.build_batch(0, tree1)
old_ext = root1.files[0].extents[0]
keep_ext = root1.subdirs[0].files[0].extents[0]

tree2 = im.DirSpec(b"", b"", files=[
    im.FileSpec(b"NEW.TXT;1", "新文件.txt".encode("utf-16-be"),
                chunks=[b"new-batch-two\n" * 50]),
    im.FileSpec(b"REF.TXT;1", "引用.txt".encode("utf-16-be"),
                explicit_extents=[old_ext]),
    im.FileSpec(b"MULTI.BIN;1", "多区间.bin".encode("utf-16-be"),
                chunks=[b"A" * 2100, b"B" * 300]),
    im.FileSpec(b"EMPTY.;1", "空文件".encode("utf-16-be"), chunks=[]),
    im.FileSpec(b"GONE1.;1", "仅ISO".encode("utf-16-be"),
                chunks=[b"iso-only"], iso_only=True),
], subdirs=[
    im.DirSpec(b"SUBDIR", "子目录".encode("utf-16-be"), files=[
        im.FileSpec(b"KEEP.DAT;1", "保留.dat".encode("utf-16-be"),
                    explicit_extents=[keep_ext]),
        im.FileSpec(b"JONLY.;1", "仅Joliet的文件".encode("utf-16-be"),
                    chunks=[b"j-only"], joliet_only=True),
    ]),
    im.DirSpec(b"EMPTYDIR", "空目录".encode("utf-16-be")),
])
b2, root2, s2, e2 = im.build_batch(e1, tree2)
im.write_image(img, b2.end(), [b1, b2])

res = export_batch(img, s2, e2, out)
print("read bytes:", res.source_bytes_read, "out:", res.output_bytes)

iso = pycdlib.PyCdlib()
iso.open(out)
paths_iso = []
for path, _dd, files in iso.walk(iso_path="/"):
    for f in files:
        paths_iso.append(path + "/" + f)
print("ISO files:", paths_iso)
paths_j = []
for path, _dd, files in iso.walk(joliet_path="/"):
    for f in files:
        paths_j.append(path + "/" + f)
print("Joliet files:", paths_j)
for p, expect in [
    ("/NEW.TXT;1", b"new-batch-two\n" * 50),
    ("/REF.TXT;1", b"old-batch-one-data\n" * 100),
    ("/MULTI.BIN;1", b"A" * 2100 + b"B" * 300),
    ("/SUBDIR/KEEP.DAT;1", b"x" * 2500),
    ("/EMPTY.;1", b""),
]:
    buf = io.BytesIO()
    iso.get_file_from_iso_fp(buf, iso_path=p)
    got = buf.getvalue()
    assert got == expect, (p, len(got), len(expect))
print("ISO content OK")
for p, expect in [
    ("/新文件.txt", b"new-batch-two\n" * 50),
    ("/引用.txt", b"old-batch-one-data\n" * 100),
    ("/多区间.bin", b"A" * 2100 + b"B" * 300),
    ("/子目录/保留.dat", b"x" * 2500),
    ("/空文件", b""),
    ("/子目录/仅Joliet的文件", b"j-only"),
]:
    buf = io.BytesIO()
    iso.get_file_from_iso_fp(buf, joliet_path=p)
    assert buf.getvalue() == expect, p
print("Joliet content OK")
for fn in ("/OLD.TXT;1",):
    try:
        iso.get_record(iso_path=fn)
        raise AssertionError(fn)
    except PyCdlibInvalidInput:
        pass
for fn in ("/旧文件.txt",):
    try:
        iso.get_record(joliet_path=fn)
        raise AssertionError(fn)
    except PyCdlibInvalidInput:
        pass
iso.close()
print("stale paths absent OK")
print("SMOKE PASS")
