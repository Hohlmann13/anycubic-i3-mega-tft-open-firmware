# Pictures of the bridge over J1, the serial header. It has no flow control: what
# arrives while the display draws has to fit into its receive buffer of 1 KB, or
# it is lost. So the bridge sends smaller pieces there than over USB.
#
# J1Test runs the real firmware in the chip simulator (see test_firmware.py):
# simulated, no test on the display.
import os
import sys
import unittest

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _d in ("tools", "pi", "tests"):
    sys.path.insert(0, os.path.join(ROOT, _d))

import mel007_host as mh        # noqa: E402
import mel007_screen as ms      # noqa: E402
import mel007_testpics as testpics  # noqa: E402
import test_firmware as firmware  # noqa: E402
from mel007_sim import Mel007Sim  # noqa: E402

W, H = mh.WIDTH, mh.HEIGHT


class Recorder(Mel007Sim):
    """Keeps the frames that it gets."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.sent = []

    def write(self, data):
        self.sent.append(bytes(data))
        return super().write(data)


def connect(crystal=True, **kw):
    """(simulated display, device after its first PING)"""
    sim = Recorder(**kw)
    dev = mh.Mel007(None, ser=sim)
    dev.ping_raw()
    if not crystal:
        dev.flags &= ~mh.FLAG_XTAL
    sim.sent.clear()
    return sim, dev


def sizes(frames):
    """(width, height) of the rectangles of picture frames"""
    return [tuple(np.frombuffer(frame[8:12], "<u2").tolist()) for frame in frames]


class SizeTest(unittest.TestCase):
    def test_full_screen(self):
        for pal in (True, False):
            for usb, crystal, rows in ((True, True, 68), (False, True, 27), (False, False, 1)):
                with self.subTest(pal=pal, usb=usb, crystal=crystal):
                    sim, dev = connect(crystal, usb=usb, pal=pal)
                    for picture in (testpics.page(0), testpics.noise()):
                        ms.send_rect(dev, picture, 0, 0, W, H)
                        np.testing.assert_array_equal(sim.fb, picture)
                        self.assertEqual({h for _, h in sizes(sim.sent[:-1])}, {rows})
                        if not crystal:
                            self.assertLess(max(map(len, sim.sent)), 1000)
                        sim.sent.clear()

    def test_small_areas(self):
        """The limit is one for pixels, not for rows."""
        for width in (1, 7, 100, 479):
            for crystal, limit in ((True, 13000), (False, 480)):
                sim, dev = connect(crystal)
                ms.send_rect(dev, testpics.noise(), 0, 0, width, H)
                pixels = [w * h for w, h in sizes(sim.sent)]
                self.assertEqual(sum(pixels), width * H)
                self.assertLessEqual(max(pixels), limit)
                self.assertGreater(pixels[0], min(limit - width, width * H - 1))

    def test_before_the_first_ping(self):
        """Nobody knows the link yet: as over USB."""
        self.assertEqual(ms.frame_pixels(mh.Mel007(None, ser=Mel007Sim())), ms.FRAME_PIXELS)


def late_details(pixels):
    """The worst picture for a limit: each frame begins with as much of one
    colour as possible, and ends with a row of so many colours that it alone
    takes more bytes than the buffer holds."""
    rows = ms.split_rect(0, 0, W, H, pixels)[0][3]
    picture = testpics.solid(0x1234).copy()
    for y in range(rows - 1, H, rows):
        picture[y] = np.random.RandomState(y).permutation(0x10000)[:W]
    return picture


def moved_down(picture, rows):
    """With a plain area at the top, like a page with little on it."""
    return np.concatenate((np.repeat(picture[-1:, :1], rows * W).reshape(rows, W),
                           picture[:-rows]))


class J1Test(firmware.FirmwareTest):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        firmware.setUpModule()      # only here: SizeTest runs without an image

    def check(self, timing, crystal, pictures):
        """All frames arrive whole, on a display with the real firmware."""
        sim, dev = connect(crystal, pal=True)
        source = ms.ArraySource(None)
        bridge = ms.Bridge(dev, source)
        for source.picture in pictures:
            bridge.update()
        bridge.close()
        result = self.simulate([*sim.sent, firmware.PING], "uart", timing, crystal=int(crystal))
        *answers, ping = result.answers
        self.assertEqual([n for n, got in enumerate(answers) if got.status != 0], [])
        np.testing.assert_array_equal(result.picture, sim.fb)
        self.assertFalse(ping.payload[-1] & mh.FLAG_OVERFLOW)

    def test_pictures(self):
        page = testpics.page(0)
        pictures = [late_details(ms.J1_PIXELS), page, moved_down(page, 40), moved_down(page, 50),
                    testpics.label_change(page), testpics.solid(0), ms.test_pattern()]
        for timing in "calibrated", "no waits", "pessimistic":
            with self.subTest(timing=timing):
                self.check(timing, True, pictures)
        self.check("pessimistic", True, [testpics.noise()])

    def test_without_crystal(self):
        page = testpics.page(0)
        for timing in "calibrated", "pessimistic":
            with self.subTest(timing=timing):
                self.check(timing, False, [moved_down(page, 40), testpics.label_change(page)])
        self.check("pessimistic", False, [testpics.noise()])


if __name__ == "__main__":
    unittest.main()
