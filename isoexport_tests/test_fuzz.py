"""Randomized fuzz test: many trees must export and re-open cleanly."""

import os
import random
import sys
import tempfile
import unittest

sys.path.insert(0, "/workspace")
sys.path.insert(0, "/workspace/isoexport_tests")

import imagemaker as im  # noqa: E402
import pycdlib  # noqa: E402

from isoexport import export_batch  # noqa: E402


def _make_tree(rng, depth):
    files = [
        im.FileSpec(
            ("F%d.;1" % k).encode(),
            ("文%d" % k).encode("utf-16-be"),
            chunks=[os.urandom(rng.randint(0, 3000))],
            iso_only=rng.random() < 0.2,
            joliet_only=rng.random() < 0.2,
        )
        for k in range(rng.randint(0, 14))
    ]
    if depth == 0:
        return im.DirSpec(b"", b"", files=files)
    subs = []
    for k in range(rng.randint(0, 4)):
        child = _make_tree(rng, depth - 1)
        child.iso_name = ("D%d" % k).encode()
        child.joliet_name = ("目%d" % k).encode("utf-16-be")
        child.iso_only = rng.random() < 0.2
        child.joliet_only = rng.random() < 0.2
        subs.append(child)
    return im.DirSpec(b"", b"", files=files, subdirs=subs)


class FuzzTest(unittest.TestCase):
    def test_random_trees(self):
        rng = random.Random(2026)
        for trial in range(30):
            with self.subTest(trial=trial):
                tmp = tempfile.mkdtemp(
                    prefix="fuzz_", dir="/workspace/isoexport_testdata"
                )
                tree = _make_tree(rng, depth=3)
                builder, _root, s, e = im.build_batch(0, tree)
                image = os.path.join(tmp, "w.iso")
                out = os.path.join(tmp, "o.iso")
                im.write_image(image, builder.end(), [builder])
                result = export_batch(image, s, e, out)
                self.assertEqual(result.output_bytes % 2048, 0)
                iso = pycdlib.PyCdlib()
                iso.open(out)
                # Both views must be walkable.
                sum(1 for _ in iso.walk(iso_path="/"))
                sum(1 for _ in iso.walk(joliet_path="/"))
                iso.close()


if __name__ == "__main__":
    unittest.main()
