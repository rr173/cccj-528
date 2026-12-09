# Copyright (C) 2025  PyCdlib contributors
#
# This library is free software; you can redistribute it and/or
# modify it under the terms of the GNU Lesser General Public
# License as published by the Free Software Foundation;
# version 2.1 of the License.
#
# This library is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the GNU
# Lesser General Public License for more details.
#
# You should have received a copy of the GNU Lesser General Public
# License along with this library; if not, write to the Free Software
# Foundation, Inc., 51 Franklin Street, Fifth Floor, Boston, MA  02110-1301  USA

"""Support for the zisofs v1 transparent compression format.

Zisofs is a Rock Ridge / SUSP extension used to store individually
zlib-compressed files on an ISO 9660 image.  A compressed file is marked
by a ``ZF`` SUSP record (see :class:`pycdlib.rockridge.RRZFRecord`) in its
directory record.  The on-disk file data has the following layout (all
multi-byte integers are little-endian)::

    offset  size  field
    0       8     magic = 37 E4 53 96 C9 DB D6 07
    8       4     uncompressed file length
    12      1     header size in 32-bit words (4 for the 16-byte header)
    13      1     log2 of the uncompressed block size (usually 15 = 32 KiB)
    14      2     reserved (zero)
    header_words*4
            4*(nblocks+1)
                  block pointer table: one u32 offset per block start plus
                  one final pointer to the end of the last block; offsets
                  are relative to the start of the compressed file data
    ...           compressed blocks, each an independent zlib stream
                  (a pointer delta of zero denotes an all-zero block)

The format is the one implemented by ``mkzftree`` / ``genisoimage -z`` and
understood by the Linux isofs driver and libisofs/xorriso.
"""

import io
import struct
import zlib
from collections import OrderedDict

from pycdlib import pycdlibexception

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from typing import BinaryIO, Optional  # noqa: F401
    from pycdlib import inode as inode_mod  # noqa: F401
    from pycdlib import rockridge as rockridge_mod  # noqa: F401

#: The 8-byte zisofs v1 magic found at the start of every compressed file.
ZISO_MAGIC = b'\x37\xe4\x53\x96\xc9\xdb\xd6\x07'

#: Size of the fixed zisofs file header in bytes.
ZISO_HEADER_SIZE = 16

#: Size of the ZF SUSP record (4-byte SUSP header + 12 body bytes).
ZF_RECORD_SIZE = 16

#: Algorithm identifier for paged zlib compression.
ALGORITHM_PZ = b'pz'

#: Default uncompressed block size exponent (2**15 == 32768 bytes).
DEFAULT_BLOCK_SHIFT = 15

#: The canonical header is 16 bytes == 4 little-endian 32-bit words.
DEFAULT_HEADER_WORDS = ZISO_HEADER_SIZE // 4

#: Maximum number of decompressed blocks retained in the per-file cache.
MAX_CACHED_BLOCKS = 8


class ZisofsFormatError(pycdlibexception.PyCdlibZisofsError):
    """Raised when a zisofs-compressed file or its metadata is corrupt.

    This is a subclass of :class:`pycdlib.PyCdlibInvalidISO` (via
    :class:`pycdlib.pycdlibexception.PyCdlibZisofsError`), so callers that
    catch the general invalid-ISO exception still handle it; the distinct type
    lets indexers and tests tell zisofs-specific format damage apart from
    other ISO problems.
    """


def zf_record_for(rock_ridge):
    # type: (Optional[rockridge_mod.RockRidge]) -> Optional[rockridge_mod.RRZFRecord]
    """Return the ZF record attached to a RockRidge object, if any.

    The ZF record normally lives in the directory record's inline System Use
    area, but SUSP continuation (CE) chaining can place it in a continuation
    area instead.
    """
    if rock_ridge is None:
        return None
    zf = rock_ridge.dr_entries.zf_record
    if zf is not None:
        return zf
    if rock_ridge.ce_entries is not None:
        return rock_ridge.ce_entries.zf_record
    return None


