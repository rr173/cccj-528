# Example: Reading and writing zisofs-compressed files

Zisofs is the transparent zlib compression extension used by Rock Ridge
images produced by `mkzftree` + `genisoimage -z`, by the Linux isofs driver,
and by libisofs/xorriso.  A zisofs file is marked with a `ZF` SUSP record in
its directory record; its data consists of a 16-byte header (magic
`37 E4 53 96 C9 DB D6 07`, uncompressed length, header word count, block
size exponent), a table of little-endian block pointers, and independently
zlib-compressed blocks (a zero-length pointer delta means an all-zero
block).  PyCdlib understands this format natively: opening such an image no
longer raises `Unknown SUSP record`, and both extraction and file handles
return *decompressed* bytes with length and seeking measured in the
uncompressed file.

## Reading a zisofs image

No special flag is needed; PyCdlib detects the `ZF` record automatically.

```python
import io

import pycdlib

iso = pycdlib.PyCdlib()
iso.open('zisofs.iso')

# Extract by Rock Ridge path; the bytes written are the original,
# uncompressed file contents.
out = io.BytesIO()
iso.get_file_from_iso_fp(out, rr_path='/documents/report.pdf')
original = out.getvalue()

# Or open a seekable handle and read segments.  tell()/seek()/length() are
# all in decompressed bytes, and only the compressed blocks covering the
# requested ranges are read from the image.
with iso.open_file_from_iso(rr_path='/documents/report.pdf') as fh:
    print(fh.length())          # uncompressed length
    fh.seek(0)
    head = fh.read(4096)        # first 4 KiB
    fh.seek(fh.length() - 4096)
    tail = fh.read(4096)        # last 4 KiB

iso.close()
```

`get_file_from_iso(local_path, rr_path=...)` works the same way and writes
the decompressed bytes straight to a local file.  Files without a `ZF` record
on the same image are read exactly as before; a corrupted zisofs file raises
`pycdlib.PyCdlibZisofsError` (a subclass of `pycdlib.PyCdlibInvalidISO`) when
that file is read, without affecting other files on the same opened image.

Opening and re-saving an existing zisofs image with `iso.write('copy.iso')`
preserves the compressed blobs, the `ZF` records, the Rock Ridge paths, and
the contents; the saved image remains readable by independent zisofs readers
such as xorriso and the Linux kernel.

## Creating a zisofs image

Create a Rock Ridge ISO and pass `zisofs=True` to `add_file` or `add_fp` for
each file that should be compressed.  Compression is chosen per file, so the
same image may mix zisofs files and ordinary files.

```python
import pycdlib

iso = pycdlib.PyCdlib()
iso.new(interchange_level=3, vol_ident='OFFLINE', rock_ridge='1.12')
iso.add_directory(iso_path='/DOCS', rr_name='docs')

# Compressed from a local file (32 KiB blocks by default).
iso.add_file('report.pdf',
             iso_path='/DOCS/REPORT.PDF;1',
             rr_name='report.pdf',
             zisofs=True)

# Compressed from an open binary file object, with 64 KiB blocks.
with open('data.bin', 'rb') as fp:
    iso.add_fp(fp, 64 * 1024 * 1024,
               iso_path='/DATA.BIN;1',
               rr_name='data.bin',
               zisofs=True,
               zisofs_block_shift=16)

# This file stays uncompressed on the same disc.
iso.add_file('README.txt',
             iso_path='/README.TXT;1',
             rr_name='README.txt')

# Convenience wrappers are also available.
iso.add_zisofs_file('notes.txt', iso_path='/NOTES.TXT;1', rr_name='notes.txt')

iso.write('offline.iso')
iso.close()
```

The generated compressed files use the canonical zisofs v1 layout and are
readable by any zisofs-capable Rock Ridge reader (for example
`xorriso -osirrox on -indev offline.iso -extract / extracted/`, or mounting
with the Linux isofs driver).  The directory record length stores the
compressed blob length while the `ZF` record stores the original
uncompressed size, exactly as `mkzftree` + `genisoimage -z` does.
