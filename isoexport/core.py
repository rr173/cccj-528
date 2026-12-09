"""Export one burn batch out of a multi-batch whole-disc image.

The whole-disc image is an ISO 9660 data disc (2048 bytes/sector) with a
primary volume descriptor (ISO 9660 directory) and a supplementary volume
descriptor (Joliet directory).  Batches were appended over time: directory
records of later batches may reference data sectors burned by earlier
batches, and every directory record stores the *whole-disc* sector number.

This module parses the metadata of the selected batch, validates it, and
writes a standalone ISO whose sector 0 is a normal ISO 9660 image carrying
both directory views.  The source image is only read, never modified.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

SECTOR_SIZE = 2048
VD_MAGIC = b"CD001"
VD_PRIMARY = 1
VD_SUPPLEMENTARY = 2
VD_TERMINATOR = 255

DIR_FLAG = 2
MULTI_EXTENT_FLAG = 0x80
# Directory record fixed part (before the file identifier) is 33 bytes.
DR_FIXED_SIZE = 33
# Minimum directory record length: fixed part + 1 byte identifier + 1 pad.
DR_MIN_LEN = DR_FIXED_SIZE + 2


class ExportError(Exception):
    """Raised for any invalid input or malformed batch.

    No output file is ever left behind when this exception is raised.
    """


@dataclass(frozen=True)
class Extent:
    """A contiguous run of source sectors used by file data."""

    lba: int
    sectors: int


@dataclass
class Record:
    """One directory record (one extent of a possibly multi-extent file)."""

    lba: int
    size: int
    flags: int
    file_id: bytes
    raw: bytes  # original record bytes, length == record_length
    is_dir: bool


@dataclass(eq=False)
class Node:
    """A node in one re-built directory view."""

    name: bytes  # file identifier as stored in this view's directory
    is_dir: bool
    records: List[Record] = field(default_factory=list)  # files: extent chain
    children: Dict[bytes, "Node"] = field(default_factory=dict)
    size: int = 0  # source directory size (directories only)
    src_lba: int = 0  # source directory extent (directories only)
    out_lba: int = 0  # output extent, assigned during layout
    parent: Optional["Node"] = None


@dataclass
class VolumeInfo:
    kind: int  # VD_PRIMARY or VD_SUPPLEMENTARY
    vd_lba: int
    body: bytearray  # full 2048-byte descriptor, used as an output template
    root_lba: int
    root_size: int
    path_table_l: List[Tuple[int, int]]  # (lba, size), little endian
    path_table_m: List[Tuple[int, int]]  # (lba, size), big endian


@dataclass
class ExportResult:
    output_path: str
    output_sectors: int
    output_bytes: int
    source_bytes_read: int


class _Source:
    """Read-only, byte-counting, sector-cached view of the whole image."""

    def __init__(self, fp, image_sectors: int):
        self.fp = fp
        self.image_sectors = image_sectors
        self.bytes_read = 0
        self._sector_cache: Dict[int, bytes] = {}
        # Bulk data copies must not pin up to tens of MiB in the cache.
        self.bypass_cache = False

    def read_sector(self, lba: int) -> bytes:
        if lba < 0 or lba >= self.image_sectors:
            raise ExportError(
                "读取失败：整盘镜像只有 %d 个扇区，请求读取扇区 %d"
                % (self.image_sectors, lba)
            )
        if not self.bypass_cache:
            cached = self._sector_cache.get(lba)
            if cached is not None:
                return cached
        self.fp.seek(lba * SECTOR_SIZE)
        data = self.fp.read(SECTOR_SIZE)
        self.bytes_read += len(data)
        if len(data) != SECTOR_SIZE:
            raise ExportError(
                "读取失败：扇区 %d 位于镜像末尾之后（镜像被截断）" % lba
            )
        if not self.bypass_cache:
            self._sector_cache[lba] = data
        return data

    def read_sectors(self, lba: int, count: int) -> bytes:
        return b"".join(self.read_sector(lba + i) for i in range(count))


# --------------------------------------------------------------------------
# Little/big endian helpers (ISO 9660 stores numbers in both-endian form).
# --------------------------------------------------------------------------

def _le16(b: bytes, off: int) -> int:
    return b[off] | (b[off + 1] << 8)


def _be16(b: bytes, off: int) -> int:
    return (b[off] << 8) | b[off + 1]


def _le32(b: bytes, off: int) -> int:
    return b[off] | (b[off + 1] << 8) | (b[off + 2] << 16) | (b[off + 3] << 24)


def _be32(b: bytes, off: int) -> int:
    return (b[off] << 24) | (b[off + 1] << 16) | (b[off + 2] << 8) | b[off + 3]


def _both16(b: bytes, off: int, where: str) -> int:
    le, be = _le16(b, off), _be16(b, off + 2)
    if le != be:
        raise ExportError("%s：双端 16 位数值不一致（%d != %d）" % (where, le, be))
    return le


def _both32(b: bytes, off: int, where: str) -> int:
    le, be = _le32(b, off), _be32(b, off + 4)
    if le != be:
        raise ExportError("%s：双端 32 位数值不一致（%d != %d）" % (where, le, be))
    return le


def _put_both16(buf: bytearray, off: int, value: int) -> None:
    buf[off] = value & 0xFF
    buf[off + 1] = (value >> 8) & 0xFF
    buf[off + 2] = (value >> 8) & 0xFF
    buf[off + 3] = value & 0xFF


def _put_both32(buf: bytearray, off: int, value: int) -> None:
    for i in range(4):
        buf[off + i] = (value >> (8 * i)) & 0xFF
        buf[off + 7 - i] = (value >> (8 * i)) & 0xFF


# --------------------------------------------------------------------------
# Volume descriptors
# --------------------------------------------------------------------------

def _parse_volume_descriptors(
    src: _Source, start: int, end: int
) -> Tuple[VolumeInfo, VolumeInfo, set]:
    primary: Optional[VolumeInfo] = None
    supplementary: Optional[VolumeInfo] = None
    descriptor_sectors: set = set()
    terminator_seen = False
    # The descriptor set begins after the 16-sector system area; scan a
    # small window in case the batch carries a different reserved size.
    lba = start + 16
    scan_limit = min(end, start + 16 + 64)
    while lba < scan_limit:
        sector = src.read_sector(lba)
        if sector[1:6] == VD_MAGIC:
            break
        if sector != b"\x00" * SECTOR_SIZE:
            raise ExportError(
                "卷描述符格式标识无效：扇区 %d（标识 %r）"
                % (lba, sector[1:6])
            )
        lba += 1
    else:
        raise ExportError(
            "目标批次（扇区 %d..%d）内未找到卷描述符" % (start, end)
        )

    while lba < end and not terminator_seen:
        sector = src.read_sector(lba)
        vd_type = sector[0]
        magic = sector[1:6]
        version = sector[6]
        if magic != VD_MAGIC or version != 1:
            raise ExportError(
                "卷描述符格式标识无效：扇区 %d（标识 %r，版本 %d）"
                % (lba, magic, version)
            )
        descriptor_sectors.add(lba)
        if vd_type == VD_TERMINATOR:
            terminator_seen = True
        elif vd_type in (VD_PRIMARY, VD_SUPPLEMENTARY):
            info = _parse_one_vd(sector, lba, vd_type, start, end)
            if vd_type == VD_PRIMARY:
                if primary is not None:
                    raise ExportError("扇区 %d：出现重复的主卷描述符" % lba)
                primary = info
            else:
                if supplementary is not None:
                    raise ExportError("扇区 %d：出现重复的补充卷描述符" % lba)
                supplementary = info
        else:
            raise ExportError(
                "扇区 %d：不支持的卷描述符类型 %d（引导/分区描述符不在范围内）"
                % (lba, vd_type)
            )
        lba += 1

    if not terminator_seen:
        raise ExportError(
            "目标批次（扇区 %d..%d）内未找到卷描述符终止符" % (start, end)
        )
    if primary is None:
        raise ExportError("目标批次缺少 ISO 9660 主卷描述符（PVD）")
    if supplementary is None:
        raise ExportError("目标批次缺少 Joliet 补充卷描述符（SVD）")
    return primary, supplementary, descriptor_sectors


def _parse_one_vd(
    sector: bytes, lba: int, kind: int, start: int, end: int
) -> VolumeInfo:
    where = "扇区 %d 卷描述符" % lba

    pt_size = _both32(sector, 132, where + " 路径表大小")
    if pt_size <= 0:
        raise ExportError("%s：路径表大小无效（%d）" % (where, pt_size))

    pt_l: List[Tuple[int, int]] = []
    pt_m: List[Tuple[int, int]] = []
    # 140/144: location of type L table and its optional duplicate (le32)
    for off in (140, 144):
        loc = _le32(sector, off)
        if loc:
            pt_l.append((loc, pt_size))
    # 148/152: location of type M table and its optional duplicate (be32)
    for off in (148, 152):
        loc = _be32(sector, off)
        if loc:
            pt_m.append((loc, pt_size))
    if not pt_l or not pt_m:
        raise ExportError("%s：缺少路径表位置" % where)

    for pt_lba, size in pt_l + pt_m:
        count = (size + SECTOR_SIZE - 1) // SECTOR_SIZE
        _check_extent_bounds(
            pt_lba, count, start, end,
            "%s 路径表（扇区 %d）" % (where, pt_lba),
            allow_before_batch=False,
        )

    # Root directory record is embedded at offset 156.
    root_lba = _both32(sector, 158, where + " 根目录")
    root_size = _both32(sector, 166, where + " 根目录")
    if root_size <= 0:
        raise ExportError("%s：根目录记录长度无效" % where)

    return VolumeInfo(
        kind=kind,
        vd_lba=lba,
        body=bytearray(sector),
        root_lba=root_lba,
        root_size=root_size,
        path_table_l=pt_l,
        path_table_m=pt_m,
    )


# --------------------------------------------------------------------------
# Directory parsing
# --------------------------------------------------------------------------

def _iter_raw_records(
    src: _Source, lba: int, dir_size: int, where: str
) -> List[bytes]:
    """Read every directory record of a directory extent."""

    sectors = (dir_size + SECTOR_SIZE - 1) // SECTOR_SIZE
    if sectors == 0:
        raise ExportError("%s：目录大小为 0" % where)
    blob = src.read_sectors(lba, sectors)
    records: List[bytes] = []
    offset = 0
    while offset < dir_size:
        rec_len = blob[offset]
        if rec_len == 0:
            # Zero padding runs to the end of the current sector.
            next_sector = (offset // SECTOR_SIZE + 1) * SECTOR_SIZE
            if next_sector > dir_size:
                # Padding in the directory's final sector: done.
                break
            offset = next_sector
            continue
        if rec_len < DR_FIXED_SIZE + 1:
            raise ExportError(
                "%s 偏移 %d：目录记录长度 %d 小于最小值 %d（目录记录截断）"
                % (where, offset, rec_len, DR_FIXED_SIZE + 1)
            )
        end_off = offset + rec_len
        if end_off > dir_size:
            raise ExportError(
                "%s 偏移 %d：目录记录超出目录范围（目录记录截断）"
                % (where, offset)
            )
        # A record may not straddle a sector boundary.
        if offset // SECTOR_SIZE != (end_off - 1) // SECTOR_SIZE:
            raise ExportError(
                "%s 偏移 %d：目录记录跨越扇区边界（目录记录截断）"
                % (where, offset)
            )
        records.append(blob[offset:end_off])
        offset = end_off
    return records


def _decode_record(raw: bytes, where: str) -> Record:
    lba = _both32(raw, 2, where)
    size = _both32(raw, 10, where)
    flags = raw[25]
    file_unit = raw[26]
    interleave = raw[27]
    if file_unit != 0 or interleave != 0:
        raise ExportError(
            "%s：交错文件（文件单元大小 %d、间隔 %d）不受支持"
            % (where, file_unit, interleave)
        )
    name_len = raw[32]
    if DR_FIXED_SIZE + name_len > raw[0]:
        raise ExportError("%s：文件标识超出记录长度（目录记录截断）" % where)
    file_id = raw[DR_FIXED_SIZE:DR_FIXED_SIZE + name_len]
    return Record(
        lba=lba,
        size=size,
        flags=flags,
        file_id=file_id,
        raw=bytes(raw),
        is_dir=bool(flags & DIR_FLAG),
    )


def _parse_directory(
    src: _Source,
    lba: int,
    dir_size: int,
    start: int,
    end: int,
    metadata_sectors: set,
    where: str,
    ancestry: set,
    dir_cache: Dict[int, Node],
) -> Node:
    """Parse a directory extent and build the tree reachable from it."""

    if lba in dir_cache:
        if lba in ancestry:
            raise ExportError(
                "%s：下级目录引用成环（扇区 %d 再次出现在祖先链上）"
                % (where, lba)
            )
        raise ExportError(
            "%s：目录扇区 %d 被多个父目录引用（目录必须构成树）" % (where, lba)
        )
    if lba in ancestry:
        raise ExportError(
            "%s：下级目录引用成环（扇区 %d 引用回祖先目录）" % (where, lba)
        )

    sectors = (dir_size + SECTOR_SIZE - 1) // SECTOR_SIZE
    _check_extent_bounds(
        lba, sectors, start, end, where + "（目录区）", allow_before_batch=True
    )
    # Directory regions are metadata: file data may not overlap them.
    metadata_sectors.update(range(lba, lba + sectors))

    raw_records = _iter_raw_records(src, lba, dir_size, where)
    if len(raw_records) < 2:
        raise ExportError("%s：目录缺少 . 与 .. 记录" % where)

    dot = _decode_record(raw_records[0], where + "/.")
    dotdot = _decode_record(raw_records[1], where + "/..")
    if dot.file_id != b"\x00" or dotdot.file_id != b"\x01":
        raise ExportError("%s：. 或 .. 记录的文件标识无效" % where)
    if not dot.is_dir or not dotdot.is_dir:
        raise ExportError("%s：. 或 .. 记录没有目录标志" % where)
    if dot.lba != lba:
        raise ExportError(
            "%s：. 记录指向扇区 %d，与目录自身扇区 %d 不一致"
            % (where, dot.lba, lba)
        )

    node = Node(name=b"", is_dir=True, size=dir_size, src_lba=lba)
    dir_cache[lba] = node
    next_ancestry = ancestry | {lba}

    chain: List[Record] = []
    chain_name: Optional[bytes] = None

    def flush() -> None:
        nonlocal chain, chain_name
        if not chain:
            return
        _finish_chain(
            chain, chain_name, chain[0].is_dir, src, start, end,
            metadata_sectors, where, next_ancestry, dir_cache, node,
        )
        chain = []
        chain_name = None

    for raw in raw_records[2:]:
        rec = _decode_record(raw, where)
        if chain_name is not None and rec.file_id != chain_name:
            flush()
        if not chain:
            chain_name = rec.file_id
        chain.append(rec)
    flush()
    return node


def _finish_chain(
    chain: List[Record],
    name: bytes,
    is_dir: bool,
    src: _Source,
    start: int,
    end: int,
    metadata_sectors: set,
    where: str,
    ancestry: set,
    dir_cache: Dict[int, Node],
    parent: Node,
) -> None:
    child_where = "%s/%s" % (where, _display_name(name))

    if is_dir:
        if len(chain) != 1:
            raise ExportError("%s：目录出现多区间记录" % child_where)
        rec = chain[0]
        if rec.flags & MULTI_EXTENT_FLAG:
            raise ExportError("%s：目录记录带多区间标志" % child_where)
        if name in (b"\x00", b"\x01"):
            raise ExportError("%s：出现额外的 . / .. 记录" % child_where)
        if name in parent.children:
            raise ExportError("%s：目录中存在重名条目" % child_where)
        child = _parse_directory(
            src, rec.lba, rec.size, start, end, metadata_sectors,
            child_where, ancestry, dir_cache,
        )
        child.name = name
        child.parent = parent
        parent.children[name] = child
        return

    # Plain file: validate the multi-extent chain flags.
    for idx, rec in enumerate(chain):
        last = idx == len(chain) - 1
        has_flag = bool(rec.flags & MULTI_EXTENT_FLAG)
        if has_flag == last:
            if has_flag:
                raise ExportError(
                    "%s：多区间文件的最后一条记录仍带多区间标志，记录链未结束"
                    % child_where
                )
            raise ExportError(
                "%s：多区间文件记录链在最后一条记录之前结束" % child_where
            )
    if name in parent.children:
        raise ExportError("%s：目录中存在重名条目" % child_where)

    file_node = Node(
        name=name, is_dir=False, records=list(chain), parent=parent
    )
    parent.children[name] = file_node

    total = 0
    for idx, rec in enumerate(chain):
        extent_sectors = (rec.size + SECTOR_SIZE - 1) // SECTOR_SIZE
        if extent_sectors == 0:
            # Empty file: no data sectors referenced at all.
            continue
        extent_where = "%s 第 %d 区间（扇区 %d）" % (
            child_where, idx + 1, rec.lba,
        )
        _check_extent_bounds(
            rec.lba, extent_sectors, start, end, extent_where,
            allow_before_batch=True,
        )
        # Overlap against metadata is checked in a dedicated post-pass,
        # once both views have registered all of their metadata sectors.
        total += rec.size
    file_node.size = total


def _check_file_metadata_overlap(
    roots: List[Node], metadata_sectors: set
) -> None:
    """Reject any file extent overlapping a VD/path-table/directory region.

    Runs after every directory of both views has been parsed, so the
    metadata sector set is complete and cannot be bypassed by ordering
    (a file in the earlier-parsed view pointing at a later view's sector).
    """

    stack = list(roots)
    while stack:
        node = stack.pop()
        if node.is_dir:
            stack.extend(node.children.values())
            continue
        path = _node_path(node)
        for idx, rec in enumerate(node.records):
            extent_sectors = (rec.size + SECTOR_SIZE - 1) // SECTOR_SIZE
            if extent_sectors == 0:
                continue
            overlap = sorted(
                s for s in range(rec.lba, rec.lba + extent_sectors)
                if s in metadata_sectors
            )
            if overlap:
                raise ExportError(
                    "%s 第 %d 区间：文件数据与批次元数据区域重叠（扇区 %s）"
                    % (path, idx + 1, _sector_list(overlap))
                )


def _node_path(node: Node) -> str:
    """Best-effort path label for error messages."""
    parts: List[str] = []
    cur: Optional[Node] = node
    while cur is not None and cur.name != b"":
        parts.append(_display_name(cur.name))
        cur = cur.parent
    return "/" + "/".join(reversed(parts)) if parts else "/"


def _check_extent_bounds(
    lba: int,
    sectors: int,
    start: int,
    end: int,
    where: str,
    allow_before_batch: bool,
) -> None:
    if lba < 0 or sectors < 0 or lba + sectors > end:
        raise ExportError(
            "%s：引用扇区 %d..%d 超出镜像/目标批末尾（有效范围 0..%d）"
            % (where, lba, lba + sectors, end)
        )
    if not allow_before_batch and lba < start:
        raise ExportError(
            "%s：引用扇区 %d 落在目标批起点 %d 之前" % (where, lba, start)
        )


def _sector_list(sectors: List[int], limit: int = 8) -> str:
    if len(sectors) <= limit:
        return ", ".join(str(s) for s in sectors)
    return ", ".join(str(s) for s in sectors[:limit]) + " ..."


def _display_name(name: bytes) -> str:
    try:
        return name.decode("utf-16-be")
    except UnicodeDecodeError:
        return name.decode("latin-1", errors="replace")


# --------------------------------------------------------------------------
# Output image planning and generation
# --------------------------------------------------------------------------

def _walk_dirs(node: Node, out: List[Node]) -> None:
    out.append(node)
    for child in node.children.values():
        if child.is_dir:
            _walk_dirs(child, out)


def _collect_extents(
    iso_root: Node, joliet_root: Node
) -> List[Extent]:
    """Distinct data extents, deduplicated by whole-disc byte position."""

    seen: set = set()
    ordered: List[Extent] = []
    for root in (iso_root, joliet_root):
        stack = [root]
        while stack:
            node = stack.pop()
            if node.is_dir:
                stack.extend(node.children.values())
                continue
            for rec in node.records:
                sec = (rec.size + SECTOR_SIZE - 1) // SECTOR_SIZE
                if sec == 0:
                    continue
                key = (rec.lba, sec)
                if key not in seen:
                    seen.add(key)
                    ordered.append(Extent(rec.lba, sec))
    return ordered


def _build_path_table(dirs: List[Node], big_endian: bool) -> bytes:
    table = bytearray()
    counter = 1
    byteorder = "big" if big_endian else "little"

    def emit(node: Node, parent_number: int) -> int:
        # ECMA-119 path table records have no explicit directory number:
        # the number is the 1-based position of the record in the table.
        nonlocal counter
        number = counter
        counter += 1
        ident = b"\x01" if node is dirs[0] else node.name
        rec = bytearray()
        rec.append(len(ident))
        rec.append(0)  # extended attribute record length
        rec += node.out_lba.to_bytes(4, byteorder)
        rec += parent_number.to_bytes(2, byteorder)
        rec += ident
        if len(ident) % 2 == 1:
            rec.append(0)  # padding to even boundary
        table.extend(rec)
        for child in node.children.values():
            if child.is_dir:
                emit(child, number)
        return number

    emit(dirs[0], 1)
    return bytes(table)


def _sector_pad(table: bytes) -> bytes:
    remainder = len(table) % SECTOR_SIZE
    if remainder:
        return table + b"\x00" * (SECTOR_SIZE - remainder)
    return table


def _rewrite_record(raw: bytes, new_lba: int, new_size: int) -> bytearray:
    out = bytearray(raw)
    _put_both32(out, 2, new_lba)   # extent location
    _put_both32(out, 10, new_size)  # data length
    _put_both16(out, 28, 1)         # volume sequence number
    return out


def _build_all_directories(
    dirs: List[Node], extent_map: Dict[Extent, int], src: _Source
) -> List[bytes]:
    blobs: List[bytes] = []
    parent_lba: Dict[Node, int] = {dirs[0]: dirs[0].out_lba}
    for node in dirs:
        raw_records = _iter_raw_records(
            src, node.src_lba, node.size, "重排目录"
        )
        parent = parent_lba.get(node, dirs[0].out_lba)
        blobs.append(
            _build_directory(node, parent, raw_records, extent_map)
        )
        for child in node.children.values():
            if child.is_dir:
                parent_lba[child] = node.out_lba
    return blobs


def _build_directory(
    node: Node,
    parent_out_lba: int,
    raw_records: List[bytes],
    extent_map: Dict[Extent, int],
) -> bytes:
    sectors = (node.size + SECTOR_SIZE - 1) // SECTOR_SIZE
    buf = bytearray(sectors * SECTOR_SIZE)
    offset = 0

    def put(rec: bytearray) -> None:
        nonlocal offset
        if offset + len(rec) > len(buf):
            raise ExportError("内部错误：重排后的目录超出分配扇区")
        buf[offset:offset + len(rec)] = rec
        offset += len(rec)

    dot = _decode_record(raw_records[0], "重排目录 /.")
    dotdot = _decode_record(raw_records[1], "重排目录 /..")
    put(_rewrite_record(dot.raw, node.out_lba, node.size))
    put(_rewrite_record(dotdot.raw, parent_out_lba, node.size))

    i = 2
    while i < len(raw_records):
        first = _decode_record(raw_records[i], "重排目录")
        j = i + 1
        while j < len(raw_records):
            nxt = _decode_record(raw_records[j], "重排目录")
            if nxt.file_id != first.file_id:
                break
            j += 1
        group = raw_records[i:j]
        child = node.children[first.file_id]
        if child.is_dir:
            (single,) = group
            put(_rewrite_record(single, child.out_lba, child.size))
        else:
            for raw_rec, file_rec in zip(group, child.records):
                sec = (file_rec.size + SECTOR_SIZE - 1) // SECTOR_SIZE
                # Empty files have no extent; convention is location 0.
                new_lba = (
                    0 if sec == 0 else extent_map[Extent(file_rec.lba, sec)]
                )
                put(_rewrite_record(raw_rec, new_lba, file_rec.size))
        i = j
    return bytes(buf)


def _build_volume_descriptor(
    template: bytearray,
    total_sectors: int,
    pt_l_lba: int,
    pt_m_lba: int,
    pt_size: int,
    root_lba: int,
    root_size: int,
) -> bytes:
    out = bytearray(template)
    _put_both32(out, 80, total_sectors)   # volume space size
    _put_both16(out, 120, 1)              # volume set size
    _put_both16(out, 124, 1)              # volume sequence number
    _put_both16(out, 128, SECTOR_SIZE)    # logical block size
    _put_both32(out, 132, pt_size)        # path table size
    # Path table locations.
    pt_sectors = (pt_size + SECTOR_SIZE - 1) // SECTOR_SIZE
    out[140:144] = pt_l_lba.to_bytes(4, "little")
    out[144:148] = (pt_l_lba + pt_sectors).to_bytes(4, "little")
    out[148:152] = pt_m_lba.to_bytes(4, "big")
    out[152:156] = (pt_m_lba + pt_sectors).to_bytes(4, "big")
    # Root directory record (embedded at 156).
    _put_both32(out, 156 + 2, root_lba)
    _put_both32(out, 156 + 10, root_size)
    _put_both16(out, 156 + 28, 1)
    return bytes(out)


def _finalize_layout(
    iso_dirs: List[Node],
    joliet_dirs: List[Node],
    ordered_extents: List[Extent],
    iso_pt_sectors: int,
    joliet_pt_sectors: int,
) -> Tuple[int, int, int, int, int, int, int, Dict[Extent, int], int]:
    cursor = 16  # system area
    pvd_lba = cursor
    cursor += 1
    svd_lba = cursor
    cursor += 1
    term_lba = cursor
    cursor += 1

    iso_pt_l_lba = cursor
    cursor += iso_pt_sectors * 2  # table + optional duplicate
    iso_pt_m_lba = cursor
    cursor += iso_pt_sectors * 2
    joliet_pt_l_lba = cursor
    cursor += joliet_pt_sectors * 2
    joliet_pt_m_lba = cursor
    cursor += joliet_pt_sectors * 2

    for node in iso_dirs:
        node.out_lba = cursor
        cursor += (node.size + SECTOR_SIZE - 1) // SECTOR_SIZE
    for node in joliet_dirs:
        node.out_lba = cursor
        cursor += (node.size + SECTOR_SIZE - 1) // SECTOR_SIZE

    extent_map: Dict[Extent, int] = {}
    for ext in ordered_extents:
        extent_map[ext] = cursor
        cursor += ext.sectors
    return (
        pvd_lba, svd_lba, term_lba,
        iso_pt_l_lba, iso_pt_m_lba,
        joliet_pt_l_lba, joliet_pt_m_lba,
        extent_map, cursor,
    )


# --------------------------------------------------------------------------
# Public entry point
# --------------------------------------------------------------------------

def export_batch(
    image_path: str,
    start_sector: int,
    end_sector: int,
    output_path: str,
) -> ExportResult:
    """Export one burn batch as a standalone ISO 9660/Joliet image.

    Parameters
    ----------
    image_path:
        Path of the whole-disc image.  Its content is fixed and only read.
    start_sector, end_sector:
        Target batch extent on the whole disc: start inclusive, end
        exclusive, in 2048-byte sectors.
    output_path:
        Path that does not exist yet; the new ISO is created exclusively.
    """

    if not isinstance(start_sector, int) or not isinstance(end_sector, int):
        raise ExportError("起止扇区必须是整数")
    if isinstance(start_sector, bool) or isinstance(end_sector, bool):
        raise ExportError("起止扇区必须是整数")
    if start_sector < 0 or end_sector <= start_sector:
        raise ExportError(
            "批次范围无效：start=%d end=%d（要求 0 <= start < end）"
            % (start_sector, end_sector)
        )
    if not isinstance(output_path, str) or not output_path:
        raise ExportError("输出路径无效")
    if os.path.exists(output_path):
        raise ExportError("输出路径已存在，拒绝覆盖：%s" % output_path)

    try:
        image_size = os.path.getsize(image_path)
    except OSError as exc:
        raise ExportError("无法打开源镜像：%s" % exc) from exc
    if image_size % SECTOR_SIZE != 0:
        raise ExportError(
            "镜像大小 %d 不是 %d 字节的整数倍" % (image_size, SECTOR_SIZE)
        )
    image_sectors = image_size // SECTOR_SIZE
    if end_sector > image_sectors:
        raise ExportError(
            "目标批终点 %d 超出镜像末尾（共 %d 个扇区）"
            % (end_sector, image_sectors)
        )

    try:
        fp = open(image_path, "rb")
    except OSError as exc:
        raise ExportError("无法打开源镜像：%s" % exc) from exc
    out_fp = None
    try:
        src = _Source(fp, image_sectors)

        pvd_info, svd_info, vd_sectors = _parse_volume_descriptors(
            src, start_sector, end_sector
        )

        metadata_sectors = set(vd_sectors)
        for info in (pvd_info, svd_info):
            for pt_lba, size in (
                info.path_table_l + info.path_table_m
            ):
                count = (size + SECTOR_SIZE - 1) // SECTOR_SIZE
                metadata_sectors.update(range(pt_lba, pt_lba + count))
                # Read every path table once: both charges its bytes to the
                # metered budget and proves the extent exists in the image.
                src.read_sectors(pt_lba, count)

        # The two views get independent directory caches.
        iso_root = _parse_directory(
            src, pvd_info.root_lba, pvd_info.root_size,
            start_sector, end_sector, metadata_sectors,
            "ISO 9660 视图根目录", set(), {},
        )
        joliet_root = _parse_directory(
            src, svd_info.root_lba, svd_info.root_size,
            start_sector, end_sector, metadata_sectors,
            "Joliet 视图根目录", set(), {},
        )
        # Now that all VD/path-table/directory sectors of both views are
        # registered, enforce the data/metadata non-overlap rule globally.
        _check_file_metadata_overlap(
            [iso_root, joliet_root], metadata_sectors
        )

        iso_dirs: List[Node] = []
        joliet_dirs: List[Node] = []
        _walk_dirs(iso_root, iso_dirs)
        _walk_dirs(joliet_root, joliet_dirs)
        ordered_extents = _collect_extents(iso_root, joliet_root)

        # Build the path tables; layout only needs their sector counts,
        # while the descriptors must carry the exact unpadded byte sizes.
        iso_pt_l = _build_path_table(iso_dirs, big_endian=False)
        iso_pt_m = _build_path_table(iso_dirs, big_endian=True)
        joliet_pt_l = _build_path_table(joliet_dirs, big_endian=False)
        joliet_pt_m = _build_path_table(joliet_dirs, big_endian=True)
        iso_pt_size = len(iso_pt_l)
        joliet_pt_size = len(joliet_pt_l)

        (_pvd_lba, _svd_lba, _term_lba,
         iso_pt_l_lba, iso_pt_m_lba,
         joliet_pt_l_lba, joliet_pt_m_lba,
         extent_map, total_sectors) = _finalize_layout(
            iso_dirs, joliet_dirs, ordered_extents,
            (iso_pt_size + SECTOR_SIZE - 1) // SECTOR_SIZE,
            (joliet_pt_size + SECTOR_SIZE - 1) // SECTOR_SIZE,
        )

        # out_lba values changed in finalize: regenerate the tables and the
        # VDs so every embedded location matches the real layout.
        iso_pt_l = _sector_pad(_build_path_table(iso_dirs, big_endian=False))
        iso_pt_m = _sector_pad(_build_path_table(iso_dirs, big_endian=True))
        joliet_pt_l = _sector_pad(
            _build_path_table(joliet_dirs, big_endian=False)
        )
        joliet_pt_m = _sector_pad(
            _build_path_table(joliet_dirs, big_endian=True)
        )

        # These reads only touch cached metadata sectors.
        iso_dir_blobs = _build_all_directories(iso_dirs, extent_map, src)
        joliet_dir_blobs = _build_all_directories(joliet_dirs, extent_map, src)

        pvd_sector = _build_volume_descriptor(
            pvd_info.body, total_sectors,
            iso_pt_l_lba, iso_pt_m_lba, iso_pt_size,
            iso_root.out_lba, iso_root.size,
        )
        svd_sector = _build_volume_descriptor(
            svd_info.body, total_sectors,
            joliet_pt_l_lba, joliet_pt_m_lba, joliet_pt_size,
            joliet_root.out_lba, joliet_root.size,
        )
        terminator = bytearray(SECTOR_SIZE)
        terminator[0] = VD_TERMINATOR
        terminator[1:6] = VD_MAGIC
        terminator[6] = 1

        # All validation has succeeded; create the output file exclusively.
        out_fp = open(output_path, "xb")
        zero = b"\x00" * SECTOR_SIZE

        for _ in range(16):
            out_fp.write(zero)
        out_fp.write(pvd_sector)
        out_fp.write(svd_sector)
        out_fp.write(bytes(terminator))
        out_fp.write(iso_pt_l)
        out_fp.write(iso_pt_l)
        out_fp.write(iso_pt_m)
        out_fp.write(iso_pt_m)
        out_fp.write(joliet_pt_l)
        out_fp.write(joliet_pt_l)
        out_fp.write(joliet_pt_m)
        out_fp.write(joliet_pt_m)
        for blob in iso_dir_blobs:
            out_fp.write(blob)
        for blob in joliet_dir_blobs:
            out_fp.write(blob)

        # One copy of each distinct source extent, read once, uncached.
        src.bypass_cache = True
        try:
            for ext in ordered_extents:
                for i in range(ext.sectors):
                    out_fp.write(src.read_sector(ext.lba + i))
        finally:
            src.bypass_cache = False

        out_fp.flush()
        os.fsync(out_fp.fileno())
        out_fp.close()
        out_fp = None

        actual = os.path.getsize(output_path)
        if actual != total_sectors * SECTOR_SIZE:
            raise ExportError(
                "内部错误：输出大小 %d 与布局 %d 不一致"
                % (actual, total_sectors * SECTOR_SIZE)
            )
        return ExportResult(
            output_path=output_path,
            output_sectors=total_sectors,
            output_bytes=actual,
            source_bytes_read=src.bytes_read,
        )
    except ExportError:
        if out_fp is not None:
            out_fp.close()
            _safe_unlink(output_path)
        raise
    except OSError as exc:
        if out_fp is not None:
            out_fp.close()
            _safe_unlink(output_path)
        raise ExportError("镜像读写失败：%s" % exc) from exc
    finally:
        fp.close()


def _safe_unlink(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass
