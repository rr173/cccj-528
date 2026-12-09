"""Transactional batch commits, immutable snapshots and space-efficient merge.

A workspace keeps the original ISO geometry fixed.  A confirmed batch is an
append-only, checksummed set of complete 2048-byte sector images:

* file-data sectors are rewritten in the delta store (never in the original
  image until a merge);
* directory sectors are rewritten with the new file ``data_length`` in every
  record that shares the requested extent.

Snapshots pin one committed sequence.  Their sector reader layers the batch
sectors up to that sequence over the epoch base preserved by merge anchors,
so an old snapshot remains readable even after later merges overwrite the
original path in place.

Merging applies all confirmed sector images to the original image with a
rollback anchor and a durable state transition.  The changed working set in
the target workload is only a few MiB; the unchanged 1 GiB of file data is
never copied.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import threading
import time
import weakref
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, Iterator, List, Mapping, Optional, Tuple

from .errors import (
    BatchValidationError,
    RecoveryError,
    SnapshotClosedError,
    WorkspaceError,
)
from .isoindex import (
    SECTOR_SIZE,
    DiskSectorReader,
    ImageIndex,
    OverlaySectorReader,
    RecordRef,
    SectorReader,
    build_index,
    normalize_user_path,
)

WORKSPACE_FORMAT = "isoexport-batch-workspace/1"
STATE_FILE = "state.json"
BATCHES_DIR = "batches"
MERGES_DIR = "merges"
EPOCHS_DIR = "epochs"
LOCK_FILE = "lock"
COMMITTED_MARKER = "COMMITTED"


@dataclass(frozen=True)
class CommitRequest:
    """One path/new-content pair in a batch."""

    path: Any
    content: bytes
    view: Optional[str] = None


@dataclass(frozen=True)
class CommitResult:
    seq: int
    batch_id: str
    paths: Tuple[str, ...]
    lengths: Tuple[int, ...]
    sector_count: int
    payload_bytes: int
    state_dir: str


@dataclass(frozen=True)
class MergeResult:
    seq: int
    epoch: int
    merged_seq: int
    sectors_written: int
    anchor_bytes: int
    garbage_batches_removed: int = 0
    garbage_anchors_removed: int = 0


@dataclass
class BatchRecord:
    seq: int
    batch_id: str
    directory: str
    meta: Dict[str, Any]
    sector_lbas: List[int]
    patches: Dict[int, bytes] = field(default_factory=dict)


_PATH_LOCKS_GUARD = threading.Lock()
_PATH_LOCKS: Dict[str, threading.RLock] = {}

# Process-wide snapshot registry keyed by canonical image path.  This lets a
# merge in one Workspace instance preserve history needed by snapshots created
# through another instance on the same image (the specification allows two
# snapshots from one process to coexist with operations).
_SNAPSHOT_REGISTRY_GUARD = threading.Lock()
_ACTIVE_SNAPSHOTS: Dict[str, "weakref.WeakSet[Snapshot]"] = {}


def _path_lock(key: str) -> threading.RLock:
    with _PATH_LOCKS_GUARD:
        lock = _PATH_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _PATH_LOCKS[key] = lock
        return lock


def _register_snapshot(snapshot: "Snapshot") -> None:
    key = os.path.realpath(snapshot.image_path)
    with _SNAPSHOT_REGISTRY_GUARD:
        registry = _ACTIVE_SNAPSHOTS.get(key)
        if registry is None:
            registry = weakref.WeakSet()
            _ACTIVE_SNAPSHOTS[key] = registry
        registry.add(snapshot)


def _unregister_snapshot(snapshot: "Snapshot") -> None:
    key = os.path.realpath(snapshot.image_path)
    with _SNAPSHOT_REGISTRY_GUARD:
        registry = _ACTIVE_SNAPSHOTS.get(key)
        if registry is not None:
            registry.discard(snapshot)


def _has_active_snapshots(image_path: str) -> bool:
    key = os.path.realpath(image_path)
    with _SNAPSHOT_REGISTRY_GUARD:
        registry = _ACTIVE_SNAPSHOTS.get(key)
        return registry is not None and len(registry) > 0


def _fsync_directory(path: str) -> None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    except OSError:
        return
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _atomic_write_bytes(path: str, data: bytes) -> None:
    directory = os.path.dirname(path) or "."
    tmp_path = path + ".tmp"
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        view = memoryview(data)
        written = 0
        while written < len(data):
            count = os.write(fd, view[written:])
            if count <= 0:
                raise OSError("short write to %s" % tmp_path)
            written += count
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp_path, path)
    _fsync_directory(directory)


def _atomic_write_json(path: str, value: Any) -> None:
    text = json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True)
    _atomic_write_bytes(path, text.encode("utf-8"))


def _pwrite_all(fd: int, data: bytes, offset: int) -> None:
    view = memoryview(data)
    written = 0
    while written < len(data):
        count = os.pwrite(fd, view[written:], offset + written)
        if count <= 0:
            raise OSError("short pwrite at offset %d" % (offset + written))
        written += count


def _put_both32(buf: bytearray, offset: int, value: int) -> None:
    for i in range(4):
        buf[offset + i] = (value >> (8 * i)) & 0xFF
        buf[offset + 7 - i] = (value >> (8 * i)) & 0xFF


def _record_data_size(ref: RecordRef, reader: SectorReader) -> int:
    sector = reader.read_sector(ref.sector_lba)
    le = int.from_bytes(
        sector[ref.size_le_offset:ref.size_le_offset + 4], "little"
    )
    be = int.from_bytes(
        sector[ref.size_be_offset:ref.size_be_offset + 4], "big"
    )
    if le != be:
        raise WorkspaceError(
            "路径 %s 的目录记录双端长度不一致（%d != %d）" % (ref.path, le, be)
        )
    return le


def read_extent_range(
    reader: SectorReader, lba: int, start: int, end: int
) -> bytes:
    """Read ``[start, end)`` byte offsets from a contiguous extent."""

    if end < start or start < 0:
        raise ValueError("invalid extent range %d..%d" % (start, end))
    if end == start:
        return b""
    first_sector = start // SECTOR_SIZE
    last_sector = (end - 1) // SECTOR_SIZE
    out = bytearray()
    for sector_index in range(first_sector, last_sector + 1):
        sector = reader.read_sector(lba + sector_index)
        sector_start = sector_index * SECTOR_SIZE
        lo = max(start, sector_start) - sector_start
        hi = min(end, sector_start + SECTOR_SIZE) - sector_start
        out.extend(sector[lo:hi])
    return bytes(out)


def read_file_ref(ref: RecordRef, reader: SectorReader) -> bytes:
    size = _record_data_size(ref, reader)
    if size == 0:
        return b""
    return read_extent_range(reader, ref.lba, 0, size)


class FileStream:
    """A small binary file-like view of one versioned ISO file."""

    def __init__(self, ref: RecordRef, reader: SectorReader):
        self._ref = ref
        self._reader = reader
        self._length = _record_data_size(ref, reader)
        self._position = 0
        self.mode = "rb"
        self.closed = False

    def readable(self) -> bool:
        return not self.closed

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._position

    def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
        if self.closed:
            raise ValueError("file stream is closed")
        if whence == os.SEEK_SET:
            position = offset
        elif whence == os.SEEK_CUR:
            position = self._position + offset
        elif whence == os.SEEK_END:
            position = self._length + offset
        else:
            raise ValueError("invalid whence %r" % whence)
        if position < 0:
            raise ValueError("negative seek position")
        self._position = position
        return position

    def read(self, size: Optional[int] = -1) -> bytes:
        if self.closed:
            raise ValueError("file stream is closed")
        if size is None or size < 0:
            wanted = self._length - self._position
        else:
            wanted = min(size, self._length - self._position)
        if wanted <= 0:
            return b""
        end = self._position + wanted
        data = read_extent_range(
            self._reader, self._ref.lba, self._position, end
        )
        self._position = end
        return data

    def close(self) -> None:
        self.closed = True

    def __enter__(self) -> "FileStream":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


class ISOViewFile:
    """Random-access file-like object presenting one complete ISO version."""

    def __init__(self, reader: SectorReader, image_sectors: int):
        self._reader = reader
        self._length = image_sectors * SECTOR_SIZE
        self._position = 0
        self.mode = "rb"
        self.closed = False

    @property
    def name(self) -> str:
        return "<isoexport-snapshot>"

    def readable(self) -> bool:
        return not self.closed

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._position

    def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
        if self.closed:
            raise ValueError("ISO view is closed")
        if whence == os.SEEK_SET:
            position = offset
        elif whence == os.SEEK_CUR:
            position = self._position + offset
        elif whence == os.SEEK_END:
            position = self._length + offset
        else:
            raise ValueError("invalid whence %r" % whence)
        if position < 0:
            raise ValueError("negative seek position")
        self._position = position
        return position

    def read(self, size: Optional[int] = -1) -> bytes:
        if self.closed:
            raise ValueError("ISO view is closed")
        if size is None or size < 0:
            wanted = self._length - self._position
        else:
            wanted = min(size, self._length - self._position)
        if wanted <= 0:
            return b""
        end = self._position + wanted
        data = self._read_absolute(self._position, end)
        self._position = end
        return data

    def _read_absolute(self, start: int, end: int) -> bytes:
        first = start // SECTOR_SIZE
        last = (end - 1) // SECTOR_SIZE
        out = bytearray()
        for lba in range(first, last + 1):
            sector = self._reader.read_sector(lba)
            sector_start = lba * SECTOR_SIZE
            lo = max(start, sector_start) - sector_start
            hi = min(end, sector_start + SECTOR_SIZE) - sector_start
            out.extend(sector[lo:hi])
        return bytes(out)

    def close(self) -> None:
        self.closed = True

    def __enter__(self) -> "ISOViewFile":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


class EpochBaselineReader(SectorReader):
    """Read an epoch base, using merge anchors for overwritten sectors."""

    def __init__(self, image_path: str, state_dir: str, epoch: int):
        self.image_path = os.path.abspath(image_path)
        self.state_dir = state_dir
        self.epoch = epoch
        self._image_fd = os.open(self.image_path, os.O_RDONLY)
        self._anchor_dir = os.path.join(
            state_dir, EPOCHS_DIR, "epoch-%03d" % epoch, "anchors"
        )
        self._maps: List[Dict[int, Tuple[str, int]]] = []
        self._anchor_fds: Dict[str, int] = {}
        self._directory_mtime: Optional[int] = None
        self._read_lock = threading.RLock()
        self._closed = False
        self._reload_anchors()

    def _reload_anchors(self) -> None:
        try:
            stat_result = os.stat(self._anchor_dir)
            mtime = stat_result.st_mtime_ns
        except FileNotFoundError:
            mtime = None
        if mtime == self._directory_mtime:
            return

        for fd in self._anchor_fds.values():
            os.close(fd)
        self._anchor_fds.clear()
        maps: List[Dict[int, Tuple[str, int]]] = []
        if mtime is not None:
            try:
                names = sorted(os.listdir(self._anchor_dir))
            except OSError:
                names = []
            for name in names:
                if not name.endswith(".json"):
                    continue
                manifest_path = os.path.join(self._anchor_dir, name)
                try:
                    with open(manifest_path, "r", encoding="utf-8") as fp:
                        manifest = json.load(fp)
                    bin_name = manifest.get("anchor_bin")
                    if not bin_name:
                        bin_name = name[:-5] + ".bin"
                    bin_path = os.path.join(self._anchor_dir, bin_name)
                    entries = manifest.get("entries", [])
                    mapping: Dict[int, Tuple[str, int]] = {}
                    for entry in entries:
                        lba, offset = int(entry[0]), int(entry[1])
                        mapping[lba] = (bin_path, offset)
                    maps.append(mapping)
                except (OSError, ValueError, KeyError, TypeError):
                    # A partially visible anchor from a crashed attempt is
                    # ignored; recovery rollback owns the authoritative log.
                    continue
        self._maps = maps
        self._directory_mtime = mtime

    def read_sector(self, lba: int) -> bytes:
        with self._read_lock:
            return self._read_sector_locked(lba)

    def _read_sector_locked(self, lba: int) -> bytes:
        self._reload_anchors()
        for mapping in self._maps:
            item = mapping.get(lba)
            if item is not None:
                bin_path, offset = item
                fd = self._anchor_fds.get(bin_path)
                if fd is None:
                    fd = os.open(bin_path, os.O_RDONLY)
                    self._anchor_fds[bin_path] = fd
                sector = os.pread(fd, SECTOR_SIZE, offset)
                if len(sector) != SECTOR_SIZE:
                    raise WorkspaceError("归并锚点扇区 %d 不完整" % lba)
                return sector
        sector = os.pread(self._image_fd, SECTOR_SIZE, lba * SECTOR_SIZE)
        if len(sector) != SECTOR_SIZE:
            raise WorkspaceError("快照读取扇区 %d 时镜像被截断" % lba)
        return sector

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for fd in self._anchor_fds.values():
            with contextlib.suppress(OSError):
                os.close(fd)
        self._anchor_fds.clear()
        if self._image_fd >= 0:
            with contextlib.suppress(OSError):
                os.close(self._image_fd)
            self._image_fd = -1


class Snapshot:
    """An immutable, versioned read-only view of a workspace."""

    def __init__(
        self,
        *,
        seq: int,
        epoch: int,
        overlay: Dict[int, bytes],
        index: ImageIndex,
        image_path: str,
        state_dir: str,
        workspace: Optional["Workspace"] = None,
    ):
        self.image_path = os.path.abspath(image_path)
        self.seq = seq
        self.epoch = epoch
        self._overlay = dict(overlay)
        self._index = index
        self._baseline = EpochBaselineReader(self.image_path, state_dir, epoch)
        self._reader = OverlaySectorReader(self._overlay, self._baseline)
        self._closed = False
        self._workspace_ref = weakref.ref(workspace) if workspace is not None else None
        _register_snapshot(self)

    @property
    def version(self) -> int:
        return self.seq

    def _ensure_open(self) -> None:
        if self._closed:
            raise SnapshotClosedError("快照已经关闭")

    def resolve(self, path: object, view: Optional[str] = None):
        self._ensure_open()
        return self._index.resolve(path, view=view)

    def read(self, path: object, *, view: Optional[str] = None) -> bytes:
        """Read the complete file at ``path`` from this snapshot version."""

        self._ensure_open()
        resolution = self._index.resolve(path, view=view)
        return read_file_ref(resolution.refs[0], self._reader)

    read_file = read
    get = read
    get_file = read
    read_bytes = read

    def open_file(
        self, path: object, *, view: Optional[str] = None
    ) -> FileStream:
        """Return a seekable binary stream for one versioned file."""

        self._ensure_open()
        resolution = self._index.resolve(path, view=view)
        return FileStream(resolution.refs[0], self._reader)

    def as_iso_file(self) -> ISOViewFile:
        """Return a seekable file-like whole-ISO view for PyCdlib.open_fp."""

        self._ensure_open()
        return ISOViewFile(self._reader, self._index.image_sectors)

    @contextlib.contextmanager
    def pycdlib(self):
        """Open this snapshot with the local PyCdlib package.

        The yielded object is a normal ``pycdlib.PyCdlib`` instance backed by
        the virtual sector view; no full-size snapshot file is materialized.
        """

        self._ensure_open()
        try:
            import pycdlib  # type: ignore
        except ImportError as exc:  # pragma: no cover - environment dependent
            raise WorkspaceError("使用 PyCdlib 快照视图需要安装/挂载 pycdlib") from exc
        iso = pycdlib.PyCdlib()
        view_file = self.as_iso_file()
        iso.open_fp(view_file)
        try:
            yield iso
        finally:
            with contextlib.suppress(Exception):
                iso.close()
            view_file.close()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._baseline.close()
        _unregister_snapshot(self)
        workspace = self._workspace_ref() if self._workspace_ref is not None else None
        if workspace is not None:
            with contextlib.suppress(Exception):
                workspace._snapshots.discard(self)

    def __enter__(self) -> "Snapshot":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def __del__(self) -> None:
        with contextlib.suppress(Exception):
            self.close()


def _normalize_changes(changes: Any) -> List[CommitRequest]:
    if isinstance(changes, CommitRequest):
        return [changes]
    if isinstance(changes, Mapping):
        items: Iterable[Tuple[Any, Any]] = changes.items()
        result = []
        for path, content in items:
            result.append(_make_request(path, content, None))
        return result
    if isinstance(changes, (str, bytes)):
        raise BatchValidationError(
            "提交内容必须是 {路径: 内容} 映射或 (路径, 内容) 序列"
        )
    try:
        iterator = iter(changes)
    except TypeError as exc:
        raise BatchValidationError("无法识别的批次变更集合：%r" % type(changes)) from exc

    result: List[CommitRequest] = []
    for item in iterator:
        if isinstance(item, CommitRequest):
            result.append(item)
        elif isinstance(item, Mapping) and "path" in item and "content" in item:
            result.append(
                _make_request(item["path"], item["content"], item.get("view"))
            )
        elif isinstance(item, (tuple, list)) and len(item) == 2:
            result.append(_make_request(item[0], item[1], None))
        else:
            raise BatchValidationError(
                "批次条目必须是 (path, content) 或 CommitRequest：%r" % (item,)
            )
    return result


def _make_request(path: Any, content: Any, view: Optional[str]) -> CommitRequest:
    # Validate path type early; normalize_user_path also accepts bytes.
    normalize_user_path(path)
    if view is not None and view not in ("iso", "joliet"):
        raise BatchValidationError("view 只能是 'iso' 或 'joliet'：%r" % view)
    if isinstance(content, (bytes, bytearray, memoryview)):
        data = bytes(content)
    else:
        raise BatchValidationError(
            "路径 %r 的新内容必须是 bytes-like，收到 %r" % (path, type(content))
        )
    return CommitRequest(path=path, content=data, view=view)


class Workspace:
    """Manage one local ISO image as a recoverable batch workspace."""

    def __init__(
        self,
        image_path: str,
        state_dir: Optional[str] = None,
    ):
        self.image_path = os.path.abspath(os.fspath(image_path))
        if not os.path.isfile(self.image_path):
            raise WorkspaceError("镜像路径不存在或不是普通文件：%s" % self.image_path)
        self.image_size = os.path.getsize(self.image_path)
        if self.image_size % SECTOR_SIZE != 0:
            raise WorkspaceError(
                "镜像大小 %d 不是 %d 字节的整数倍" % (self.image_size, SECTOR_SIZE)
            )
        self.image_sectors = self.image_size // SECTOR_SIZE

        self.state_dir = os.path.abspath(state_dir) if state_dir else (
            self.image_path + ".workspace"
        )
        if os.path.exists(self.state_dir) and not os.path.isdir(self.state_dir):
            raise WorkspaceError(
                "工作区状态路径已被非目录文件占用：%s" % self.state_dir
            )
        self.batches_dir = os.path.join(self.state_dir, BATCHES_DIR)
        self.merges_dir = os.path.join(self.state_dir, MERGES_DIR)
        self.epochs_dir = os.path.join(self.state_dir, EPOCHS_DIR)
        os.makedirs(self.batches_dir, exist_ok=True)
        os.makedirs(self.merges_dir, exist_ok=True)
        os.makedirs(self.epochs_dir, exist_ok=True)

        self._lock_path = os.path.join(self.state_dir, LOCK_FILE)
        self._lock_fd = os.open(self._lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        self._thread_lock = _path_lock(os.path.realpath(self.image_path))

        self._disk = DiskSectorReader(self.image_path)
        self._state: Dict[str, Any] = {}
        self._state_recovered_from_corrupt = False
        self._commits: List[BatchRecord] = []
        self._overlay: Dict[int, bytes] = {}
        self._capacities: Dict[int, int] = {}
        self._index: Optional[ImageIndex] = None
        self._snapshots = weakref.WeakSet()
        self._merge_write_fd: Optional[int] = None

        with self._operation():
            self._recover_locked()
            reader = OverlaySectorReader(self._overlay, self._disk)
            self._index = build_index(reader, self.image_sectors)
            self._initialize_capacities_locked()
            self._save_state_locked()

    # ------------------------------------------------------------------
    # Locking and state helpers
    # ------------------------------------------------------------------

    @contextlib.contextmanager
    def _operation(self) -> Iterator[None]:
        self._thread_lock.acquire()
        try:
            import fcntl

            fcntl.flock(self._lock_fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                if self._lock_fd >= 0:
                    fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
        finally:
            self._thread_lock.release()

    def _state_path(self) -> str:
        return os.path.join(self.state_dir, STATE_FILE)

    def _default_state(self) -> Dict[str, Any]:
        return {
            "format": WORKSPACE_FORMAT,
            "image": self.image_path,
            "next_seq": 1,
            "last_commit_seq": 0,
            "current_epoch": 0,
            "merged_seq": 0,
            "last_merge_id": None,
            "epochs": {"0": {"base_seq": 0, "anchors": []}},
            "extent_capacities": {},
        }

    def _load_state_locked(self) -> Dict[str, Any]:
        path = self._state_path()
        if not os.path.exists(path):
            return self._default_state()
        try:
            with open(path, "r", encoding="utf-8") as fp:
                data = json.load(fp)
        except (OSError, json.JSONDecodeError) as exc:
            # state.json is atomically replaced by this implementation, but a
            # crash or external fault can still leave a truncated last write.
            # All authoritative commit records live in batch directories;
            # rebuild the small state file from them instead of failing open.
            backup = "%s.corrupt-%d" % (path, int(time.time() * 1000))
            with contextlib.suppress(OSError):
                os.replace(path, backup)
            self._state_recovered_from_corrupt = True
            return self._default_state()
        if not isinstance(data, dict) or data.get("format") != WORKSPACE_FORMAT:
            backup = "%s.badformat-%d" % (path, int(time.time() * 1000))
            with contextlib.suppress(OSError):
                os.replace(path, backup)
            self._state_recovered_from_corrupt = True
            return self._default_state()
        defaults = self._default_state()
        for key, value in defaults.items():
            data.setdefault(key, value)
        if not isinstance(data.get("epochs"), dict):
            data["epochs"] = defaults["epochs"]
        if not isinstance(data.get("extent_capacities"), dict):
            data["extent_capacities"] = {}
        return data

    def _save_state_locked(self) -> None:
        _atomic_write_json(self._state_path(), self._state)

    def _initialize_capacities_locked(self) -> None:
        assert self._index is not None
        stored = self._state.get("extent_capacities", {})
        capacities: Dict[int, int] = {}
        for key, value in stored.items():
            try:
                capacities[int(key)] = int(value)
            except (TypeError, ValueError):
                continue

        for group in self._index.groups.values():
            key = group.lba
            if key not in capacities:
                capacity = group.capacity_sectors
                for batch in self._commits:
                    for update in batch.meta.get("updates", []):
                        if int(update.get("group_lba", -1)) == key:
                            capacity = max(
                                capacity, int(update.get("capacity_sectors", capacity))
                            )
                capacities[key] = capacity
            elif capacities[key] < group.capacity_sectors:
                # Structural parsing uses the currently visible length; the
                # persisted allocation is authoritative once a shrink happened.
                pass

        self._capacities = capacities
        self._state["extent_capacities"] = {
            str(lba): sectors for lba, sectors in sorted(capacities.items())
        }

    # ------------------------------------------------------------------
    # Crash recovery
    # ------------------------------------------------------------------

    def _recover_locked(self) -> None:
        self._state = self._load_state_locked()
        self._recover_batches_locked()
        self._recover_merges_locked()

        max_batch_seq = max((b.seq for b in self._commits), default=0)
        # A process can be killed after a batch marker is durable but before
        # state.json advances next_seq.  The batch directory is the source of
        # truth, so never reuse its sequence number.
        self._state["next_seq"] = max(
            int(self._state.get("next_seq", 1)), max_batch_seq + 1
        )
        if self._commits:
            self._state["last_commit_seq"] = max(
                int(self._state.get("last_commit_seq", 0)), max_batch_seq
            )
        self._overlay = {}
        for batch in self._commits:
            self._overlay.update(batch.patches)

    def _recover_batches_locked(self) -> None:
        self._commits = []
        try:
            entries = list(os.scandir(self.batches_dir))
        except FileNotFoundError:
            return

        records: List[BatchRecord] = []
        for entry in entries:
            if not entry.is_dir(follow_symlinks=False):
                continue
            name = entry.name
            if not name.startswith("batch-"):
                continue
            try:
                seq = int(name.split("-", 1)[1])
            except ValueError:
                continue
            batch_dir = entry.path
            marker = os.path.join(batch_dir, COMMITTED_MARKER)
            if not os.path.exists(marker):
                # An unconfirmed batch may be whole discarded on recovery.
                shutil.rmtree(batch_dir, ignore_errors=True)
                continue

            meta_path = os.path.join(batch_dir, "batch.json")
            payload_path = os.path.join(batch_dir, "sectors.bin")
            try:
                with open(meta_path, "r", encoding="utf-8") as fp:
                    meta = json.load(fp)
                with open(payload_path, "rb") as fp:
                    payload = fp.read()
            except OSError as exc:
                raise RecoveryError(
                    "已确认批次 %s 的持久化文件缺失：%s" % (name, exc)
                ) from exc

            lbas = [int(x) for x in meta.get("sector_lbas", [])]
            expected_len = len(lbas) * SECTOR_SIZE
            if len(payload) != expected_len:
                raise RecoveryError(
                    "已确认批次 %s 的扇区数据长度损坏：%d != %d"
                    % (name, len(payload), expected_len)
                )
            digest = hashlib.sha256(payload).hexdigest()
            if meta.get("sha256") and meta["sha256"] != digest:
                raise RecoveryError("已确认批次 %s 的校验和不匹配" % name)
            if int(meta.get("seq", -1)) != seq:
                raise RecoveryError("批次目录与元数据序号不一致：%s" % name)

            patches: Dict[int, bytes] = {}
            for index, lba in enumerate(lbas):
                start = index * SECTOR_SIZE
                patches[lba] = payload[start:start + SECTOR_SIZE]
            records.append(
                BatchRecord(
                    seq=seq,
                    batch_id=name,
                    directory=batch_dir,
                    meta=meta,
                    sector_lbas=lbas,
                    patches=patches,
                )
            )

        records.sort(key=lambda item: item.seq)
        self._commits = records
        _fsync_directory(self.batches_dir)

    def _recover_merges_locked(self) -> None:
        if not os.path.isdir(self.merges_dir):
            return
        try:
            journal_paths = sorted(
                os.path.join(self.merges_dir, name, "journal.json")
                for name in os.listdir(self.merges_dir)
                if os.path.isdir(os.path.join(self.merges_dir, name))
            )
        except OSError:
            return

        for journal_path in journal_paths:
            merge_dir = os.path.dirname(journal_path)
            try:
                with open(journal_path, "r", encoding="utf-8") as fp:
                    journal = json.load(fp)
            except (OSError, json.JSONDecodeError):
                # No trustworthy rollback plan; the atomic state transition
                # decides whether a merge was published.  Leave the directory
                # for an operator rather than silently altering the image.
                continue

            merge_id = journal.get("merge_id")
            merge_seq = int(journal.get("merge_seq", -1))
            published = (
                self._state.get("last_merge_id") == merge_id
                and int(self._state.get("merged_seq", -1)) == merge_seq
            )
            if published:
                shutil.rmtree(merge_dir, ignore_errors=True)
                continue

            anchor_json = journal.get("anchor_json")
            anchor_bin = journal.get("anchor_bin")
            if anchor_json and anchor_bin and os.path.exists(anchor_json):
                try:
                    with open(anchor_json, "r", encoding="utf-8") as fp:
                        manifest = json.load(fp)
                    entries = manifest.get("entries", [])
                    write_fd = os.open(self.image_path, os.O_RDWR)
                    anchor_fd = os.open(anchor_bin, os.O_RDONLY)
                    try:
                        for entry in entries:
                            lba = int(entry[0])
                            offset = int(entry[1])
                            old_sector = os.pread(
                                anchor_fd, SECTOR_SIZE, offset
                            )
                            if len(old_sector) != SECTOR_SIZE:
                                raise RecoveryError(
                                    "归并锚点扇区 %d 不完整" % lba
                                )
                            _pwrite_all(
                                write_fd, old_sector, lba * SECTOR_SIZE
                            )
                        os.fsync(write_fd)
                    finally:
                        os.close(anchor_fd)
                        os.close(write_fd)
                except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
                    raise RecoveryError(
                        "恢复未完成的归并失败：%s" % exc
                    ) from exc

            shutil.rmtree(merge_dir, ignore_errors=True)
        _fsync_directory(self.merges_dir)

    # ------------------------------------------------------------------
    # Public reads and snapshots
    # ------------------------------------------------------------------

    @property
    def index(self) -> ImageIndex:
        if self._index is None:
            raise WorkspaceError("工作区尚未初始化")
        return self._index

    @property
    def current_seq(self) -> int:
        return int(self._state.get("last_commit_seq", 0))

    def read(self, path: object, *, view: Optional[str] = None) -> bytes:
        """Read the latest confirmed committed version of one file."""

        with self._operation():
            reader = OverlaySectorReader(self._overlay, self._disk)
            resolution = self.index.resolve(path, view=view)
            return read_file_ref(resolution.refs[0], reader)

    read_file = read

    def open_file(
        self, path: object, *, view: Optional[str] = None
    ) -> FileStream:
        """Open a seekable stream for the latest committed file version."""

        with self._operation():
            # Give the stream a stable sector map even if another commit
            # updates the workspace while the returned stream is being read.
            reader = OverlaySectorReader(dict(self._overlay), self._disk)
            resolution = self.index.resolve(path, view=view)
            return FileStream(resolution.refs[0], reader)

    def snapshot(self) -> Snapshot:
        """Create a read-only snapshot of the latest committed version."""

        with self._operation():
            seq = self.current_seq
            epoch = int(self._state.get("current_epoch", 0))
            # Replay only through the captured sequence.  In normal operation
            # all loaded commits are <= current_seq; this keeps the method
            # safe if internal callers ever use a bounded state.
            overlay: Dict[int, bytes] = {}
            for batch in self._commits:
                if batch.seq <= seq:
                    overlay.update(batch.patches)
            snapshot = Snapshot(
                seq=seq,
                epoch=epoch,
                overlay=overlay,
                index=self.index,
                image_path=self.image_path,
                state_dir=self.state_dir,
                workspace=self,
            )
            self._snapshots.add(snapshot)
            return snapshot

    create_snapshot = snapshot
    take_snapshot = snapshot
    open_snapshot = snapshot

    # ------------------------------------------------------------------
    # Batch commit
    # ------------------------------------------------------------------

    def commit(self, changes: Any, *, message: Optional[str] = None) -> CommitResult:
        requests = _normalize_changes(changes)
        if not requests:
            raise BatchValidationError("提交批次不能为空")

        with self._operation():
            # Pick up any recovery state (notably in a long-lived object after
            # an external crash simulation); this is idempotent.
            self._recover_locked()
            self._index = build_index(
                OverlaySectorReader(self._overlay, self._disk),
                self.image_sectors,
            )
            self._initialize_capacities_locked()

            reader = OverlaySectorReader(self._overlay, self._disk)
            sector_updates: Dict[int, bytes] = {}
            directory_buffers: Dict[int, bytearray] = {}
            planned_updates: List[Dict[str, Any]] = []
            groups_in_batch: Dict[int, str] = {}
            normalized_paths: List[str] = []

            for request in requests:
                input_path = normalize_user_path(request.path)
                if input_path in normalized_paths:
                    raise BatchValidationError(
                        "同一批中重复指定路径：%s" % input_path
                    )
                normalized_paths.append(input_path)

                resolution = self.index.resolve(input_path, view=request.view)
                group = resolution.group
                if any(ref.multi_extent for ref in group.refs):
                    raise BatchValidationError(
                        "路径 %s 指向多区间文件，不在批量更新支持范围内"
                        % input_path
                    )
                if any(ref.is_dir for ref in resolution.refs):
                    raise BatchValidationError(
                        "路径 %s 指向目录，不能作为文件内容提交" % input_path
                    )

                capacity = self._capacities.get(group.lba, group.capacity_sectors)
                new_length = len(request.content)
                new_sectors = (new_length + SECTOR_SIZE - 1) // SECTOR_SIZE
                if new_sectors != capacity:
                    minimum = (capacity - 1) * SECTOR_SIZE + 1 if capacity else 0
                    maximum = capacity * SECTOR_SIZE
                    raise BatchValidationError(
                        "路径 %s 新长度 %d 占用 %d 个扇区，与原区段 %d 个扇区"
                        "（允许长度 %d..%d）不一致；整批已拒绝"
                        % (
                            input_path,
                            new_length,
                            new_sectors,
                            capacity,
                            minimum,
                            maximum,
                        )
                    )

                previous_path = groups_in_batch.get(group.lba)
                if previous_path is not None:
                    raise BatchValidationError(
                        "同一批通过不同路径指定了同一文件区段 LBA %d：%s 和 %s；"
                        "整批已拒绝" % (group.lba, previous_path, input_path)
                    )
                groups_in_batch[group.lba] = input_path

                # Build the desired full sector images for file data.  The
                # final partial sector preserves bytes beyond the new logical
                # length inside the unchanged allocation.
                for sector_index in range(capacity):
                    lba = group.lba + sector_index
                    current_sector = reader.read_sector(lba)
                    chunk = request.content[
                        sector_index * SECTOR_SIZE:(sector_index + 1) * SECTOR_SIZE
                    ]
                    if len(chunk) == SECTOR_SIZE:
                        sector_updates[lba] = chunk
                    else:
                        patched = bytearray(current_sector)
                        patched[:len(chunk)] = chunk
                        sector_updates[lba] = bytes(patched)

                # Every record sharing this segment, in either directory view
                # and at any depth, receives the same new length.
                for ref in group.refs:
                    sector_lba = ref.sector_lba
                    buffer = directory_buffers.get(sector_lba)
                    if buffer is None:
                        base = sector_updates.get(sector_lba)
                        if base is None:
                            base = reader.read_sector(sector_lba)
                        buffer = bytearray(base)
                        directory_buffers[sector_lba] = buffer
                    _put_both32(buffer, ref.size_le_offset, new_length)

                planned_updates.append(
                    {
                        "input_path": input_path,
                        "resolved_paths": sorted({ref.path for ref in resolution.refs}),
                        "views": sorted({ref.view for ref in resolution.refs}),
                        "group_lba": group.lba,
                        "capacity_sectors": capacity,
                        "new_length": new_length,
                    }
                )

            for sector_lba, buffer in directory_buffers.items():
                sector_updates[sector_lba] = bytes(buffer)

            # All validation and planning succeeded.  Persist the batch as one
            # self-contained, checksummed transaction.
            seq = int(self._state.get("next_seq", 1))
            batch_id = "batch-%012d" % seq
            batch_dir = os.path.join(self.batches_dir, batch_id)
            os.mkdir(batch_dir)

            sector_lbas = sorted(sector_updates)
            payload = b"".join(sector_updates[lba] for lba in sector_lbas)
            payload_tmp = os.path.join(batch_dir, "sectors.bin.tmp")
            with open(payload_tmp, "wb") as fp:
                fp.write(payload)
                fp.flush()
                os.fsync(fp.fileno())
            os.replace(payload_tmp, os.path.join(batch_dir, "sectors.bin"))

            metadata = {
                "format": WORKSPACE_FORMAT,
                "seq": seq,
                "batch_id": batch_id,
                "created_at": time.time(),
                "message": message,
                "sector_lbas": sector_lbas,
                "sector_count": len(sector_lbas),
                "payload_bytes": len(payload),
                "sha256": hashlib.sha256(payload).hexdigest(),
                "updates": planned_updates,
            }
            _atomic_write_json(os.path.join(batch_dir, "batch.json"), metadata)

            marker_path = os.path.join(batch_dir, COMMITTED_MARKER)
            with open(marker_path, "wb") as fp:
                fp.write(("%d\n" % seq).encode("ascii"))
                fp.flush()
                os.fsync(fp.fileno())
            _fsync_directory(batch_dir)
            _fsync_directory(self.batches_dir)

            record = BatchRecord(
                seq=seq,
                batch_id=batch_id,
                directory=batch_dir,
                meta=metadata,
                sector_lbas=sector_lbas,
                patches=dict(sector_updates),
            )
            self._commits.append(record)
            self._overlay.update(sector_updates)
            self._state["next_seq"] = seq + 1
            self._state["last_commit_seq"] = seq
            self._save_state_locked()

            return CommitResult(
                seq=seq,
                batch_id=batch_id,
                paths=tuple(normalized_paths),
                lengths=tuple(int(item["new_length"]) for item in planned_updates),
                sector_count=len(sector_lbas),
                payload_bytes=len(payload),
                state_dir=self.state_dir,
            )

    commit_batch = commit
    apply_batch = commit
    submit_batch = commit

    # ------------------------------------------------------------------
    # Merge / compaction
    # ------------------------------------------------------------------

    def merge(self, through_seq: Optional[int] = None) -> MergeResult:
        """Publish all confirmed commits (or one prefix) to the original ISO.

        The original path is updated in place.  A rollback anchor is written
        before any image sector is changed, and a durable state transition is
        made only after every write and fsync succeeds.
        """

        with self._operation():
            self._recover_locked()
            last_seq = int(self._state.get("last_commit_seq", 0))
            merge_seq = last_seq if through_seq is None else int(through_seq)
            if merge_seq < 0 or merge_seq > last_seq:
                raise WorkspaceError(
                    "归并序号 %d 超出已确认提交范围 0..%d" % (merge_seq, last_seq)
                )

            published_seq = int(self._state.get("merged_seq", 0))
            if merge_seq <= published_seq:
                removed_batches, removed_anchors = self._garbage_collect_locked()
                return MergeResult(
                    seq=merge_seq,
                    epoch=int(self._state.get("current_epoch", 0)),
                    merged_seq=published_seq,
                    sectors_written=0,
                    anchor_bytes=0,
                    garbage_batches_removed=removed_batches,
                    garbage_anchors_removed=removed_anchors,
                )

            # Desired sector state through the requested prefix.  The normal
            # merge uses every loaded commit; bounded prefixes replay only
            # that prefix.
            desired: Dict[int, bytes] = {}
            for batch in self._commits:
                if batch.seq <= merge_seq:
                    desired.update(batch.patches)

            epoch = int(self._state.get("current_epoch", 0))
            merge_id = "m%012d-%d-%d" % (
                merge_seq, os.getpid(), time.time_ns()
            )
            anchor_dir = os.path.join(
                self.epochs_dir, "epoch-%03d" % epoch, "anchors"
            )
            os.makedirs(anchor_dir, exist_ok=True)
            anchor_base = os.path.join(anchor_dir, merge_id)
            anchor_bin = anchor_base + ".bin"
            anchor_json = anchor_base + ".json"
            merge_dir = os.path.join(self.merges_dir, merge_id)
            os.makedirs(merge_dir, exist_ok=True)

            # Read and save the pre-merge sector for every sector that will
            # actually change on the original image.
            anchor_entries: List[List[int]] = []
            anchor_payload = bytearray()
            writes: List[Tuple[int, bytes]] = []
            for lba in sorted(desired):
                wanted = desired[lba]
                current = self._disk.read_sector(lba)
                if current == wanted:
                    continue
                offset = len(anchor_payload)
                anchor_payload.extend(current)
                anchor_entries.append([lba, offset])
                writes.append((lba, wanted))

            _atomic_write_bytes(anchor_bin, bytes(anchor_payload))
            _atomic_write_json(
                anchor_json,
                {
                    "format": WORKSPACE_FORMAT,
                    "merge_id": merge_id,
                    "epoch": epoch,
                    "merge_seq": merge_seq,
                    "anchor_bin": os.path.basename(anchor_bin),
                    "entries": anchor_entries,
                },
            )
            _fsync_directory(anchor_dir)

            journal = {
                "format": WORKSPACE_FORMAT,
                "merge_id": merge_id,
                "epoch": epoch,
                "merge_seq": merge_seq,
                "status": "applying",
                "anchor_bin": anchor_bin,
                "anchor_json": anchor_json,
                "sector_lbas": [lba for lba, _wanted in writes],
            }
            _atomic_write_json(os.path.join(merge_dir, "journal.json"), journal)

            write_fd = os.open(self.image_path, os.O_RDWR)
            try:
                for lba, wanted in writes:
                    _pwrite_all(write_fd, wanted, lba * SECTOR_SIZE)
                os.fsync(write_fd)
                # Verify the complete persistent result before publishing.
                for lba, wanted in writes:
                    actual = os.pread(write_fd, SECTOR_SIZE, lba * SECTOR_SIZE)
                    if actual != wanted:
                        raise WorkspaceError(
                            "归并后校验扇区 %d 失败；可重新打开工作区执行恢复" % lba
                        )
            except BaseException:
                with contextlib.suppress(OSError):
                    os.close(write_fd)
                raise
            else:
                os.close(write_fd)

            new_epoch = epoch + 1
            self._state["current_epoch"] = new_epoch
            self._state["merged_seq"] = merge_seq
            self._state["last_merge_id"] = merge_id
            epochs = self._state.setdefault("epochs", {})
            epochs.setdefault(str(epoch), {})
            epochs[str(epoch)]["last_anchor"] = os.path.relpath(
                anchor_base, self.state_dir
            )
            epochs[str(new_epoch)] = {"base_seq": merge_seq, "anchors": []}
            self._save_state_locked()

            shutil.rmtree(merge_dir, ignore_errors=True)
            _fsync_directory(self.merges_dir)

            removed_batches, removed_anchors = self._garbage_collect_locked()
            return MergeResult(
                seq=merge_seq,
                epoch=epoch,
                merged_seq=merge_seq,
                sectors_written=len(writes),
                anchor_bytes=len(anchor_payload),
                garbage_batches_removed=removed_batches,
                garbage_anchors_removed=removed_anchors,
            )

    compact = merge
    consolidate = merge
    merge_commits = merge

    def _garbage_collect_locked(self) -> Tuple[int, int]:
        """Remove consolidated history when no snapshot can need it."""

        if _has_active_snapshots(self.image_path):
            return 0, 0
        if int(self._state.get("merged_seq", 0)) < int(
            self._state.get("last_commit_seq", 0)
        ):
            return 0, 0

        removed_batches = 0
        if os.path.isdir(self.batches_dir):
            for name in os.listdir(self.batches_dir):
                path = os.path.join(self.batches_dir, name)
                if os.path.isdir(path):
                    shutil.rmtree(path, ignore_errors=True)
                    removed_batches += 1
                else:
                    with contextlib.suppress(OSError):
                        os.unlink(path)
        self._commits = []
        self._overlay = {}

        removed_anchors = 0
        if os.path.isdir(self.epochs_dir):
            for epoch_name in os.listdir(self.epochs_dir):
                anchor_dir = os.path.join(self.epochs_dir, epoch_name, "anchors")
                if os.path.isdir(anchor_dir):
                    for name in os.listdir(anchor_dir):
                        path = os.path.join(anchor_dir, name)
                        if os.path.isfile(path):
                            with contextlib.suppress(OSError):
                                os.unlink(path)
                                removed_anchors += 1
        for name in os.listdir(self.merges_dir) if os.path.isdir(self.merges_dir) else []:
            path = os.path.join(self.merges_dir, name)
            if os.path.isdir(path):
                shutil.rmtree(path, ignore_errors=True)
        _fsync_directory(self.batches_dir)
        _fsync_directory(self.epochs_dir)
        _fsync_directory(self.merges_dir)
        self._save_state_locked()
        return removed_batches, removed_anchors

    # ------------------------------------------------------------------
    # Lifecycle / accounting
    # ------------------------------------------------------------------

    def close(self) -> None:
        with self._operation():
            with contextlib.suppress(Exception):
                self._disk.close()
            if self._merge_write_fd is not None:
                with contextlib.suppress(OSError):
                    os.close(self._merge_write_fd)
                self._merge_write_fd = None
            lock_fd = self._lock_fd
            self._lock_fd = -1
            if lock_fd >= 0:
                with contextlib.suppress(OSError):
                    os.close(lock_fd)

    def __enter__(self) -> "Workspace":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


def allocated_bytes(path: str) -> int:
    """Return actual filesystem-allocated bytes (``st_blocks * 512``)."""

    total = 0
    if os.path.isfile(path) and not os.path.islink(path):
        total += os.stat(path).st_blocks * 512
        return total
    for root, dirs, files in os.walk(path):
        try:
            total += os.stat(root).st_blocks * 512
        except OSError:
            pass
        for name in files:
            file_path = os.path.join(root, name)
            try:
                if not os.path.islink(file_path):
                    total += os.stat(file_path).st_blocks * 512
            except OSError:
                pass
    return total


def directory_allocated_bytes(path: str) -> int:
    return allocated_bytes(path)


def open_workspace(
    image_path: str, state_dir: Optional[str] = None
) -> Workspace:
    """Open or recover a workspace for ``image_path``."""

    return Workspace(image_path, state_dir=state_dir)


def commit_image_batch(
    image_path: str, changes: Any, state_dir: Optional[str] = None
) -> CommitResult:
    """Convenience helper: open, commit one batch, and close."""

    workspace = Workspace(image_path, state_dir=state_dir)
    try:
        return workspace.commit(changes)
    finally:
        workspace.close()


def merge_image(
    image_path: str, state_dir: Optional[str] = None
) -> MergeResult:
    """Convenience helper: open/recover a workspace and merge."""

    workspace = Workspace(image_path, state_dir=state_dir)
    try:
        return workspace.merge()
    finally:
        workspace.close()