def _read_exact(fp, offset, length, what):
    # type: (BinaryIO, int, int, str) -> bytes
    """Seek to ``offset`` and read exactly ``length`` bytes or raise."""
    if length < 0:
        raise ZisofsFormatError('Invalid zisofs read length %d' % length)
    fp.seek(offset)
    data = fp.read(length)
    if data is None:  # pragma: no cover - defensive for unusual file objects
        data = b''
    if len(data) != length:
        raise ZisofsFormatError(
            'Truncated zisofs %s: wanted %d bytes at offset %d, got %d'
            % (what, length, offset, len(data)))
    return data


class ZisofsReader:
    """Random-access decompressor for one zisofs v1 file.

    The reader never reads the whole compressed file up front.  It loads the
    fixed header and block pointer table once, then reads and decompresses
    only the blocks covering the requested byte ranges.  Decompressed blocks
    are cached in a small LRU so overlapping or repeated reads do not hit the
    source image again.
    """

    def __init__(self, fp, base_offset, stored_length, zf, owns_fp=False):
        # type: (BinaryIO, int, int, rockridge_mod.RRZFRecord, bool) -> None
        self._fp = fp
        self._base = base_offset
        self._stored_length = stored_length
        self._zf = zf
        self._owns_fp = owns_fp

        if zf.algorithm != ALGORITHM_PZ:
            raise ZisofsFormatError(
                'Unsupported zisofs compression algorithm %r (only %r is supported)'
                % (zf.algorithm, ALGORITHM_PZ))

        self.block_shift = zf.block_shift
        self.block_size = 1 << zf.block_shift
        self.header_words = zf.header_words
        self.table_offset = zf.header_words * 4
        self.real_size = zf.real_size
        self.nblocks = (self.real_size + self.block_size - 1) >> self.block_shift

        self._pointers = None  # type: Optional[list]
        self._meta_loaded = False
        self._cache = OrderedDict()  # type: OrderedDict[int, bytes]
        self._closed = False

    @classmethod
    def for_inode(cls, ino, logical_block_size, zf):
        # type: (inode_mod.Inode, int, rockridge_mod.RRZFRecord) -> ZisofsReader
        """Build a reader against the data stream described by an Inode.

        This mirrors :class:`pycdlib.inode.InodeOpenData` stream selection:
        parsed ISOs share the PyCdlib backing file at the inode's original
        extent, while newly-added files point at an external spool file.
        """
        if ino.original_data_location == ino.DATA_ON_ORIGINAL_ISO:
            fp = ino.data_fp
            base = ino.orig_extent_loc * logical_block_size
            owns_fp = False
        else:
            base = ino.fp_offset
            if ino.manage_fp:
                fp = open(ino.data_fp, 'rb')  # type: ignore[arg-type]
                owns_fp = True
            else:
                fp = ino.data_fp
                owns_fp = False
        return cls(fp, base, ino.get_data_length(), zf, owns_fp=owns_fp)

    def close(self):
        # type: () -> None
        """Release any file handle owned by this reader."""
        if self._closed:
            return
        self._closed = True
        self._cache.clear()
        if self._owns_fp and self._fp is not None:
            try:
                self._fp.close()
            except Exception:
                pass

    def _load_metadata(self):
        # type: () -> None
        """Read and validate the ZISO header and block pointer table."""
        if self._meta_loaded:
            return

        table_bytes = 4 * (self.nblocks + 1)
        prefix_len = self.table_offset + table_bytes

        if self._stored_length is not None and prefix_len > self._stored_length:
            raise ZisofsFormatError(
                'Zisofs header/pointer table (%d bytes) exceeds stored file '
                'length (%d bytes)' % (prefix_len, self._stored_length))

        prefix = _read_exact(self._fp, self._base, prefix_len, 'header and pointer table')

        magic = prefix[0:8]
        if magic != ZISO_MAGIC:
            raise ZisofsFormatError(
                'Invalid zisofs header magic: expected %s, got %s'
                % (ZISO_MAGIC.hex(), magic.hex()))

        (hdr_real_size,) = struct.unpack_from('<I', prefix, 8)
        hdr_header_words = prefix[12]
        hdr_block_shift = prefix[13]

        if hdr_real_size != self.real_size:
            raise ZisofsFormatError(
                'Zisofs header uncompressed length %d disagrees with ZF record '
                'real size %d' % (hdr_real_size, self.real_size))
        if hdr_header_words != self.header_words:
            raise ZisofsFormatError(
                'Zisofs header header-size word count %d disagrees with ZF '
                'parameter %d' % (hdr_header_words, self.header_words))
        if hdr_block_shift != self.block_shift:
            raise ZisofsFormatError(
                'Zisofs header block exponent %d disagrees with ZF parameter %d'
                % (hdr_block_shift, self.block_shift))

        pointers = list(struct.unpack_from('<%dI' % (self.nblocks + 1),
                                           prefix, self.table_offset))

        # Validate the whole pointer table up front so an out-of-range or
        # non-monotonic index is reported as a format error rather than
        # producing garbage or an unrelated seek error later.
        for i, ptr in enumerate(pointers):
            if ptr > self._stored_length:
                raise ZisofsFormatError(
                    'Zisofs block pointer %d (0x%x) is outside the stored file '
                    'range of %d bytes' % (i, ptr, self._stored_length))
            if i > 0 and ptr < pointers[i - 1]:
                raise ZisofsFormatError(
                    'Zisofs block pointers are not non-decreasing at index %d: '
                    '%d < %d' % (i, ptr, pointers[i - 1]))

        # Publish only after everything validated, so a failed load leaves the
        # reader in a state where a later retry re-reads the metadata.
        self._pointers = pointers
        self._meta_loaded = True

    def _expected_block_length(self, block_index):
        # type: (int) -> int
        """Return the exact uncompressed length of one block."""
        start = block_index * self.block_size
        return min(self.block_size, self.real_size - start)

    def _decompress_block(self, compressed, expected, block_index):
        # type: (bytes, int, int) -> bytes
        """Decompress one block and verify its uncompressed length."""
        out = None
        try:
            # Canonical zisofs blocks use the zlib (RFC 1950) wrapper,
            # exactly like zlib.compress() / zlib's compress2().
            dec = zlib.decompressobj(zlib.MAX_WBITS)
            out = dec.decompress(compressed)
            out += dec.flush()
            if not dec.eof or dec.unused_data:
                raise ZisofsFormatError(
                    'zisofs block %d is not a complete compressed stream'
                    % block_index)
        except zlib.error as zerr:
            # Be liberal in what we accept: some zisofs writers emit raw
            # deflate streams.  Retry with no zlib header.
            try:
                raw_dec = zlib.decompressobj(-zlib.MAX_WBITS)
                out = raw_dec.decompress(compressed)
                out += raw_dec.flush()
            except zlib.error as raw_err:
                raise ZisofsFormatError(
                    'zisofs block %d could not be decompressed: %s'
                    % (block_index, raw_err)) from zerr

        if len(out) != expected:
            raise ZisofsFormatError(
                'zisofs block %d decompressed to %d bytes but expected %d'
                % (block_index, len(out), expected))
        return out

    def _get_block(self, block_index):
        # type: (int) -> bytes
        """Return the cached, fully decompressed bytes of one block."""
        cached = self._cache.get(block_index)
        if cached is not None:
            self._cache.move_to_end(block_index)
            return cached

        self._load_metadata()
        pointers = self._pointers
        assert pointers is not None

        expected = self._expected_block_length(block_index)
        start_ptr = pointers[block_index]
        end_ptr = pointers[block_index + 1]
        compressed_len = end_ptr - start_ptr

        if compressed_len < 0:
            raise ZisofsFormatError(
                'zisofs block %d has a negative compressed length' % block_index)

        if compressed_len == 0:
            # A zero-length block is defined as an all-zero uncompressed block.
            block_data = b'\x00' * expected
        else:
            compressed = _read_exact(
                self._fp, self._base + start_ptr, compressed_len,
                'compressed block %d' % block_index)
            block_data = self._decompress_block(compressed, expected, block_index)

        self._cache[block_index] = block_data
        self._cache.move_to_end(block_index)
        while len(self._cache) > MAX_CACHED_BLOCKS:
            self._cache.popitem(last=False)
        return block_data

    def read_at(self, offset, length):
        # type: (int, int) -> bytes
        """Read ``length`` decompressed bytes starting at uncompressed ``offset``.

        Position and EOF are measured against the uncompressed length.
        Reads that cross block boundaries, all-zero blocks and the short
        final block are handled correctly.
        """
        if self._closed:
            raise pycdlibexception.PyCdlibInvalidInput('Zisofs reader is closed')
        if length is None or length < 0:
            length = self.real_size - offset
        if offset < 0:
            raise pycdlibexception.PyCdlibInvalidInput('Invalid zisofs read offset')
        if offset >= self.real_size or length == 0:
            return b''
        length = min(length, self.real_size - offset)

        result = bytearray()
        pos = offset
        end = offset + length
        while pos < end:
            block_index = pos >> self.block_shift
            block_start = block_index << self.block_shift
            block = self._get_block(block_index)
            within = pos - block_start
            take = min(len(block) - within, end - pos)
            if take <= 0:
                # Should be impossible for a well-formed table, but guard
                # against an infinite loop on a corrupt last block.
                raise ZisofsFormatError(
                    'zisofs block %d does not cover uncompressed offset %d'
                    % (block_index, pos))
            result += block[within:within + take]
            pos += take
        return bytes(result)

    def copy_to(self, outfp, blocksize=8192):
        # type: (BinaryIO, int) -> None
        """Copy the whole decompressed file to ``outfp`` in chunks."""
        if blocksize is None or blocksize <= 0:
            blocksize = 8192
        pos = 0
        while pos < self.real_size:
            chunk = self.read_at(pos, min(blocksize, self.real_size - pos))
            if not chunk:
                break
            outfp.write(chunk)
            pos += len(chunk)


