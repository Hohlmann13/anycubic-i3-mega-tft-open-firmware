# Tests that the fast ways to the bytes on the wire give the same bytes as the
# simple ones: CRC, palettes and the frames of whole pictures, also when a
# second thread encodes them.
#
#   python -m unittest discover -s tests -v
import array
import collections
import itertools
import os
import struct
import sys
import threading
import unittest
from unittest import mock

import numpy as np
import serial

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _d in ("tools", "pi"):
    sys.path.insert(0, os.path.join(ROOT, _d))

import mel007_host as mh        # noqa: E402
import mel007_screen as ms      # noqa: E402
import mel007_testpics as testpics  # noqa: E402
from mel007_sim import Mel007Sim  # noqa: E402

W, H = mh.WIDTH, mh.HEIGHT


def simple_crc8(data, crc=0):
    """Bit by bit, as in docs/protocol.md."""
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc << 1 ^ 0x107) if crc & 0x80 else crc << 1
    return crc


def simple_runs(pixels, longest):
    for color, run in itertools.groupby(pixels.tolist()):
        n = len(list(run))
        while n:
            yield color, min(n, longest)
            n -= min(n, longest)


def simple_rle_encode(pixels):
    return b"".join(struct.pack("<BH", n - 1, color) for color, n in simple_runs(pixels, 256))


def simple_pal_encode(pixels):
    runs = list(simple_runs(pixels, 8193))
    counts = collections.Counter(color for color, _ in runs)
    pal = sorted(counts, key=lambda color: (-counts[color], color))[:128]
    index = {color: i for i, color in enumerate(pal)}
    out = bytearray([len(pal)]) + struct.pack("<%dH" % len(pal), *pal)
    for color, n in runs:
        out += (bytes([index[color]]) if color in index
                else b"\xff" + struct.pack("<H", color))
        if n > 65:
            out += struct.pack(">H", 0xC000 | n - 2)
        elif n > 1:
            out.append(0x80 | n - 2)
    return bytes(out)


def simple_frames(shown, picture, pal):
    """The frames for a new picture as the bridge up to 0.4 made them."""
    for x, y, w, h in ms.dirty_rects(shown, picture):
        rows = 65527 // (2 * w)
        for y0 in range(y, y + h, rows):
            pixels = picture[y0:min(y0 + rows, y + h), x:x + w]
            data = (simple_pal_encode if pal else simple_rle_encode)(pixels.reshape(-1))
            cmd = mh.CMD_BLIT_PAL if pal else mh.CMD_BLIT_RLE
            if len(data) >= pixels.nbytes:
                cmd, data = mh.CMD_BLIT, pixels.astype("<u2").tobytes()
            body = struct.pack("<BH4H", cmd, 8 + len(data), x, y0, w, len(pixels)) + data
            crc = 0
            for byte in body:
                crc = mh.CRC_TABLE[crc ^ byte]
            yield b"\xa5" + body + bytes([crc])


class PictureTest(unittest.TestCase):
    def check(self, pixels):
        self.assertEqual(ms.pal_encode(pixels), simple_pal_encode(pixels))
        self.assertEqual(ms.rle_encode(pixels), simple_rle_encode(pixels))

    def test_encoders(self):
        random = np.random.RandomState(2)
        for _ in range(60):
            colors = random.randint(0, 65536, random.choice([1, 5, 127, 128, 129, 200, 5000]))
            runs = colors[random.randint(0, len(colors), random.choice([1, 20, 700, 5000]))]
            lengths = random.choice([1, 1, 1, 2, 3, 64, 65, 66, 67], len(runs))
            lengths[random.randint(0, len(runs), 3)] = random.choice(
                [255, 256, 257, 512, 8192, 8193, 8194, 16386, 20000], 3)
            self.check(np.repeat(runs, lengths).astype(np.uint16))

    def test_both_sides_of_the_limit_for_sorting(self):
        """Many colours are equally frequent there, so their order counts."""
        for n in (ms.PAL_SORT - 1, ms.PAL_SORT, ms.PAL_SORT + 1):
            for colors in (100, 129, 65536):
                self.check((np.arange(n) * 7919 % colors).astype(np.uint16))

    def test_frames_of_pictures(self):
        page = testpics.page(0)
        pressed = page.copy()
        pressed[60:140, 60:180] ^= 0x0841
        pictures = [page, testpics.page(1), page, testpics.label_change(page), page, pressed,
                    testpics.noise()[:, ::-1], testpics.solid(0x1234), testpics.checker(),
                    ms.test_pattern()]
        for pal, ahead in itertools.product((False, True), repeat=2):
            sent = []

            class Recorder(Mel007Sim):
                def write(self, data, sent=sent):
                    assert not self.outbuf, "the answer before was not read"
                    sent.append(bytes(data))
                    return super().write(data)

            device = mh.Mel007(None, ser=Recorder(pal=pal))
            device.pal = pal
            source = ms.ArraySource(None)
            bridge = ms.Bridge(device, source, ahead=ahead)
            shown, size = None, 0
            for i, picture in enumerate(pictures):
                with self.subTest(pal=pal, ahead=ahead, picture=i):
                    sent.clear()
                    source.picture = picture
                    bridge.update()
                    expected = list(simple_frames(shown, picture, pal))
                    self.assertEqual([len(f) for f in sent], [len(f) for f in expected])
                    self.assertEqual(sent, expected)
                    shown = picture
                    # without the sync byte, command, length and CRC
                    size += sum(len(frame) - 5 for frame in expected)
                    self.assertEqual((bridge.stats.updates, bridge.stats.bytes), (i + 1, size))
            bridge.close()


