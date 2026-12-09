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

"""Tests for zisofs v1 (ZF SUSP) reading, writing, and random access."""

import io
import os
import struct
import sys
import zlib

import pytest

prefix = '.'
for _ in range(0, 3):
    if os.path.isdir(os.path.join(prefix, 'pycdlib')):
        sys.path.insert(0, prefix)
        break
    prefix = '../' + prefix

import pycdlib
import pycdlib.rockridge
import pycdlib.zisofs as zisofsmod
from pycdlib.pycdlibexception import PyCdlibInvalidISO, PyCdlibZisofsError


def _zf(real_size, block_shift=15):
    zf = pycdlib.rockridge.RRZFRecord()
    zf.new(real_size=real_size, block_shift=block_shift)
    return zf


def _reader_for_blob(blob, real_size, block_shift=15):
    fp = io.BytesIO(blob)
    return zisofsmod.ZisofsReader(fp, 0, len(blob), _zf(real_size, block_shift))


# ---------------------------------------------------------------------------
# RRZFRecord
# ---------------------------------------------------------------------------

def test_zf_record_matches_spec_example():
    # Example from doc/zisofs_format.txt: 1,234,567 bytes, 32 KiB blocks.
    zf = _zf(1234567, 15)
    rec = zf.record()
    assert rec == bytes.fromhex('5a461001707a040f' + '87d61200' + '0012d687')
    assert len(rec) == 16

    parsed = pycdlib.rockridge.RRZFRecord()
    parsed.parse(rec)
    assert parsed.algorithm == b'pz'
    assert parsed.header_words == 4
    assert parsed.block_shift == 15
    assert parsed.real_size == 1234567


def test_zf_record_parse_bad_length():
    zf = pycdlib.rockridge.RRZFRecord()
    with pytest.raises(PyCdlibInvalidISO):
        zf.parse(b'ZF\x0f\x01pz\x04\x0f' + b'\x00' * 8)


def test_zf_record_parse_endian_mismatch():
    bad = b'ZF\x10\x01pz\x04\x0f' + struct.pack('<I', 100) + struct.pack('>I', 101)
    zf = pycdlib.rockridge.RRZFRecord()
    with pytest.raises(PyCdlibInvalidISO):
        zf.parse(bad)


def test_zf_record_is_distinguishable_invalid_iso():
    assert issubclass(zisofsmod.ZisofsFormatError, PyCdlibZisofsError)
    assert issubclass(zisofsmod.ZisofsFormatError, PyCdlibInvalidISO)
    assert pycdlib.PyCdlibZisofsError is PyCdlibZisofsError


# ---------------------------------------------------------------------------
# Blob writer / reader round-trip at the format layer
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('size,shift', [
    (0, 15),
    (1, 15),
    (4095, 15),
    (4096, 15),
    (32767, 15),
    (32768, 15),       # exactly one full block
    (32769, 15),       # one full block + 1 tail byte
    (100000, 15),      # several blocks, many all-zero blocks
    (130000, 15),
    (200000, 16),      # 64 KiB blocks
    (200000, 17),      # 128 KiB blocks
])
def test_blob_roundtrip_various_sizes(size, shift):
    if size == 0:
        data = b''
    elif size < 200000 and size in (100000,):
        data = b'\x00' * size
    else:
        data = bytes((i * 37 + (i >> 3) * 13 + (i >> 12) * 7) & 0xff
                     for i in range(size))
    blob = zisofsmod.build_zisofs_blob(data, block_shift=shift)

    # Header magic and fields.
    assert blob[0:8] == zisofsmod.ZISO_MAGIC
    assert struct.unpack_from('<I', blob, 8)[0] == size
    assert blob[12] == 4
    assert blob[13] == shift

    reader = _reader_for_blob(blob, size, shift)
    assert reader.real_size == size
    # Whole-file read.
    assert reader.read_at(0, size if size else 1) == data
    # Random reads around block boundaries and the tail.
    if size > 1:
        for off in (0, 1, min(4096, size - 1),
                    (1 << shift) - 1, (1 << shift),
                    max(0, size - 4096), max(0, size - 1)):
            n = min(4096, size - off)
            if n <= 0:
                continue
            assert reader.read_at(off, n) == data[off:off + n], (size, shift, off)
    reader.close()


def test_all_zero_blocks_use_zero_pointer_delta():
    data = b'\x00' * 100000
    blob = zisofsmod.build_zisofs_blob(data)
    nblocks = (len(data) + 32767) >> 15
    pointers = struct.unpack_from('<%dI' % (nblocks + 1), blob, 16)
    assert all(p == pointers[0] for p in pointers)
    assert len(blob) == 16 + 4 * (nblocks + 1)
    reader = _reader_for_blob(blob, len(data))
    assert reader.read_at(0, len(data)) == data
    # Handle-style segment reads.
    assert reader.read_at(99990, 20) == b'\x00' * 10
    reader.close()