class ZisofsIO(io.RawIOBase):
    """A seekable, readable file-like handle over a zisofs file.

    This is the zisofs-aware counterpart of
    :class:`pycdlib.pycdlibio.PyCdlibIO`; its offset and length are expressed
    in *decompressed* bytes, so ``seek``/``tell``/``length`` and EOF semantics
    match the original uncompressed file.
    """
    __slots__ = ('_reader', '_length', '_offset', '_open')

    def __init__(self, reader):
        # type: (ZisofsReader) -> None
        super().__init__()
        self._reader = reader
        self._length = reader.real_size
        self._offset = 0
        self._open = True

    def __enter__(self):
        # type: () -> ZisofsIO
        return self

    def read(self, size=None):
        # type: (Optional[int]) -> bytes
        if not self._open:
            raise pycdlibexception.PyCdlibInvalidInput('I/O operation on closed file.')
        if self._offset >= self._length:
            return b''
        if size is None or size < 0:
            return self.readall()
        readsize = min(self._length - self._offset, size)
        data = self._reader.read_at(self._offset, readsize)
        self._offset += len(data)
        return data

    def readall(self):
        # type: () -> bytes
        if not self._open:
            raise pycdlibexception.PyCdlibInvalidInput('I/O operation on closed file.')
        if self._offset >= self._length:
            return b''
        data = self._reader.read_at(self._offset, self._length - self._offset)
        self._offset += len(data)
        return data

    def readinto(self, b):  # type: ignore[override]
        # type: (object) -> int
        if not self._open:
            raise pycdlibexception.PyCdlibInvalidInput('I/O operation on closed file.')
        if self._offset >= self._length:
            return 0
        mv = memoryview(b)  # type: ignore[arg-type]
        m = mv.cast('B')
        readsize = min(self._length - self._offset, len(m))
        data = self._reader.read_at(self._offset, readsize)
        n = len(data)
        m[:n] = data
        self._offset += n
        return n

    def seek(self, offset, whence=0):
        # type: (int, int) -> int
        if not self._open:
            raise pycdlibexception.PyCdlibInvalidInput('I/O operation on closed file.')
        if isinstance(offset, float):
            raise pycdlibexception.PyCdlibInvalidInput('an integer is required')
        if whence == 0:
            if offset < 0:
                raise pycdlibexception.PyCdlibInvalidInput('Invalid offset value (must be positive)')
            self._offset = offset
        elif whence == 1:
            if self._offset + offset < 0:
                raise pycdlibexception.PyCdlibInvalidInput('Invalid offset value (cannot seek before start of file)')
            self._offset += offset
        elif whence == 2:
            if offset < 0 and abs(offset) > self._length:
                raise pycdlibexception.PyCdlibInvalidInput('Invalid offset value (cannot seek before start of file)')
            self._offset = self._length + offset
        else:
            raise pycdlibexception.PyCdlibInvalidInput('Invalid value for whence (options are 0, 1, and 2)')
        return self._offset

    def tell(self):
        # type: () -> int
        if not self._open:
            raise pycdlibexception.PyCdlibInvalidInput('I/O operation on closed file.')
        return self._offset

    def length(self):
        # type: () -> int
        """Return the decompressed length of the file."""
        if not self._open:
            raise pycdlibexception.PyCdlibInvalidInput('I/O operation on closed file.')
        return self._length

    def readable(self):
        # type: () -> bool
        if not self._open:
            raise pycdlibexception.PyCdlibInvalidInput('I/O operation on closed file.')
        return True

    def seekable(self):
        # type: () -> bool
        if not self._open:
            raise pycdlibexception.PyCdlibInvalidInput('I/O operation on closed file.')
        return True

    def close(self):
        # type: () -> None
        self._open = False
        self._reader.close()

    def __exit__(self, *args):
        self.close()


