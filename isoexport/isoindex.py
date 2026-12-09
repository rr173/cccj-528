"""Structural index for a single-session ISO 9660/Joliet image.

The workspace feature only ever rewrites file-data sectors and the fixed
``data_length`` fields of existing directory records.  Names, record lengths,
directory locations and extents therefore stay stable for the life of a
workspace.  This module builds the immutable structural map used to resolve
user paths and to locate the exact bytes that must be patched.

The parser is deliberately small and strict about the structures this
feature supports.  It does not interpret Rock Ridge/UDF; those extensions do
not change the fixed ISO 9660/Joliet record offsets used here.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from .core import ExportError
from .errors import BatchPathError

SECTOR_SIZE = 2048
VD_MAGIC = b"CD001"
VD_PRIMARY = 1
VD_SUPPLEMENTARY = 2
VD_TERMINATOR = 255
DIR_FLAG = 0x02
MULTI_EXTENT_FLAG = 0x80
DR_FIXED_SIZE = 33


class IndexError(ExportError):
    """The image cannot be indexed as a supported ISO 9660/Joliet disc."""


@dataclass(frozen=True)
class RecordRef:
    """One directory record occurrence in one of the two directory views."""

    view: str  # "iso" or "joliet"
    path: str  # Decoded absolute path in this view.
    raw_path_components: Tuple[bytes, ...]
    name: bytes
    dir_lba: int
    record_offset: int  # Offset inside the directory's logical byte stream.
    sector_lba: int  # Sector containing the start of this record.
    sector_offset: int  # Offset of the record start inside that sector.
    record_length: int
    lba: int  # File/directory extent location.
    size: int  # Data length carried by this record.
    flags: int
    is_dir: bool
    chain_length: int = 1
    multi_extent: bool = False

    @property
    def size_le_offset(self) -> int:
        """Offset of the little-endian data-length field inside its sector."""
        return self.sector_offset + 10

    @property
    def size_be_offset(self) -> int:
        """Offset of the big-endian data-length field inside its sector."""
        return self.sector_offset + 14


@dataclass
class FileGroup:
    """All directory records that completely share one data segment."""

    lba: int
    capacity_sectors: int
    refs: List[RecordRef] = field(default_factory=list)

    @property
    def current_size(self) -> int:
        return max((ref.size for ref in self.refs), default=0)


@dataclass
class Resolution:
    path: str
    refs: List[RecordRef]
    group: FileGroup


class SectorReader:
    """Minimal random-access sector reader interface."""

    def read_sector(self, lba: int) -> bytes:  # pragma: no cover - interface
        raise NotImplementedError

    def read_sectors(self, lba: int, count: int) -> bytes:
        return b"".join(self.read_sector(lba + i) for i in range(count))


class DiskSectorReader(SectorReader):
    """Read sectors directly from an image path with pread."""

    def __init__(self, image_path: str):
        self.image_path = os.path.abspath(image_path)
        self._fd = os.open(self.image_path, os.O_RDONLY)

    def read_sector(self, lba: int) -> bytes:
        if self._fd < 0:
            raise IndexError("扇区读取器已关闭")
        if lba < 0:
            raise IndexError("读取扇区失败：非法扇区号 %d" % lba)
        data = os.pread(self._fd, SECTOR_SIZE, lba * SECTOR_SIZE)
        if len(data) != SECTOR_SIZE:
            raise IndexError(
                "读取扇区 %d 失败：镜像被截断（读到 %d 字节）"
                % (lba, len(data))
            )
        return data

    def close(self) -> None:
        if self._fd >= 0:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = -1


class OverlaySectorReader(SectorReader):
    """Read sectors from an immutable-in-context sector overlay first."""

    def __init__(self, overlay: Dict[int, bytes], base: SectorReader):
        self._overlay = overlay
        self._base = base

    def read_sector(self, lba: int) -> bytes:
        sector = self._overlay.get(lba)
        if sector is not None:
            if len(sector) != SECTOR_SIZE:
                raise IndexError("内部错误：覆盖扇区 %d 长度异常" % lba)
            return sector
        return self._base.read_sector(lba)


def _both32_checked(buf: bytes, offset: int, where: str) -> int:
    le = int.from_bytes(buf[offset:offset + 4], "little")
    be = int.from_bytes(buf[offset + 4:offset + 8], "big")
    if le != be:
        raise IndexError(
            "%s：双端 32 位数值不一致（%d != %d）" % (where, le, be)
        )
    return le


def decode_iso_name(name: bytes) -> str:
    try:
        return name.decode("ascii")
    except UnicodeDecodeError:
        return name.decode("latin-1", errors="replace")


def decode_joliet_name(name: bytes) -> str:
    try:
        return name.decode("utf-16-be")
    except UnicodeDecodeError:
        return name.decode("utf-16-be", errors="replace")


def normalize_user_path(path: object) -> str:
    """Normalize an absolute user-supplied disc path."""

    if isinstance(path, bytes):
        try:
            text = path.decode("utf-8")
        except UnicodeDecodeError:
            text = path.decode("latin-1")
    elif isinstance(path, os.PathLike):
        text = os.fspath(path)
    elif isinstance(path, str):
        text = path
    else:
        raise BatchPathError("路径必须是字符串或字节串，收到 %r" % type(path))

    if not text.startswith("/"):
        raise BatchPathError("盘内路径必须以 / 开头：%r" % (path,))

    parts: List[str] = []
    for component in text.split("/"):
        if component == "" or component == ".":
            continue
        if component == "..":
            if not parts:
                raise BatchPathError("盘内路径不能越过根目录：%r" % (path,))
            parts.pop()
            continue
        parts.append(component)
    return "/" + "/".join(parts)


class ImageIndex:
    """Immutable path/extent index for one ISO image."""

    def __init__(
        self,
        image_sectors: int,
        records: List[RecordRef],
        groups: Dict[int, FileGroup],
        metadata_sectors: Optional[set] = None,
    ):
        self.image_sectors = image_sectors
        self.records = records
        self.groups = groups
        self.metadata_sectors = set(metadata_sectors or ())
        self._exact: Dict[str, List[RecordRef]] = {}
        self._fuzzy_iso: Dict[str, List[RecordRef]] = {}
        self._fuzzy_joliet: Dict[str, List[RecordRef]] = {}
        self._build_lookup()

    def _add_key(self, table: Dict[str, List[RecordRef]], key: str,
                 ref: RecordRef) -> None:
        table.setdefault(key, []).append(ref)

    def _build_lookup(self) -> None:
        for ref in self.records:
            self._add_key(self._exact, ref.path, ref)
            # Also accept the raw decoded path with its original separators.
            raw_path = "/" + "/".join(
                decode_iso_name(part) if ref.view == "iso"
                else decode_joliet_name(part)
                for part in ref.raw_path_components
            )
            self._add_key(self._exact, raw_path, ref)

            base_name = ref.raw_path_components[-1] if ref.raw_path_components else ref.name
            if ref.view == "iso":
                plain = decode_iso_name(base_name)
                versionless = _strip_iso_version(plain)
                self._add_key(self._fuzzy_iso, plain.casefold(), ref)
                self._add_key(self._fuzzy_iso, versionless.casefold(), ref)
                full_versionless = "/" + "/".join(
                    _strip_iso_version(decode_iso_name(part)).casefold()
                    for part in ref.raw_path_components
                )
                self._add_key(self._fuzzy_iso, full_versionless, ref)
                self._add_key(
                    self._fuzzy_iso, ref.path.casefold(), ref
                )
            else:
                plain = decode_joliet_name(base_name)
                # Some callers append the ISO-style ;1 version to a Joliet
                # path even though the stored Joliet identifier omits it.
                self._add_key(self._fuzzy_joliet, plain, ref)
                self._add_key(
                    self._fuzzy_joliet, _strip_iso_version(plain), ref
                )
                self._add_key(self._fuzzy_joliet, ref.path, ref)

    def resolve(self, path: object, view: Optional[str] = None) -> Resolution:
        normalized = normalize_user_path(path)
        if view is not None:
            if view not in ("iso", "joliet"):
                raise BatchPathError("view 只能是 'iso' 或 'joliet'：%r" % view)

        matches: List[RecordRef] = []
        seen_ids: set[int] = set()

        def add(refs: Iterable[RecordRef]) -> None:
            for ref in refs:
                if view is not None and ref.view != view:
                    continue
                if id(ref) not in seen_ids:
                    seen_ids.add(id(ref))
                    matches.append(ref)

        add(self._exact.get(normalized, []))

        if not matches:
            # Exact ISO byte-component matching is already represented by
            # ref.path for ASCII names; try UTF-8/UTF-16 component forms
            # directly in case a caller supplied a different normalization.
            add(self._match_encoded_components(normalized, view))

        if not matches:
            iso_key = normalized.casefold()
            add(self._fuzzy_iso.get(iso_key, []))
            # A path such as /DIR/FILE.TXT where the stored ISO name is
            # FILE.TXT;1: strip the caller's version suffix too.
            stripped = _strip_iso_version(normalized).casefold()
            add(self._fuzzy_iso.get(stripped, []))

            joliet_key = _strip_iso_version(normalized)
            add(self._fuzzy_joliet.get(joliet_key, []))
            add(self._fuzzy_joliet.get(normalized, []))

        if not matches:
            raise BatchPathError("盘内路径不存在：%s" % normalized)

        group_lbas = {ref.lba for ref in matches if not ref.is_dir}
        dir_matches = [ref for ref in matches if ref.is_dir]
        if dir_matches and not group_lbas:
            raise BatchPathError(
                "路径指向目录而非可修改的普通文件：%s" % normalized
            )
        if not group_lbas:
            raise BatchPathError("路径未指向普通文件：%s" % normalized)
        if len(group_lbas) > 1:
            raise BatchPathError(
                "路径 %s 同时匹配多个不同文件区段 %s；请使用更精确的路径"
                % (normalized, sorted(group_lbas))
            )

        group_lba = next(iter(group_lbas))
        group = self.groups.get(group_lba)
        if group is None:
            raise IndexError("内部错误：缺少文件区段分组 %d" % group_lba)
        file_matches = [ref for ref in matches if not ref.is_dir]
        return Resolution(path=normalized, refs=file_matches, group=group)

    def _match_encoded_components(
        self, normalized: str, view: Optional[str]
    ) -> List[RecordRef]:
        candidates: List[RecordRef] = []
        components = [c for c in normalized.split("/") if c]
        encoded_forms = []
        if view in (None, "iso"):
            encoded_forms.append(("iso", tuple(c.encode("utf-8") for c in components)))
        if view in (None, "joliet"):
            encoded_forms.append(
                ("joliet", tuple(c.encode("utf-16-be") for c in components))
            )
        for ref in self.records:
            if ref.is_dir:
                continue
            for wanted_view, encoded in encoded_forms:
                if ref.view != wanted_view:
                    continue
                if ref.raw_path_components == encoded:
                    candidates.append(ref)
        return candidates

    def validate_layout(self) -> None:
        """Check bounds and the stated non-overlap guarantee."""

        occupied: Dict[int, int] = {}  # sector lba -> owning group lba
        for group in self.groups.values():
            start = group.lba
            count = group.capacity_sectors
            if start < 0 or count <= 0:
                raise IndexError("文件区段 %d 的扇区数无效：%d" % (start, count))
            if start + count > self.image_sectors:
                raise IndexError(
                    "文件区段 %d..%d 超出镜像（共 %d 扇区）"
                    % (start, start + count, self.image_sectors)
                )
            for sector in range(start, start + count):
                if sector in self.metadata_sectors:
                    raise IndexError(
                        "文件区段 LBA %d 的扇区 %d 与卷描述符/路径表/目录元数据重叠"
                        % (start, sector)
                    )
                owner = occupied.get(sector)
                if owner is not None and owner != start:
                    raise IndexError(
                        "文件区段互不重叠约束被破坏：扇区 %d 同时属于 %d 和 %d"
                        % (sector, owner, start)
                    )
                occupied[sector] = start


def _strip_iso_version(path_or_name: str) -> str:
    """Remove a trailing ISO9660 ``;version`` suffix from a path/name."""

    if "/" in path_or_name:
        head, base = path_or_name.rsplit("/", 1)
        if ";" in base:
            base = base.split(";", 1)[0]
        return head + "/" + base
    if ";" in path_or_name:
        return path_or_name.split(";", 1)[0]
    return path_or_name


def build_index(reader: SectorReader, image_sectors: int) -> ImageIndex:
    """Parse both directory views and build an :class:`ImageIndex`."""

    descriptors = _parse_descriptors(reader, image_sectors)
    metadata_sectors: set = set()
    records: List[RecordRef] = []
    for view, vd_lba, vd_sector in descriptors:
        metadata_sectors.add(vd_lba)
        _collect_path_table_sectors(vd_sector, metadata_sectors)
        root_lba = _both32_checked(vd_sector, 158, "%s 根目录位置" % view)
        root_size = _both32_checked(vd_sector, 166, "%s 根目录大小" % view)
        if root_lba <= 0 or root_size <= 0:
            raise IndexError("%s 卷描述符中的根目录无效" % view)
        _parse_directory(
            reader=reader,
            view=view,
            dir_lba=root_lba,
            dir_size=root_size,
            path_parts=(),
            raw_path_parts=(),
            ancestry=set(),
            records=records,
            image_sectors=image_sectors,
            metadata_sectors=metadata_sectors,
        )

    groups: Dict[int, FileGroup] = {}
    for ref in records:
        if ref.is_dir:
            continue
        group = groups.get(ref.lba)
        if group is None:
            cap = max(1, (ref.size + SECTOR_SIZE - 1) // SECTOR_SIZE)
            group = FileGroup(lba=ref.lba, capacity_sectors=cap)
            groups[ref.lba] = group
        group.refs.append(ref)
        # All complete aliases share the same allocation.  Use the largest
        # observed rounded size as a conservative initial capacity.
        cap = max(1, (ref.size + SECTOR_SIZE - 1) // SECTOR_SIZE)
        group.capacity_sectors = max(group.capacity_sectors, cap)

    index = ImageIndex(image_sectors, records, groups, metadata_sectors)
    index.validate_layout()
    return index


def _collect_path_table_sectors(vd: bytes, metadata_sectors: set) -> None:
    try:
        pt_size = _both32_checked(vd, 132, "路径表大小")
    except IndexError:
        return
    if pt_size <= 0:
        return
    count = (pt_size + SECTOR_SIZE - 1) // SECTOR_SIZE
    # Little-endian location/duplicate at 140 and 144; big-endian at 148/152.
    for offset in (140, 144):
        lba = int.from_bytes(vd[offset:offset + 4], "little")
        if lba:
            metadata_sectors.update(range(lba, lba + count))
    for offset in (148, 152):
        lba = int.from_bytes(vd[offset:offset + 4], "big")
        if lba:
            metadata_sectors.update(range(lba, lba + count))


def _parse_descriptors(
    reader: SectorReader, image_sectors: int
) -> List[Tuple[str, int, bytes]]:
    first_lba: Optional[int] = None
    scan_end = min(image_sectors, 16 + 256)
    for lba in range(16, scan_end):
        sector = reader.read_sector(lba)
        if sector[1:6] == VD_MAGIC:
            first_lba = lba
            break
        if sector != b"\x00" * SECTOR_SIZE:
            raise IndexError(
                "卷描述符格式标识无效：扇区 %d（标识 %r）"
                % (lba, sector[1:6])
            )
    if first_lba is None:
        raise IndexError("未在扇区 16..%d 找到 ISO 9660 卷描述符" % scan_end)

    result: List[Tuple[str, bytes]] = []
    lba = first_lba
    seen_terminator = False
    while lba < image_sectors and lba < first_lba + 256:
        sector = reader.read_sector(lba)
        if sector[1:6] != VD_MAGIC or sector[6] != 1:
            raise IndexError(
                "卷描述符格式标识无效：扇区 %d（标识 %r，版本 %d）"
                % (lba, sector[1:6], sector[6])
            )
        vd_type = sector[0]
        if vd_type == VD_TERMINATOR:
            seen_terminator = True
            break
        if vd_type == VD_PRIMARY:
            result.append(("iso", lba, bytes(sector)))
        elif vd_type == VD_SUPPLEMENTARY:
            result.append(("joliet", lba, bytes(sector)))
        # Boot records and other descriptor types are irrelevant to file
        # extent updates and may coexist in a single-session image.
        lba += 1

    if not seen_terminator:
        raise IndexError("卷描述符集合缺少终止符")
    if not any(view == "iso" for view, _lba, _sector in result):
        raise IndexError("镜像缺少 ISO 9660 主卷描述符（PVD）")
    # Joliet is optional; the workspace still updates every ISO record and
    # any Joliet records that share the same extents.
    return result


def _iter_directory_records(
    reader: SectorReader, dir_lba: int, dir_size: int, view: str
) -> List[Tuple[int, bytes]]:
    sector_count = (dir_size + SECTOR_SIZE - 1) // SECTOR_SIZE
    if sector_count == 0:
        raise IndexError("%s 目录扇区 %d 的大小为 0" % (view, dir_lba))
    if dir_lba + sector_count > reader_image_sectors(reader):
        raise IndexError(
            "%s 目录 %d..%d 超出镜像末尾"
            % (view, dir_lba, dir_lba + sector_count)
        )
    blob = reader.read_sectors(dir_lba, sector_count)
    records: List[Tuple[int, bytes]] = []
    offset = 0
    while offset < dir_size:
        record_len = blob[offset]
        if record_len == 0:
            next_sector = (offset // SECTOR_SIZE + 1) * SECTOR_SIZE
            if next_sector > dir_size:
                break
            offset = next_sector
            continue
        if record_len < DR_FIXED_SIZE + 1:
            raise IndexError(
                "%s 目录扇区 %d 偏移 %d：记录长度 %d 过短"
                % (view, dir_lba, offset, record_len)
            )
        end = offset + record_len
        if end > dir_size:
            raise IndexError(
                "%s 目录扇区 %d 偏移 %d：记录超出目录范围"
                % (view, dir_lba, offset)
            )
        if offset // SECTOR_SIZE != (end - 1) // SECTOR_SIZE:
            raise IndexError(
                "%s 目录扇区 %d 偏移 %d：记录跨越扇区边界"
                % (view, dir_lba, offset)
            )
        records.append((offset, blob[offset:end]))
        offset = end
    return records


def reader_image_sectors(reader: SectorReader) -> int:
    # DiskSectorReader knows the path size; overlay readers wrap it.  The
    # parser passes image_sectors explicitly in normal use, and this helper
    # is only a defensive fallback.
    base = reader
    while isinstance(base, OverlaySectorReader):
        base = base._base  # type: ignore[attr-defined]
    path = getattr(base, "image_path", None)
    if path:
        return os.path.getsize(path) // SECTOR_SIZE
    return 1 << 62


def _parse_directory(
    reader: SectorReader,
    view: str,
    dir_lba: int,
    dir_size: int,
    path_parts: Tuple[str, ...],
    raw_path_parts: Tuple[bytes, ...],
    ancestry: set,
    records: List[RecordRef],
    image_sectors: int,
    metadata_sectors: set,
) -> None:
    if dir_lba in ancestry:
        raise IndexError("%s 目录扇区 %d 存在目录环" % (view, dir_lba))
    dir_sector_count = (dir_size + SECTOR_SIZE - 1) // SECTOR_SIZE
    if dir_lba + dir_sector_count > image_sectors:
        raise IndexError("%s 目录扇区 %d 超出镜像" % (view, dir_lba))
    metadata_sectors.update(range(dir_lba, dir_lba + dir_sector_count))

    raw_records = _iter_directory_records(
        reader, dir_lba, dir_size, view
    )
    if len(raw_records) < 2:
        raise IndexError("%s 目录扇区 %d 缺少 . / .. 记录" % (view, dir_lba))

    dot_offset, dot_raw = raw_records[0]
    dot_name_len = dot_raw[32]
    dot_name = dot_raw[33:33 + dot_name_len]
    dot_lba = _both32_checked(dot_raw, 2, "%s /. 记录" % view)
    dot_flags = dot_raw[25]
    if dot_name != b"\x00" or not (dot_flags & DIR_FLAG) or dot_lba != dir_lba:
        raise IndexError("%s 目录扇区 %d 的 . 记录无效" % (view, dir_lba))

    real = raw_records[2:]
    # Group consecutive records with the same identifier; ISO multi-extent
    # file chains are represented this way.
    groups: List[List[Tuple[int, bytes]]] = []
    for item in real:
        raw = item[1]
        name_len = raw[32]
        name = raw[33:33 + name_len]
        if groups:
            previous_raw = groups[-1][0][1]
            previous_len = previous_raw[32]
            previous_name = previous_raw[33:33 + previous_len]
            same_name = previous_name == name
        else:
            same_name = False
        if same_name:
            groups[-1].append(item)
        else:
            groups.append([item])

    next_ancestry = ancestry | {dir_lba}
    for chain in groups:
        first_offset, first_raw = chain[0]
        name_len = first_raw[32]
        name = first_raw[33:33 + name_len]
        if name in (b"\x00", b"\x01"):
            raise IndexError("%s 目录扇区 %d 出现重复的 . / .. 记录" % (view, dir_lba))

        flags = first_raw[25]
        is_dir = bool(flags & DIR_FLAG)
        chain_multi = len(chain) > 1 or any(
            raw[25] & MULTI_EXTENT_FLAG for _off, raw in chain
        )

        if is_dir:
            if len(chain) != 1 or chain_multi:
                raise IndexError("%s 目录 %r 不支持多区间目录" % (view, name))
            child_lba = _both32_checked(first_raw, 2, view + " 子目录位置")
            child_size = _both32_checked(first_raw, 10, view + " 子目录大小")
            child_display = (
                decode_iso_name(name) if view == "iso"
                else decode_joliet_name(name)
            )
            _parse_directory(
                reader=reader,
                view=view,
                dir_lba=child_lba,
                dir_size=child_size,
                path_parts=path_parts + (child_display,),
                raw_path_parts=raw_path_parts + (name,),
                ancestry=next_ancestry,
                records=records,
                image_sectors=image_sectors,
                metadata_sectors=metadata_sectors,
            )
            continue

        display_name = (
            decode_iso_name(name) if view == "iso"
            else decode_joliet_name(name)
        )
        full_path = "/" + "/".join(path_parts + (display_name,))
        raw_components = raw_path_parts + (name,)
        for chain_index, (offset, raw) in enumerate(chain):
            rec_lba = _both32_checked(raw, 2, "%s 记录位置" % view)
            rec_size = _both32_checked(raw, 10, "%s 记录长度" % view)
            rec_flags = raw[25]
            sector_lba = dir_lba + offset // SECTOR_SIZE
            sector_offset = offset % SECTOR_SIZE
            records.append(
                RecordRef(
                    view=view,
                    path=full_path,
                    raw_path_components=raw_components,
                    name=name,
                    dir_lba=dir_lba,
                    record_offset=offset,
                    sector_lba=sector_lba,
                    sector_offset=sector_offset,
                    record_length=raw[0],
                    lba=rec_lba,
                    size=rec_size,
                    flags=rec_flags,
                    is_dir=False,
                    chain_length=len(chain),
                    multi_extent=chain_multi,
                )
            )