class AheadTest(unittest.TestCase):
    """The second thread of the bridge. A page has five blocks."""

    def setUp(self):
        self.sim = Mel007Sim(pal=True, usb=True)
        self.device = mh.Mel007(None, ser=self.sim)
        self.device.ping_raw()
        self.source = ms.ArraySource(testpics.page(0))
        self.pointer = ms.NoPointer()
        self.stop = False
        self.bridge = ms.Bridge(self.device, self.source, ms.TouchFilter(ms.Calibration()),
                                self.pointer, touch_interval=0, should_stop=lambda: self.stop)
        self.other = self.source.picture ^ 0xFFFF       # every pixel has to change
        self.bridge.shown = self.other
        self.addCleanup(self.bridge.close)
        self.commands = []              # requests, in their order
        self.encoded = []               # (thread, block)
        self.before_request = self.before_encoding = lambda n: None
        request, encode = self.device.request, ms.encode_block

        def recorded_request(cmd, payload=b""):
            self.commands.append(cmd)
            if cmd != mh.CMD_TOUCH:
                self.before_request(len(self.commands) - self.commands.count(mh.CMD_TOUCH))
            return request(cmd, payload)

        def recorded_encode(frame, block, use_pal):
            self.before_encoding(len(self.encoded) + 1)
            self.encoded.append((threading.current_thread(), block))
            return encode(frame, block, use_pal)

        self.device.request = recorded_request
        patch = mock.patch.object(ms, "encode_block", recorded_encode)
        patch.start()
        self.addCleanup(patch.stop)

    def assert_works_again(self):
        """The next update sends everything."""
        self.assertIsNone(self.bridge.shown)
        self.before_request = self.before_encoding = lambda n: None
        self.sim.outbuf.clear()
        self.sim.inbuf.clear()
        self.assertEqual(self.bridge.update(), [(0, 0, W, H)])
        np.testing.assert_array_equal(self.sim.fb, self.source.picture)
        self.bridge.shown = self.other  # for the next error

    def test_next_block_is_encoded_while_one_is_sent(self):
        ready = [threading.Event() for _ in range(7)]
        self.before_encoding = lambda n: ready[n].set()
        self.before_request = lambda n: self.assertTrue(n == 5 or ready[n + 1].wait(10), n)
        self.bridge.update()
        np.testing.assert_array_equal(self.sim.fb, self.source.picture)
        # one frame at a time, and touches in between
        self.assertEqual(self.commands, [mh.CMD_BLIT_PAL, mh.CMD_TOUCH] * 5)

    def test_one_thread_for_all_updates(self):
        for n in range(1, 4):
            self.source.picture = testpics.page(n)
            self.bridge.update()
        threads = {thread for thread, _ in self.encoded}
        self.assertEqual(len(threads), 1)
        self.assertNotIn(threading.current_thread(), threads)
        self.bridge.close()
        self.assertFalse(threads.pop().is_alive())

    def test_no_thread_for_a_single_block(self):
        self.source.picture = testpics.solid(0)
        self.bridge.shown = self.source.picture.copy()
        self.source.picture[100:130, 60:160] = 1
        before = threading.active_count()
        self.assertEqual(self.bridge.update(), [(60, 100, 100, 30)])
        self.assertEqual([thread for thread, _ in self.encoded], [threading.current_thread()])
        self.assertEqual(threading.active_count(), before)

    def test_error_while_encoding(self):
        """Comes out as it is, after the blocks before were sent."""
        for ahead in (True, False):
            if not ahead:
                self.bridge.worker = None
            for error in (MemoryError, ValueError):
                with self.subTest(ahead=ahead, error=error):
                    def fail(n, error=error):
                        if n == 3:
                            raise error("in block 3")

                    self.commands.clear()
                    self.encoded.clear()
                    self.before_encoding = fail
                    with self.assertRaisesRegex(error, "in block 3"):
                        self.bridge.update()
                    self.assertEqual(self.commands, [mh.CMD_BLIT_PAL, mh.CMD_TOUCH] * 2)
                    self.assert_works_again()

    def test_error_while_sending(self):
        for error in (serial.SerialException, mh.Mel007Error, KeyboardInterrupt):
            for block in (1, 3, 5):
                with self.subTest(error=error, block=block):
                    def fail(n, error=error, block=block):
                        if n == block:
                            raise error("block")

                    self.commands.clear()
                    self.before_request = fail
                    with self.assertRaises(error):
                        self.bridge.update()
                    self.assertEqual(self.commands.count(mh.CMD_BLIT_PAL), block)
                    self.assert_works_again()

    def test_stopped_between_blocks(self):
        """What is not encoded yet is not needed any more."""
        go_on = threading.Event()
        self.before_encoding = lambda n: n < 3 or go_on.wait(10)
        shutdown = self.bridge.worker.shutdown

        def shutdown_during_block_3(**options):
            shutdown(**dict(options, wait=False))
            go_on.set()
            shutdown(**options)

        def stop(n):
            self.stop = n == 2

        self.before_request = stop
        self.bridge.worker.shutdown = shutdown_during_block_3
        with self.assertRaises(ms.Stopped):
            try:
                self.bridge.update()
            finally:                    # while Stopped is on its way, like the service
                self.bridge.close()
        self.assertIsNone(self.bridge.shown)
        self.assertEqual(self.commands.count(mh.CMD_BLIT_PAL), 2)
        self.assertLessEqual(len(self.encoded), 3)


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
