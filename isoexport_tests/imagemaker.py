"""Build synthetic multi-batch whole-disc ISO images for tests.

This is test support code, deliberately independent of ``isoexport``: it
writes raw ISO 9660 + Joliet structures by hand so that tests can also
deliberately corrupt individual fields.

A whole-disc image is built as:

  [batch 1][batch 2]...

Each batch is a self-laid-out group of sectors (volume descriptors, path
tables, directories, optional data).  Directory records always store the
whole-disc LBA, exactly like an appended multi-session burn.  Files may
either carry inline payloads (the builder allocates data sectors inside the
batch) or explicit extents (whole-disc LBA + sector count) so they can
reference data burned by an earlier batch.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

SECTOR = 2048
MAGIC = b"CD001"


def both16(v: int) -> bytes:
    return v.to_bytes(2, "little") + v.to_bytes(2, "big")


def both32(v: int) -> bytes:
    return v.to_bytes(4, "little") + v.to_bytes(4, "big")


def pad_to(b: bytes, n: int) -> bytes:
    r = len(b) % n
    return b + (b"\x00" * (n - r) if r else b"")


@dataclass
class FileSpec:
    iso_name: bytes
    joliet_name: bytes
    # Inline payload chunks; each chunk becomes one file extent.  Empty list
    # means an empty file.
    chunks: List[bytes] = field(default_factory=list)
    # Instead of inline chunks, reference explicit whole-disc extents:
    # list of (lba, size_in_bytes).
    explicit_extents: Optional[List[Tuple[int, int]]] = None
    joliet_only: bool = False
    iso_only: bool = False


@dataclass
class DirSpec:
    iso_name: bytes
    joliet_name: bytes
    files: List[FileSpec] = field(default_factory=list)
    subdirs: List["DirSpec"] = field(default_factory=list)
    joliet_only: bool = False
    iso_only: bool = False


@dataclass
class _PlacedFile:
    spec: FileSpec
    extents: List[Tuple[int, int]]  # (whole-disc lba, size bytes)
    iso_parent: Optional["_PlacedDir"]
    joliet_parent: Optional["_PlacedDir"]


@dataclass
class _PlacedDir:
    spec: Optional[DirSpec]
    iso_name: bytes
    joliet_name: bytes
    lba: int = 0
    jol_lba: int = 0
    size: int = 0
    files: List[_PlacedFile] = field(default_factory=list)
    subdirs: List["_PlacedDir"] = field(default_factory=list)
    iso_parent_lba: int = 0
    joliet_parent_lba: int = 0
    iso_pt_number: int = 0
    jol_pt_number: int = 0
    iso_only: bool = False
    joliet_only: bool = False


# --------------------------------------------------------------------------
# Directory records
# --------------------------------------------------------------------------

def make_record(
    lba: int,
    size: int,
    flags: int,
    identifier: bytes,
    date: bytes,
) -> bytes:
    fixed = bytearray(33)
    fixed[1] = 0  # extended attribute record length
    fixed[2:10] = both32(lba)
    fixed[10:18] = both32(size)
    fixed[18:25] = date
    fixed[25] = flags
    fixed[26] = 0  # file unit size
    fixed[27] = 0  # interleave gap
    fixed[28:32] = both16(1)  # volume sequence number
    fixed[32] = len(identifier)
    body = bytes(fixed) + identifier
    if len(body) % 2 == 1:
        body += b"\x00"
    if len(body) < 34:
        body += b"\x00" * (34 - len(body))
    return bytes([len(body)]) + body[1:]


def build_dir_sector_stream(records: List[bytes]) -> bytes:
    """Lay records out into padded whole sectors."""

    out = bytearray()
    offset = 0
    for rec in records:
        if offset and offset + len(rec) > (offset // SECTOR + 1) * SECTOR:
            out += b"\x00" * (((offset // SECTOR + 1) * SECTOR) - offset)
            offset = len(out)
        out += rec
        offset += len(rec)
    if len(out) % SECTOR:
        out += b"\x00" * (SECTOR - len(out) % SECTOR)
    return bytes(out)


# --------------------------------------------------------------------------
# Volume descriptors / path tables
# --------------------------------------------------------------------------

ZERO_DATE = b"0" * 7 + bytes([0])  # 17 bytes for VD date fields
REC_DATE = b"0" * 7  # 7 bytes for directory record dates


def make_volume_descriptor(
    vd_type: int,
    volume_sectors: int,
    pt_size: int,
    pt_l_lba: int,
    pt_m_lba: int,
    pt_l_dup: int,
    pt_m_dup: int,
    root_record: bytes,
) -> bytes:
    vd = bytearray(SECTOR)
    vd[0] = vd_type
    vd[1:6] = MAGIC
    vd[6] = 1
    # system identifier (32) and volume identifier (32)
    vd[8:40] = b"".ljust(32, b" ")
    vd[40:72] = ("TESTVOL%02d" % vd_type).encode("ascii").ljust(32, b" ")
    vd[80:88] = both32(volume_sectors)
    if vd_type == 2:
        vd[88:120] = b"%/@".ljust(32, b"\x00")  # Joliet escape sequences
    vd[120:124] = both16(1)  # volume set size
    vd[124:128] = both16(1)  # volume sequence number
    vd[128:132] = both16(SECTOR)  # logical block size
    vd[132:140] = both32(pt_size)
    vd[140:144] = pt_l_lba.to_bytes(4, "little")
    vd[144:148] = pt_l_dup.to_bytes(4, "little")
    vd[148:152] = pt_m_lba.to_bytes(4, "big")
    vd[152:156] = pt_m_dup.to_bytes(4, "big")
    vd[156:156 + len(root_record)] = root_record
    # Volume creation etc. dates (17 bytes each).
    for off in (813, 830, 847, 864):
        vd[off:off + 17] = ZERO_DATE
    vd[881] = 1  # file structure version
    return bytes(vd)


def make_terminator() -> bytes:
    t = bytearray(SECTOR)
    t[0] = 255
    t[1:6] = MAGIC
    t[6] = 1
    return bytes(t)


def build_path_table(
    ordered_dirs: List[_PlacedDir],
    name_attr: str,
    lba_attr: str,
    number_attr: str,
    big_endian: bool,
) -> bytes:
    order = "big" if big_endian else "little"
    table = bytearray()
    for idx, d in enumerate(ordered_dirs):
        name = b"\x01" if idx == 0 else getattr(d, name_attr)
        if idx == 0:
            parent = 1
        else:
            (parent_node,) = [
                cand for cand in ordered_dirs if d in cand.subdirs
            ]
            parent = getattr(parent_node, number_attr)
        rec = bytearray()
        rec.append(len(name))
        rec.append(0)
        rec += getattr(d, lba_attr).to_bytes(4, order)
        rec += parent.to_bytes(2, order)
        rec += name
        if len(name) % 2 == 1:
            rec.append(0)
        table += rec
    return pad_to(bytes(table), SECTOR)


def _path_table_byte_size(ordered: List[_PlacedDir], name_attr: str) -> int:
    total = 0
    for idx, d in enumerate(ordered):
        name = b"\x01" if idx == 0 else getattr(d, name_attr)
        total += 8 + len(name) + (len(name) & 1)
    return total


# --------------------------------------------------------------------------
# Batch assembly
# --------------------------------------------------------------------------

class BatchBuilder:
    def __init__(self, base_sector: int):
        self.base = base_sector
        self.cursor = base_sector
        self.blobs: Dict[int, bytes] = {}
        self.data_writes: Dict[int, bytes] = {}  # lba -> sector blob

    def allocate(self, sectors: int) -> int:
        lba = self.cursor
        self.cursor += sectors
        return lba

    def write_blob(self, blob: bytes) -> int:
        assert len(blob) % SECTOR == 0
        lba = self.allocate(len(blob) // SECTOR)
        self.blobs[lba] = blob
        return l

    def write_data_sector(self, lba: int, blob: bytes) -> None:
        assert len(blob) == SECTOR
        self.data_writes[lba] = blob

    def end(self) -> int:
        return self.cursor


def _place_tree(
    spec: Optional[DirSpec],
    iso_name: bytes,
    joliet_name: bytes,
    builder: BatchBuilder,
    explicit_pool: Dict[bytes, Tuple[int, int]],
    is_root: bool = False,
) -> _PlacedDir:
    node = _PlacedDir(spec=spec, iso_name=iso_name, joliet_name=joliet_name)
    if spec is not None:
        node.iso_only = spec.iso_only
        node.joliet_only = spec.joliet_only
    for f in spec.files if spec else []:
        extents: List[Tuple[int, int]] = []
        if f.explicit_extents is not None:
            extents = list(f.explicit_extents)
        else:
            for chunk in f.chunks:
                sec = (len(chunk) + SECTOR - 1) // SECTOR
                lba = builder.allocate(sec)
                blob = chunk.ljust(sec * SECTOR, b"\x00")
                for i in range(sec):
                    builder.write_data_sector(
                        lba + i, blob[i * SECTOR:(i + 1) * SECTOR]
                    )
                extents.append((lba, len(chunk)))
        node.files.append(
            _PlacedFile(
                spec=f,
                extents=extents,
                iso_parent=None if f.joliet_only else node,
                joliet_parent=None if f.iso_only else node,
            )
        )
    for sub in spec.subdirs if spec else []:
        node.subdirs.append(
            _place_tree(
                sub, sub.iso_name, sub.joliet_name, builder,
                explicit_pool,
            )
        )
    return node


def _visible(d: _PlacedDir, view: str) -> bool:
    if d.spec is None:  # root
        return True
    if view == "iso":
        return not d.joliet_only
    return not d.iso_only


def _view_children(d: _PlacedDir, view: str) -> List[_PlacedDir]:
    return [s for s in d.subdirs if _visible(s, view)]


def _flatten_view(root: _PlacedDir, view: str) -> List[_PlacedDir]:
    """Pre-order list of directories visible in one view, numbered 1..n."""

    out: List[_PlacedDir] = []
    counter = 1
    number_attr = "iso_pt_number" if view == "iso" else "jol_pt_number"

    def walk(d: _PlacedDir) -> None:
        nonlocal counter
        setattr(d, number_attr, counter)
        counter += 1
        out.append(d)
        for s in _view_children(d, view):
            walk(s)

    walk(root)
    return out


def _dir_records(
    d: _PlacedDir, view: str
) -> List[bytes]:
    if view == "iso":
        self_lba, parent_lba = d.lba, d.iso_parent_lba
    else:
        self_lba, parent_lba = d.jol_lba, d.joliet_parent_lba
    recs = [
        make_record(self_lba, d.size, 2, b"\x00", REC_DATE),
        make_record(parent_lba, d.size, 2, b"\x01", REC_DATE),
    ]
    name_attr = "iso_name" if view == "iso" else "joliet_name"
    for sub in _view_children(d, view):
        sub_lba = sub.lba if view == "iso" else sub.jol_lba
        recs.append(
            make_record(
                sub_lba, sub.size, 2, getattr(sub, name_attr), REC_DATE
            )
        )
    for f in d.files:
        if view == "iso" and f.spec.joliet_only:
            continue
        if view == "joliet" and f.spec.iso_only:
            continue
        name = f.spec.iso_name if view == "iso" else f.spec.joliet_name
        if not f.extents:
            # Empty file: a single record with zero length and no extent.
            recs.append(make_record(0, 0, 0, name, REC_DATE))
            continue
        n = len(f.extents)
        for idx, (lba, size) in enumerate(f.extents):
            flags = 0x80 if idx < n - 1 else 0
            recs.append(make_record(lba, size, flags, name, REC_DATE))
    return recs


def build_batch(
    base_sector: int,
    root_spec: DirSpec,
    explicit_pool: Optional[Dict[bytes, Tuple[int, int]]] = None,
) -> Tuple[BatchBuilder, _PlacedDir, int, int]:
    """Lay out one batch.  Returns (builder, root, start, end)."""

    explicit_pool = explicit_pool or {}
    builder = BatchBuilder(base_sector)
    # 16-sector empty system area, as on a real ISO 9660 disc.
    builder.allocate(16)
    # Reserve the descriptor region's position; contents come last.
    desc_lba = builder.allocate(3)  # PVD, SVD, terminator
    # Two path table variants, duplicated => 4 sectors per view (small trees).
    pt_iso_l = builder.allocate(1)
    pt_iso_l_dup = builder.allocate(1)
    pt_iso_m = builder.allocate(1)
    pt_iso_m_dup = builder.allocate(1)
    pt_jol_l = builder.allocate(1)
    pt_jol_l_dup = builder.allocate(1)
    pt_jol_m = builder.allocate(1)
    pt_jol_m_dup = builder.allocate(1)

    root = _place_tree(
        root_spec, b"\x00", b"\x00", builder, explicit_pool, is_root=True
    )
    iso_ordered = _flatten_view(root, "iso")
    jol_ordered = _flatten_view(root, "joliet")

    # Allocate one ISO and one Joliet extent per directory that the view
    # actually contains.
    for d in iso_ordered:
        d.lba = builder.allocate(1)
        d.size = SECTOR
    for d in jol_ordered:
        d.jol_lba = builder.allocate(1)
        d.size = SECTOR

    # Per-view parent LBAs (whole-disc numbers).
    for view, ordered, lba_attr, parent_attr in (
        ("iso", iso_ordered, "lba", "iso_parent_lba"),
        ("joliet", jol_ordered, "jol_lba", "joliet_parent_lba"),
    ):
        for idx, d in enumerate(ordered):
            if idx == 0:
                setattr(d, parent_attr, getattr(d, lba_attr))
            else:
                parent = next(
                    cand for cand in ordered if d in cand.subdirs
                )
                setattr(d, parent_attr, getattr(parent, lba_attr))

    # Build both directory streams with view-specific LBAs.
    for d in iso_ordered:
        stream = build_dir_sector_stream(_dir_records(d, "iso"))
        assert len(stream) == SECTOR, "ISO directory must fit one sector"
        builder.blobs[d.lba] = stream
    for d in jol_ordered:
        stream = build_dir_sector_stream(_dir_records(d, "joliet"))
        assert len(stream) == SECTOR, "Joliet directory must fit one sector"
        builder.blobs[d.jol_lba] = stream

    iso_pt_l = build_path_table(
        iso_ordered, "iso_name", "lba", "iso_pt_number", False
    )
    iso_pt_m = build_path_table(
        iso_ordered, "iso_name", "lba", "iso_pt_number", True
    )
    jol_pt_l = build_path_table(
        jol_ordered, "joliet_name", "jol_lba", "jol_pt_number", False
    )
    jol_pt_m = build_path_table(
        jol_ordered, "joliet_name", "jol_lba", "jol_pt_number", True
    )
    builder.blobs[pt_iso_l] = iso_pt_l
    builder.blobs[pt_iso_l_dup] = iso_pt_l
    builder.blobs[pt_iso_m] = iso_pt_m
    builder.blobs[pt_iso_m_dup] = iso_pt_m
    builder.blobs[pt_jol_l] = jol_pt_l
    builder.blobs[pt_jol_l_dup] = jol_pt_l
    builder.blobs[pt_jol_m] = jol_pt_m
    builder.blobs[pt_jol_m_dup] = jol_pt_m
    # Real, unpadded path table byte lengths (what the VD must advertise).
    iso_pt_size = _path_table_byte_size(iso_ordered, "iso_name")
    jol_pt_size = _path_table_byte_size(jol_ordered, "joliet_name")

    # Root records for the descriptors.
    iso_root_rec = make_record(root.lba, root.size, 2, b"\x00", REC_DATE)
    jol_root_rec = make_record(
        root.jol_lba, root.size, 2, b"\x00", REC_DATE
    )
    end_sector = builder.end()
    volume_sectors = end_sector - base_sector
    pvd = make_volume_descriptor(
        1, volume_sectors, iso_pt_size,
        pt_iso_l - base_sector, pt_iso_m - base_sector,
        pt_iso_l_dup - base_sector, pt_iso_m_dup - base_sector,
        iso_root_rec,
    )
    svd = make_volume_descriptor(
        2, volume_sectors, jol_pt_size,
        pt_jol_l - base_sector, pt_jol_m - base_sector,
        pt_jol_l_dup - base_sector, pt_jol_m_dup - base_sector,
        jol_root_rec,
    )
    # Descriptors store whole-disc LBAs in path table locations.
    pvd = bytearray(pvd)
    pvd[140:144] = pt_iso_l.to_bytes(4, "little")
    pvd[144:148] = pt_iso_l_dup.to_bytes(4, "little")
    pvd[148:152] = pt_iso_m.to_bytes(4, "big")
    pvd[152:156] = pt_iso_m_dup.to_bytes(4, "big")
    pvd[158:166] = both32(root.lba)
    svd = bytearray(svd)
    svd[140:144] = pt_jol_l.to_bytes(4, "little")
    svd[144:148] = pt_jol_l_dup.to_bytes(4, "little")
    svd[148:152] = pt_jol_m.to_bytes(4, "big")
    svd[152:156] = pt_jol_m_dup.to_bytes(4, "big")
    svd[158:166] = both32(root.jol_lba)
    builder.blobs[desc_lba] = bytes(pvd)
    builder.blobs[desc_lba + 1] = bytes(svd)
    builder.blobs[desc_lba + 2] = make_terminator()
    return builder, root, base_sector, end_sector


def write_image(path: str, total_sectors: int, builders: List[BatchBuilder]) -> None:
    # Sparse file: only written sectors consume real disk space.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    try:
        os.ftruncate(fd, total_sectors * SECTOR)
        for b in builders:
            for lba, blob in sorted(b.blobs.items()):
                os.pwrite(fd, blob, lba * SECTOR)
            for lba, blob in sorted(b.data_writes.items()):
                os.pwrite(fd, blob, lba * SECTOR)
        os.fsync(fd)
    finally:
        os.close(fd)
