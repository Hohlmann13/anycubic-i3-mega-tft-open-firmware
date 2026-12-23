# Tests for tools/mel007_testpics.py: the pictures have to be what the
# simulator tests and the benchmarks take them for.
import os
import sys
import unittest

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, os.path.join(ROOT, "pi"))

import mel007_host as mh            # noqa: E402
import mel007_screen as ms          # noqa: E402
import mel007_testpics as testpics  # noqa: E402
from mel007_sim import Mel007Sim    # noqa: E402

LANDSCAPE, PORTRAIT = (320, 480), (480, 320)


def encoded_size(picture, pal):
    """Bytes the bridge sends for a picture."""
    device = mh.Mel007(None, ser=Mel007Sim(pal=pal))
    device.pal = pal
    if picture.shape == PORTRAIT:
        picture = ms.rotate_frame(picture, 270)
    return ms.send_rect(device, picture, 0, 0, mh.WIDTH, mh.HEIGHT)


class TestpicsTest(unittest.TestCase):
    def test_shape_and_type(self):
        for size in (LANDSCAPE, PORTRAIT):
            for picture in (testpics.page(0, size), testpics.page(1, size),
                            testpics.label_change(testpics.page(0, size)),
                            testpics.noise(1, size), testpics.solid(0x1234, size),
                            testpics.stripes(size), testpics.checker(size)):
                self.assertEqual((picture.shape, picture.dtype), (size, np.uint16))

    def test_same_arguments_same_picture(self):
        for draw in (testpics.page, testpics.noise):
            np.testing.assert_array_equal(draw(3), draw(3))
            self.assertTrue((draw(3) != draw(5)).any())

    def test_pages_compress_like_real_ones(self):
        # measured on a Raspberry Pi: 14 KB as BLIT_PAL, 29 KB as BLIT_RLE
        for size in (LANDSCAPE, PORTRAIT):
            for n in range(4):
                with self.subTest(size=size, n=n):
                    page = testpics.page(n, size)
                    self.assertAlmostEqual(encoded_size(page, True), 14000, delta=0.2 * 14000)
                    self.assertAlmostEqual(encoded_size(page, False), 29000, delta=0.2 * 29000)

    def test_label_change(self):
        for size in (LANDSCAPE, PORTRAIT):
            page = testpics.page(0, size)
            before = page.copy()
            first, second = testpics.label_change(page, 1), testpics.label_change(page, 2)
            np.testing.assert_array_equal(page, before)     # it returns a copy
            for a, b in ((page, first), (first, second)):
                rows, columns = np.nonzero(a != b)
                self.assertIn(np.ptp(rows) + 1, range(20, 31))
                self.assertIn(np.ptp(columns) + 1, range(80, 101))

    def test_worst_cases(self):
        stripes, checker = testpics.stripes(), testpics.checker()
        self.assertEqual(stripes[:2, :3].tolist(), [[0, 0xFFFF, 0]] * 2)
        self.assertEqual(checker[:2, :3].tolist(), [[0, 0xFFFF, 0], [0xFFFF, 0, 0xFFFF]])
        self.assertGreater(len(np.unique(testpics.noise(1))), 50000)


if __name__ == "__main__":
    unittest.main()
