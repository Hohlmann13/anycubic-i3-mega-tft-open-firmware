# Tests that the fast ways to the bytes on the wire give the same bytes as the
# simple ones: CRC, palettes and the frames of whole pictures.
#
#   python -m unittest discover -s tests -v
import array
import os
import sys
import unittest
from unittest import mock

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _d in ("tools", "pi"):
    sys.path.insert(0, os.path.join(ROOT, _d))

import mel007_host as mh        # noqa: E402


def simple_crc8(data, crc=0):
    """Bit by bit, as in docs/protocol.md."""
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc << 1 ^ 0x107) if crc & 0x80 else crc << 1
    return crc


class CrcTest(unittest.TestCase):
    DATA = np.random.RandomState(0).bytes(3000)

    def test_every_length(self):
        # simple_crc8() is slow, so it goes on from length to length
        for start in (0, 1, 0x80, 0xFF):
            expected = start
            for n in range(1500):
                self.assertEqual(mh.crc8(self.DATA[:n], start), expected, (n, start))
                expected = simple_crc8(self.DATA[n:n + 1], expected)

    def test_every_start_value(self):
        for n in (10, mh.CRC_FOLD, 5 * mh.CRC_PERIOD, 1000):
            for start in range(256):
                self.assertEqual(mh.crc8(self.DATA[:n], start),
                                 simple_crc8(self.DATA[:n], start), (n, start))

    def test_longest_frame(self):
        data = np.random.RandomState(1).bytes(mh.MAX_PAYLOAD + 3)
        self.assertEqual(mh.crc8(data), simple_crc8(data))

    def test_bytes_like_types(self):
        def every_second(data):
            """A view that leaves out the other bytes."""
            return memoryview(bytes(b ^ other for b in data for other in (0, 0xFF)))[::2]

        for n in (50, 2000):
            data = self.DATA[:n]
            for kind in (bytearray, memoryview, every_second, lambda d: array.array("B", d),
                         lambda d: array.array("H", d), lambda d: np.frombuffer(d, np.uint8)):
                like = kind(data)
                self.assertEqual(bytes(like), data)
                self.assertEqual(mh.crc8(like), simple_crc8(data))
                self.assertEqual(bytes(like), data)         # still the same

    def test_without_numpy(self):
        expected = simple_crc8(self.DATA, 7)
        with mock.patch.dict(sys.modules, numpy=None):
            with self.assertRaises(ImportError):
                mh._fold(self.DATA, 7)
            self.assertEqual(mh.crc8(self.DATA, 7), expected)

    def test_update_does_without_numpy(self):
        """It has to work on a system where numpy is missing or broken."""
        longest = 3 + 4 + mh.WRITE_CHUNK        # command, length, address, data
        self.assertLess(longest, mh.CRC_FOLD)
        with mock.patch.object(mh, "_fold", side_effect=AssertionError):
            mh.crc8(self.DATA[:longest])


if __name__ == "__main__":
    unittest.main()