def test_reader_rejects_bad_magic():
    blob = bytearray(zisofsmod.build_zisofs_blob(b'abc' * 100))
    blob[0:8] = b'\x00' * 8
    reader = _reader_for_blob(bytes(blob), 300)
    with pytest.raises(zisofsmod.ZisofsFormatError, match='magic'):
        reader.read_at(0, 10)
    reader.close()


def test_reader_rejects_out_of_range_pointer():
    data = bytes(range(256)) * 200
    blob = bytearray(zisofsmod.build_zisofs_blob(data))
    struct.pack_into('<I', blob, 16, 0xffffffff)  # first pointer
    reader = _reader_for_blob(bytes(blob), len(data))
    with pytest.raises(zisofsmod.ZisofsFormatError, match='outside the stored'):
        reader.read_at(0, 10)
    reader.close()


def test_reader_rejects_corrupt_block():
    data = bytes((i * 17 + 5) & 0xff for i in range(100000))
    blob = bytearray(zisofsmod.build_zisofs_blob(data))
    # Find the first compressed block start from the table.
    p0 = struct.unpack_from('<I', blob, 16)[0]
    blob[p0 + 2:p0 + 6] = b'\xff\xff\xff\xff'
    reader = _reader_for_blob(bytes(blob), len(data))
    with pytest.raises(zisofsmod.ZisofsFormatError):
        reader.read_at(0, 4096)
    reader.close()


def test_reader_rejects_length_mismatch():
    zf = _zf(32768)
    reader = zisofsmod.ZisofsReader(io.BytesIO(b''), 0, 1000, zf)
    with pytest.raises(zisofsmod.ZisofsFormatError, match='expected 32768'):
        reader._decompress_block(zlib.compress(b'x' * 10), 32768, 0)


def test_reader_rejects_unknown_algorithm():
    zf = pycdlib.rockridge.RRZFRecord()
    zf.new(real_size=10, algorithm=b'xx')
    with pytest.raises(zisofsmod.ZisofsFormatError, match='algorithm'):
        zisofsmod.ZisofsReader(io.BytesIO(b''), 0, 1000, zf)


# ---------------------------------------------------------------------------
# End-to-end PyCdlib mastering / reading
# ---------------------------------------------------------------------------

def _make_mixed_iso(path):
    raw_compressed = bytes((i * 101 + (i >> 4) * 13) & 0xff for i in range(130000))
    raw_zeros = b'\x00' * 100000
    raw_plain = b'plain file contents\n' * 40

    iso = pycdlib.PyCdlib()
    iso.new(interchange_level=3, vol_ident='ZTEST', rock_ridge='1.12')
    iso.add_directory(iso_path='/DIR1', rr_name='dir1')

    src = os.path.join(os.path.dirname(path), 'compressed.bin')
    with open(src, 'wb') as fp:
        fp.write(raw_compressed)
    iso.add_file(src, iso_path='/COMP.BIN;1', rr_name='compressed.bin', zisofs=True)

    iso.add_fp(io.BytesIO(raw_zeros), len(raw_zeros),
               iso_path='/ZEROS.BIN;1', rr_name='zeros.bin', zisofs=True)

    plain_src = os.path.join(os.path.dirname(path), 'plain.txt')
    with open(plain_src, 'wb') as fp:
        fp.write(raw_plain)
    iso.add_file(plain_src, iso_path='/PLAIN.TXT;1', rr_name='plain.txt')

    iso.add_zisofs_file(src, iso_path='/DIR1/COPY.BIN;1', rr_name='copy.bin')
    iso.write(path)
    iso.close()
    return raw_compressed, raw_zeros, raw_plain


def test_pycdlib_write_and_read_mixed(tmpdir):
    iso_path = str(tmpdir.join('mixed.iso'))
    raw_compressed, raw_zeros, raw_plain = _make_mixed_iso(iso_path)

    iso = pycdlib.PyCdlib()
    iso.open(iso_path)
    assert iso.rock_ridge

    # The image physically carries zisofs magic and ZF records.
    blob = open(iso_path, 'rb').read()
    assert zisofsmod.ZISO_MAGIC in blob

    expectations = {
        '/compressed.bin': raw_compressed,
        '/zeros.bin': raw_zeros,
        '/plain.txt': raw_plain,
        '/dir1/copy.bin': raw_compressed,
    }
    for rr_path, expected in expectations.items():
        out = io.BytesIO()
        iso.get_file_from_iso_fp(out, rr_path=rr_path)
        assert out.getvalue() == expected, rr_path

    # Handle-based segmented reads with decompressed length semantics.
    with iso.open_file_from_iso(rr_path='/compressed.bin') as fh:
        assert fh.length() == len(raw_compressed)
        assert fh.read(4096) == raw_compressed[:4096]
        mid = len(raw_compressed) // 2
        fh.seek(mid - 2048)
        assert fh.read(4096) == raw_compressed[mid - 2048:mid + 2048]
        fh.seek(len(raw_compressed) - 4096)
        assert fh.read(4096) == raw_compressed[-4096:]
        # readinto path.
        fh.seek(0)
        buf = bytearray(1024)
        n = fh.readinto(buf)
        assert n == 1024 and bytes(buf) == raw_compressed[:1024]

    with iso.open_file_from_iso(rr_path='/zeros.bin') as fh:
        assert fh.length() == 100000
        fh.seek(99990)
        assert fh.read(20) == b'\x00' * 10  # EOF truncates the request

    # The uncompressed file is served normally.
    with iso.open_file_from_iso(rr_path='/plain.txt') as fh:
        assert fh.read() == raw_plain

    # ISO9660 path lookup also transparently decompresses.
    out = io.BytesIO()
    iso.get_file_from_iso_fp(out, iso_path='/COMP.BIN;1')
    assert out.getvalue() == raw_compressed
    iso.close()


def test_pycdlib_resave_preserves_zisofs(tmpdir):
    first = str(tmpdir.join('first.iso'))
    raw_compressed, _, _ = _make_mixed_iso(first)

    iso = pycdlib.PyCdlib()
    iso.open(first)
    second = str(tmpdir.join('second.iso'))
    iso.write(second)
    iso.close()

    iso2 = pycdlib.PyCdlib()
    iso2.open(second)
    out = io.BytesIO()
    iso2.get_file_from_iso_fp(out, rr_path='/compressed.bin')
    assert out.getvalue() == raw_compressed
    rec = iso2._find_rr_record(b'/compressed.bin')
    assert zisofsmod.zf_record_for(rec.rock_ridge) is not None
    iso2.close()


class _CountingFP:
    mode = 'rb'

    def __init__(self, path):
        self._f = open(path, 'rb')
        self.bytes_returned = 0

    def read(self, size=-1):
        data = self._f.read(size)
        self.bytes_returned += len(data)
        return data

    def seek(self, offset, whence=0):
        return self._f.seek(offset, whence)

    def tell(self):
        return self._f.tell()

    def close(self):
        self._f.close()


def test_random_access_reads_stay_within_byte_budget(tmpdir):
    # 2 MiB raw / 32 KiB blocks with a mix of random and zero regions.
    size = 2 * 1024 * 1024
    data = bytearray()
    state = 99
    for _ in range(size // 32768):
        block = bytearray(32768)
        for i in range(16384):
            state = (state * 1103515245 + 12345) & 0x7fffffff
            block[i] = (state >> 16) & 0xff
        # second half stays zero -> compressible / zero-ish blocks
        data += block
    data = bytes(data[:size])

    iso_path = str(tmpdir.join('budget.iso'))
    src = str(tmpdir.join('big.bin'))
    with open(src, 'wb') as fp:
        fp.write(data)
    iso = pycdlib.PyCdlib()
    iso.new(vol_ident='BUDGET', rock_ridge='1.12')
    iso.add_file(src, iso_path='/BIG.BIN;1', rr_name='big.bin', zisofs=True)
    iso.write(iso_path)
    iso.close()

    counter = _CountingFP(iso_path)
    reader_iso = pycdlib.PyCdlib()
    reader_iso.open_fp(counter)
    fh = reader_iso.open_file_from_iso(rr_path='/big.bin')

    segments = [(0, 4096), (size // 2 - 2048, 4096), (size - 4096, 4096)]
    for off, n in segments:
        fh.seek(off)
        assert fh.read(n) == data[off:off + n]
    # A repeated read is served from the block cache without new source bytes.
    before = counter.bytes_returned
    fh.seek(0)
    assert fh.read(4096) == data[:4096]
    assert counter.bytes_returned == before

    fh.close()
    reader_iso.close()
    counter.close()

    # Metadata + pointer table + a handful of compressed blocks must be far
    # below the 1 MiB indexing budget used by the task scenario (here the file
    # is smaller, so the absolute bound is even tighter).
    assert counter.bytes_returned < 256 * 1024, counter.bytes_returned