def write_zisofs_blob(src, src_length, out, block_shift=DEFAULT_BLOCK_SHIFT,
                      level=6):
    # type: (BinaryIO, int, BinaryIO, int, int) -> int
    """Compress raw file bytes from ``src`` into a zisofs v1 blob on ``out``.

    The output is the exact on-disk representation that a zisofs-aware reader
    (Linux, libisofs/xorriso, mkzftree, and this library) expects: 16-byte
    magic header, ``nblocks+1`` little-endian block pointers, then
    independently zlib-compressed blocks.  All-zero blocks are represented by
    a zero-length pointer delta.

    Args:
        src: Binary stream positioned at the start of the raw content.
        src_length: Number of raw bytes to compress.
        out: Writable binary stream that receives the blob.
        block_shift: log2 of the uncompressed block size.
        level: zlib compression level (1-9).
    Returns:
        The total number of bytes written to ``out`` (the compressed blob
        length, which becomes the ISO directory record data length).
    """
    if not isinstance(src_length, int) or src_length < 0:
        raise pycdlibexception.PyCdlibInvalidInput('src_length must be a non-negative integer')
    if not (1 <= block_shift <= 30):
        raise pycdlibexception.PyCdlibInvalidInput('block_shift must be between 1 and 30')

    block_size = 1 << block_shift
    nblocks = (src_length + block_size - 1) >> block_shift
    table_offset = ZISO_HEADER_SIZE  # canonical header is 4 words
    table_bytes = 4 * (nblocks + 1)
    data_start = table_offset + table_bytes

    header = bytearray(ZISO_HEADER_SIZE)
    header[0:8] = ZISO_MAGIC
    struct.pack_into('<I', header, 8, src_length & 0xffffffff)
    header[12] = DEFAULT_HEADER_WORDS
    header[13] = block_shift
    # bytes 14-15 stay zero (reserved).
    out.write(bytes(header))
    out.write(b'\x00' * table_bytes)

    pointers = [data_start]  # pointer to the start of block 0
    position = data_start
    remaining = src_length
    while remaining > 0:
        chunk = src.read(min(block_size, remaining))
        if not chunk:
            raise pycdlibexception.PyCdlibInvalidInput(
                'Unexpected EOF while reading source for zisofs compression')
        if len(chunk) > remaining:
            chunk = chunk[:remaining]
        remaining -= len(chunk)

        if not any(chunk):
            # All-zero block: emit no bytes; start == end pointer.
            pointers.append(position)
            continue

        compressor = zlib.compressobj(level, zlib.DEFLATED, zlib.MAX_WBITS)
        compressed = compressor.compress(chunk) + compressor.flush()
        out.write(compressed)
        position += len(compressed)
        pointers.append(position)

    if len(pointers) != nblocks + 1:  # pragma: no cover - defensive
        raise pycdlibexception.PyCdlibInternalError('Internal zisofs pointer count mismatch')

    out.seek(table_offset)
    out.write(b''.join(struct.pack('<I', ptr) for ptr in pointers))
    out.seek(0, io.SEEK_END)
    return out.tell()


def build_zisofs_blob(data, block_shift=DEFAULT_BLOCK_SHIFT, level=6):
    # type: (bytes, int, int) -> bytes
    """Convenience helper: compress an in-memory ``bytes`` object to a blob."""
    src = io.BytesIO(data)
    out = io.BytesIO()
    write_zisofs_blob(src, len(data), out, block_shift=block_shift, level=level)
    return out.getvalue()
