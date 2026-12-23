# Offline tests for pi/mel007_screen.py and tools/mel007_host.py against the
# simulated display (tools/mel007_sim.py). No hardware, no X server.
#
#   python -m unittest discover -s tests -v
import contextlib
import io
import os
import struct
import sys
import tempfile
import unittest
from unittest import mock

import numpy as np
import serial

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, os.path.join(ROOT, "pi"))

import mel007_host as mh        # noqa: E402
import mel007_screen as ms      # noqa: E402
from mel007_sim import Mel007Sim  # noqa: E402

W, H = mh.WIDTH, mh.HEIGHT


def rle_decode(data):
    runs = np.frombuffer(data, ms.RUN)
    return np.repeat(runs["c"], runs["n"].astype(np.int64) + 1)


def device(**kw):
    sim = Mel007Sim(**kw)
    return sim, mh.Mel007(None, ser=sim)


class FakeClock:
    """Takes the place of the time module: waiting costs no real time."""

    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now

    time = monotonic

    def process_time(self):
        """A program that computes for a tenth of the time."""
        return self.now / 10

    def sleep(self, seconds):
        self.now += seconds


class RleTest(unittest.TestCase):
    def test_round_trip(self):
        rng = np.random.default_rng(0)
        cases = [
            np.zeros(0, np.uint16),
            np.array([7], np.uint16),
            np.full(256, 3, np.uint16),
            np.full(257, 3, np.uint16),
            np.full(1000, 0xFFFF, np.uint16),
            rng.integers(0, 4, 5000).astype(np.uint16),
            np.repeat(rng.integers(0, 65536, 50), rng.integers(1, 700, 50)).astype(np.uint16),
        ]
        for px in cases:
            data = ms.rle_encode(px)
            self.assertEqual(len(data) % 3, 0)
            runs = np.frombuffer(data, ms.RUN)
            if len(px):
                self.assertTrue((runs["n"].astype(int) + 1 <= 256).all())
            np.testing.assert_array_equal(rle_decode(data), px)

    def test_long_run_is_split(self):
        data = ms.rle_encode(np.full(600, 5, np.uint16))
        runs = np.frombuffer(data, ms.RUN)
        self.assertEqual([int(n) + 1 for n in runs["n"]], [256, 256, 88])


class DirtyRectTest(unittest.TestCase):
    def covered(self, rects, shape):
        m = np.zeros(shape, bool)
        for x, y, w, h in rects:
            self.assertTrue(w > 0 and h > 0 and x + w <= shape[1] and y + h <= shape[0])
            m[y:y + h, x:x + w] = True
        return m

    def test_first_frame_is_full(self):
        cur = np.zeros((H, W), np.uint16)
        self.assertEqual(ms.dirty_rects(None, cur), [(0, 0, W, H)])

    def test_no_change(self):
        cur = np.ones((H, W), np.uint16)
        self.assertEqual(ms.dirty_rects(cur.copy(), cur), [])

    def test_all_changes_covered(self):
        rng = np.random.default_rng(1)
        for _ in range(30):
            a = rng.integers(0, 3, (H, W)).astype(np.uint16)
            b = a.copy()
            for _ in range(rng.integers(1, 8)):
                x, y = rng.integers(0, W - 1), rng.integers(0, H - 1)
                b[y:y + rng.integers(1, 60), x:x + rng.integers(1, 90)] += 1
            rects = ms.dirty_rects(a, b)
            self.assertFalse(((a != b) & ~self.covered(rects, a.shape)).any())

    def test_small_change_gives_small_rect(self):
        a = np.zeros((H, W), np.uint16)
        b = a.copy()
        b[100:110, 200:230] = 1
        self.assertEqual(ms.dirty_rects(a, b), [(200, 100, 30, 10)])


def write_xwd(path, pixels, bpp, masks, little=True, ncolors=0, name=b"Xvfb\0"):
    h, w = pixels.shape
    size = bpp // 8
    stride = (w * size + 3) // 4 * 4
    header_size = 100 + len(name)
    fields = [header_size, 7, 2, 16 if bpp == 16 else 24, w, h, 0,
              0 if little else 1, 32, 0 if little else 1, 32, bpp, stride,
              5 if bpp == 16 else 4, masks[0], masks[1], masks[2],
              6 if bpp == 16 else 8, ncolors, ncolors, w, h, 0, 0, 0]
    order = "<" if little else ">"
    rows = np.zeros((h, stride), np.uint8)
    rows[:, :w * size] = pixels.astype(order + ("u2" if size == 2 else "u4")) \
        .view(np.uint8).reshape(h, w * size)
    with open(path, "wb") as f:
        f.write(struct.pack(">25I", *fields) + name + b"\0" * (12 * ncolors))
        f.write(rows.tobytes())


class XwdTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, "Xvfb_screen0")

    def tearDown(self):
        self.dir.cleanup()

    def check(self, pixels, bpp, masks, little, expect, **kw):
        write_xwd(self.path, pixels, bpp, masks, little, **kw)
        fb = ms.XwdFramebuffer(self.path)
        try:
            self.assertEqual((fb.width, fb.height, fb.bpp), (pixels.shape[1], pixels.shape[0], bpp))
            np.testing.assert_array_equal(fb.frame(), expect)
            self.assertFalse(fb.replaced())
        finally:
            fb.close()

    def test_16bpp(self):
        rng = np.random.default_rng(2)
        px = rng.integers(0, 65536, (H, W)).astype(np.uint16)
        for little in (True, False):
            self.check(px, 16, (0xF800, 0x07E0, 0x001F), little, px)

    def test_32bpp(self):
        rng = np.random.default_rng(3)
        r, g, b = (rng.integers(0, 256, (H, 7)) for _ in range(3))
        px = (r << 16) | (g << 8) | b
        expect = (((r >> 3) << 11) | ((g >> 2) << 5) | (b >> 3)).astype(np.uint16)
        for little in (True, False):
            self.check(px.astype(np.uint32), 32, (0xFF0000, 0x00FF00, 0x0000FF),
                       little, expect, ncolors=256)

    def test_wrong_file(self):
        with open(self.path, "wb") as f:
            f.write(b"\0" * 400)
        with self.assertRaises(ValueError):
            ms.XwdFramebuffer(self.path)

    def test_unfinished_file(self):
        """Xvfb creates the file first and fills it then."""
        write_xwd(self.path, np.zeros((H, W), np.uint16), 16, (0xF800, 0x07E0, 0x001F))
        with open(self.path, "rb") as f:
            whole = f.read()
        files = []

        def recording_open(*args):
            files.append(open(*args))
            return files[-1]

        for part in (b"", whole[:1], whole[:99], bytes(100), bytes(len(whole)),
                     whole[:100], whole[:-1]):
            with open(self.path, "wb") as f:
                f.write(part)
            with mock.patch.object(ms, "open", recording_open, create=True):
                with self.assertRaises(ValueError):
                    ms.XwdFramebuffer(self.path)
            self.assertTrue(files[-1].closed)

    def test_changes_in_the_header(self):
        """A colormap changes visual class and colour count (fields 13 and
        18), another size the width (field 4)."""
        write_xwd(self.path, np.zeros((H, W), np.uint16), 16, (0xF800, 0x07E0, 0x001F))
        fb = ms.XwdFramebuffer(self.path)
        for field, replaced in ((13, False), (18, False), (4, True)):
            with open(self.path, "r+b") as f:
                f.seek(4 * field)
                f.write(b"\1\2\3\4")
            self.assertEqual(fb.replaced(), replaced, field)
        fb.close()

    def test_close_while_a_picture_is_in_use(self):
        write_xwd(self.path, np.zeros((H, W), np.uint16), 16, (0xF800, 0x07E0, 0x001F))
        fb = ms.XwdFramebuffer(self.path)
        view = np.frombuffer(fb.mm, np.uint8)
        fb.close()
        self.assertTrue(fb.f.closed)
        del view
        fb.close()

    def test_fit(self):
        self.assertEqual(ms.fit(np.ones((300, 500), np.uint16)).shape, (H, W))
        small = ms.fit(np.ones((10, 10), np.uint16))
        self.assertEqual((small[:10, :10].all(), small[10:, :].any()), (True, False))


class RotateTest(unittest.TestCase):
    def test_point_matches_frame(self):
        rng = np.random.default_rng(10)
        for rot in ms.ROTATIONS:
            xw, xh = ms.x_size(rot)
            screen = np.arange(xw * xh, dtype=np.uint32).reshape(xh, xw)
            panel = ms.rotate_frame(screen, rot)
            self.assertEqual(panel.shape, (H, W))
            for x, y in [(0, 0), (W - 1, H - 1), (W - 1, 0), (0, H - 1)] + \
                    [tuple(int(v) for v in rng.integers(0, (W, H))) for _ in range(50)]:
                sx, sy = ms.rotate_point(rot, x, y)
                self.assertTrue(0 <= sx < xw and 0 <= sy < xh)
                self.assertEqual(screen[sy, sx], panel[y, x], (rot, x, y))

    def test_bridge_rotated(self):
        for rot in (90, 270):
            sim, dev = device(pal=True)
            dev.ping_raw()
            pic = np.random.default_rng(rot).integers(0, 8, (W, H)).astype(np.uint16) * 4000
            src = ms.ArraySource(pic)                       # portrait 320x480
            samples = [(True, 2048, 2048)] * 4 + [(False, 0, 0)] * 3
            sim.touch_script = iter(samples)
            ptr = ms.NoPointer()
            br = ms.Bridge(dev, src, ms.TouchFilter(ms.Calibration()), ptr, rotate=rot)
            br.update()
            np.testing.assert_array_equal(sim.fb, ms.rotate_frame(pic, rot))
            for _ in samples:
                br.poll_touch(force=True)
            panel = ms.Calibration().apply(2048, 2048)
            self.assertEqual(ptr.events[0], ("down",) + ms.rotate_point(rot, *panel))


class PalEncodeTest(unittest.TestCase):
    def check(self, px):
        data = ms.pal_encode(px)
        np.testing.assert_array_equal(Mel007Sim._pal_decode(data), px)
        return data

    def test_round_trip(self):
        rng = np.random.default_rng(7)
        for _ in range(200):
            n = int(rng.integers(1, 3000))
            ncol = int(rng.integers(1, 400))
            cols = rng.integers(0, 65536, ncol).astype(np.uint16)
            lens = rng.choice([1, 1, 1, 2, 5, 64, 65, 66, 300, 8192, 8193, 8194, 20000], n)
            px = np.repeat(cols[rng.integers(0, ncol, n)], lens)[:int(rng.integers(1, 40000))]
            self.check(px)

    def test_edges(self):
        self.check(np.zeros(1, np.uint16))
        self.check(np.full(W * H, 0x1234, np.uint16))
        self.check(np.arange(1000, dtype=np.uint16))         # > 128 colours: literals
        self.assertEqual(ms.pal_encode(np.zeros(0, np.uint16)), b"\x00")

    def test_text_like_is_small(self):
        rng = np.random.default_rng(8)
        px = rng.choice(np.arange(16, dtype=np.uint16), 10000)   # single pixels
        data = self.check(px)
        self.assertLess(len(data), 10000 + 40)
        self.assertLess(len(data), len(ms.rle_encode(px)) / 2.5)


class BridgeTest(unittest.TestCase):
    def test_pal_firmware(self):
        sim, dev = device(pal=True)
        dev.ping_raw()
        self.assertTrue(dev.pal)
        rng = np.random.default_rng(9)
        src = ms.ArraySource(ms.test_pattern())
        br = ms.Bridge(dev, src)
        br.update()
        np.testing.assert_array_equal(sim.fb, src.picture)
        for _ in range(20):
            x, y = rng.integers(0, W - 50), rng.integers(0, H - 30)
            src.picture = src.picture.copy()
            src.picture[y:y + rng.integers(1, 30), x:x + rng.integers(1, 50)] = \
                rng.choice(np.arange(8, dtype=np.uint16) * 999, (1, 1))
            br.update()
            np.testing.assert_array_equal(sim.fb, src.picture)
        self.assertGreater(sim.frames.get(mh.CMD_BLIT_PAL, 0), 0)

    def test_old_firmware_gets_no_pal(self):
        sim, dev = device()
        dev.ping_raw()
        self.assertFalse(dev.pal)
        ms.Bridge(dev, ms.ArraySource(ms.test_pattern())).update()
        self.assertEqual(sim.frames.get(mh.CMD_BLIT_PAL, 0), 0)

    def test_updates_reach_the_display(self):
        sim, dev = device()
        rng = np.random.default_rng(4)
        img = ms.test_pattern()
        src = ms.ArraySource(img.copy())
        br = ms.Bridge(dev, src)
        self.assertEqual(br.update(), [(0, 0, W, H)])
        np.testing.assert_array_equal(sim.fb, img)
        sent = sim.rx_bytes
        self.assertEqual(br.update(), [])               # nothing changed
        self.assertEqual(sim.rx_bytes, sent)
        for _ in range(20):
            x, y = rng.integers(0, W - 50), rng.integers(0, H - 30)
            src.picture[y:y + rng.integers(1, 30), x:x + rng.integers(1, 50)] = rng.integers(0, 65536)
            br.update()
            np.testing.assert_array_equal(sim.fb, src.picture)
        src.picture = rng.integers(0, 65536, (H, W)).astype(np.uint16)  # noise: raw
        br.update()
        np.testing.assert_array_equal(sim.fb, src.picture)
        self.assertEqual(sim.rle_pixel_errors, 0)
        self.assertGreater(sim.frames.get(mh.CMD_BLIT, 0), 0)
        self.assertGreater(sim.frames.get(mh.CMD_BLIT_RLE, 0), 0)

    def test_small_change_is_cheap(self):
        sim, dev = device()
        src = ms.ArraySource(np.zeros((H, W), np.uint16))
        br = ms.Bridge(dev, src)
        br.update()
        before = sim.rx_bytes
        src.picture = src.picture.copy()
        src.picture[10:20, 10:60] = 0xFFFF
        br.update()
        self.assertLess(sim.rx_bytes - before, 200)

    def test_frames_fit_the_protocol(self):
        img = np.random.default_rng(5).integers(0, 65536, (H, W)).astype(np.uint16)
        sizes = []

        class Recorder:
            def request(self, cmd, payload):
                sizes.append(len(payload))

        ms.send_rect(Recorder(), img, 0, 0, W, H)
        self.assertTrue(all(s <= mh.MAX_PAYLOAD for s in sizes))
        self.assertEqual(sum(s - 8 for s in sizes), 2 * W * H)

    def test_touch_becomes_clicks(self):
        samples = [(False, 0, 0)] * 2 + [(True, 2048, 2048)] * 5 + [(False, 0, 0)] * 3
        sim, dev = device(touch_script=iter(samples))
        ptr = ms.NoPointer()
        br = ms.Bridge(dev, ms.ArraySource(np.zeros((H, W), np.uint16)),
                       ms.TouchFilter(ms.Calibration()), ptr)
        for _ in samples:
            br.poll_touch(force=True)
        kinds = [e[0] for e in ptr.events]
        self.assertEqual(kinds, ["down", "up"])
        self.assertEqual(ptr.events[0][1:], ms.Calibration().apply(2048, 2048))
        br.release()
        self.assertEqual(len(ptr.events), 2)        # nothing left to release

    def test_release_during_a_touch(self):
        for rotate in ms.ROTATIONS:
            sim, dev = device(touch_script=lambda: (True, 1500, 1000))
            ptr = ms.NoPointer()
            br = ms.Bridge(dev, None, ms.TouchFilter(ms.Calibration()), ptr, rotate=rotate)
            for _ in range(3):
                br.poll_touch(force=True)
            br.release()
            br.release()
            self.assertEqual([e[0] for e in ptr.events], ["down", "up"])
            self.assertEqual(ptr.events[0][1:], ptr.events[1][1:])

    def test_release_after_a_failed_click(self):
        """After an error nobody knows whether the button is down."""
        class FailingPointer(ms.NoPointer):
            def event(self, kind, x, y):
                super().event(kind, x, y)
                if kind == self.failing:
                    raise RuntimeError("X server: gone")

        for failing, expected in (("down", ["down", "up"]), ("up", ["down", "up", "up"])):
            samples = [(True, 1500, 1000)] * 3 + [(False, 0, 0)] * 3
            sim, dev = device(touch_script=iter(samples))
            ptr = FailingPointer()
            ptr.failing = failing
            br = ms.Bridge(dev, None, ms.TouchFilter(ms.Calibration()), ptr)
            with self.assertRaises(RuntimeError):
                for _ in samples:
                    br.poll_touch(force=True)
            br.release()                            # does not raise
            self.assertEqual([e[0] for e in ptr.events], expected)

    def test_default_calibration_matches_measurement(self):
        # raw readings of the real panel at the five calibration points
        raw = [(627, 2843), (3186, 2896), (3190, 821), (565.5, 832.5), (1906.5, 1949.5)]
        err = ms.Calibration().errors(raw, ms.CAL_POINTS)
        self.assertLess(max(err), 15)

    def open_with(self, dev):
        orig = mh.Mel007
        try:
            mh.Mel007 = lambda port: dev
            return ms.open_display("sim")
        finally:
            mh.Mel007 = orig

    def test_bootloader_without_firmware(self):
        sim, dev = device()
        sim.bootloader = True                       # APROM empty
        with self.assertRaisesRegex(mh.Mel007Error, "no valid firmware"):
            self.open_with(dev)
        self.assertTrue(sim.bootloader)

    def test_waiting_bootloader_is_left(self):
        sim, dev = device()
        sim.bootloader = True
        sim.aprom[0:8] = struct.pack("<II", 0x20001000, 0xC1)
        _, name = self.open_with(dev)
        self.assertEqual(name, sim.fw_name)
        self.assertFalse(sim.bootloader)

    def test_restart_after_a_hang_is_logged(self):
        sim, dev = device(hang=True)
        logged = []
        with mock.patch.object(ms, "log", logged.append):
            self.open_with(dev)
            self.assertEqual(logged, ["the display restarted by itself after a hang (watchdog)"])
            self.open_with(dev)
        self.assertEqual(len(logged), 1)            # only the first PING says so
        self.assertFalse(sim.hang)

    def test_hang_is_forgotten_after_an_update(self):
        sim, dev = device(hang=True)
        dev.request(mh.CMD_BOOTLOADER)
        self.assertTrue(sim.bootloader)
        sim.bootloader = False                      # as after RUN
        dev.ping()
        self.assertFalse(dev.hang)

    def test_rescue_mode_is_left_alone(self):
        sim, dev = device()
        sim.bootloader = sim.rescue = True
        sim.aprom[0:8] = struct.pack("<II", 0x20001000, 0xC1)
        with self.assertRaisesRegex(mh.Mel007Error, "rescue"):
            self.open_with(dev)
        self.assertTrue(sim.bootloader)
        self.assertNotIn(mh.CMD_RUN, sim.frames)

    def test_flash_from_rescue_mode(self):
        sim, dev = device()
        sim.bootloader = sim.rescue = True
        img = FlashTest.image(None)
        self.assertEqual(dev.flash_firmware(img, log=lambda s: None), sim.fw_name)
        self.assertFalse(sim.rescue)
        self.assertNotIn(mh.CMD_BOOTLOADER, sim.frames)


class TouchTest(unittest.TestCase):
    def test_filter_debounce(self):
        f = ms.TouchFilter(ms.Calibration())
        ev = []
        for s in [(True, 100, 100), (False, 0, 0), (True, 100, 100)]:
            ev += f.feed(*s)
        self.assertEqual(ev, [])                    # single samples ignored
        ev += f.feed(True, 100, 100)
        self.assertEqual([e[0] for e in ev], ["down"])
        for a in range(100, 2000, 200):
            ev += f.feed(True, a, 100)
        self.assertIn("move", [e[0] for e in ev])
        ev += f.feed(False, 0, 0)
        self.assertNotEqual(ev[-1][0], "up")       # one miss is not a release
        ev += f.feed(False, 0, 0)
        self.assertEqual(ev[-1][0], "up")

    def test_filter_ignores_a_finger_that_was_there_before(self):
        on, off = (True, 100, 100), (False, 0, 0)
        for start in ([on] * 5 + [off, on, off, off], [off, off]):
            f = ms.TouchFilter(ms.Calibration(), wait_release=True)
            self.assertEqual([f.feed(*s) for s in start], [[]] * len(start))
            ev = [e for s in [on, on, off, off] for e in f.feed(*s)]
            self.assertEqual([e[0] for e in ev], ["down", "up"])

    def test_median_drops_spike(self):
        f = ms.TouchFilter(ms.Calibration(), smooth=3)
        f.feed(True, 2000, 2000)
        f.feed(True, 2000, 2000)
        ev = f.feed(True, 4000, 0)                  # one wild reading
        self.assertEqual(ev, [])

    @staticmethod
    def panel(x, y):
        """A made-up panel: axes swapped, b mirrored, offsets and noise."""
        a = 300 + y * (3600 / 320)
        b = 3800 - x * (3500 / 480)
        return a, b

    def test_calibration_solve(self):
        raw = [self.panel(x, y) for x, y in ms.CAL_POINTS]
        cal = ms.Calibration.solve(raw, ms.CAL_POINTS)
        self.assertLess(max(cal.errors(raw, ms.CAL_POINTS)), 0.6)
        self.assertEqual(cal.apply(*self.panel(100, 200)), (100, 200))
        self.assertEqual(cal.apply(-5000, -5000)[0] >= 0, True)   # clamped

    def test_calibration_file(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "sub", "cal.json")
            cal, ok = ms.Calibration.load(path)
            self.assertFalse(ok)
            ms.Calibration([[0.1, 0, 1], [0, 0.1, 2]]).save(path, note="x")
            cal, ok = ms.Calibration.load(path)
            self.assertTrue(ok)
            self.assertEqual(cal.apply(100, 100), (11, 12))

    def test_broken_calibration_file(self):
        guess = ms.Calibration().apply(2000, 2000)
        with tempfile.TemporaryDirectory() as d, mock.patch.object(ms, "log") as log:
            path = os.path.join(d, "cal.json")
            self.assertFalse(ms.Calibration.load(path)[1])
            log.assert_not_called()                 # no file is no error
            for content in (
                    "", "{", "[]", "{}", "null", "1", '"matrix"', '{"matrix": null}',
                    '{"matrix": 1}', '{"matrix": "abc"}', '{"matrix": {"a": 1}}',
                    '{"matrix": []}', '{"matrix": [1, 2, 3]}', '{"matrix": [[1, 2], [3, 4]]}',
                    '{"matrix": [[1, 0, 0], [0, 1]]}', '{"matrix": [[1, 0, 0], [0, 1, "x"]]}',
                    '{"matrix": [[1, 0, 0], [0, 1, null]]}', '{"matrix": [[1, 0, 0], [0, 1, NaN]]}',
                    '{"matrix": [[1, 0, 0], [0, 1, -Infinity]]}',
                    '{"matrix": [[1, 0, 0], [0, 1, 1%s]]}' % ("0" * 400),
                    '{"matrix": [[1, 0, 0], [0, 1, 0], [0, 0, 1]]}', "[" * 100000,
                    "\0" * 100, "\xff\xfe"):
                with self.subTest(content=content[:60]):
                    log.reset_mock()
                    with open(path, "w", encoding="latin-1") as f:
                        f.write(content)
                    cal, ok = ms.Calibration.load(path)
                    self.assertFalse(ok)
                    self.assertEqual(cal.apply(2000, 2000), guess)
                    self.assertIn("ignoring", log.call_args.args[0])
            log.reset_mock()
            self.assertFalse(ms.Calibration.load(d)[1])     # a folder
            self.assertIn("ignoring", log.call_args.args[0])

    def test_calibration_is_saved_completely_or_not_at_all(self):
        def disk_full(data, f, **kw):
            f.write('{"matrix": [[')
            raise OSError(28, "No space left on device")

        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "cal.json")
            ms.Calibration([[0.1, 0, 1], [0, 0.1, 2]]).save(path)
            with mock.patch.object(ms.json, "dump", disk_full):
                with self.assertRaises(OSError):
                    ms.Calibration().save(path)
            self.assertEqual(ms.Calibration.load(path)[0].apply(100, 100), (11, 12))
            ms.Calibration([[0.2, 0, 1], [0, 0.2, 2]]).save(path)
            self.assertEqual(ms.Calibration.load(path)[0].apply(100, 100), (21, 22))
            self.assertEqual(os.listdir(d), ["cal.json"])

    def test_calibrate_with_sim(self):
        def script():
            for x, y in ms.CAL_POINTS:
                a, b = self.panel(x, y)
                for i in range(8):
                    yield (True, int(a + (i % 3) - 1), int(b))
                for _ in range(8):
                    yield (False, 0, 0)

        sim, dev = device(touch_script=script())
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "cal.json")
            cal, err = ms.calibrate(dev, path, timeout=5, poll=0)
            self.assertLess(max(err), 1.5)
            self.assertTrue(os.path.exists(path))
        self.assertEqual(len([t for t in sim.texts if "CROSS" in t[2]]), 5)

    def test_wait_tap_ignores_a_tap_that_is_too_short(self):
        for n in range(1, 4):
            short, off = [(True, 1, 1)] * n, [(False, 0, 0)] * 8
            sim, dev = device(touch_script=iter(short + off + [(True, 1000, 2000)] * 4 + off))
            with mock.patch.object(ms, "time", FakeClock()):
                self.assertEqual(ms.wait_tap(dev), (1000, 2000))
                self.assertIsNone(ms.wait_tap(dev))         # no touch at all


class TextTest(unittest.TestCase):
    """Texts on the display. The firmware cuts off what does not fit, and
    its font goes from ' ' to 'Z' (small letters become capitals)."""

    def setUp(self):
        class TickingClock(FakeClock):
            def time(self):
                self.now += 0.001           # demo and pattern divide by times
                return self.now

        self.sim, self.dev = device()
        self.ends, reply = [], self.sim._reply

        def recorded(cmd, status, payload=b""):
            if cmd == mh.CMD_TEXT:          # answers with the end of the text
                self.ends.append(struct.unpack("<H", payload)[0])
            reply(cmd, status, payload)

        self.sim._reply = recorded
        clock = TickingClock()
        for patch in (mock.patch.object(mh, "time", clock),
                      mock.patch.object(ms, "time", clock),
                      mock.patch.object(mh, "Mel007", lambda port: self.dev),
                      mock.patch.object(ms, "log")):
            patch.start()
            self.addCleanup(patch.stop)

    def assert_texts(self, *expected):
        self.assertEqual([t[2] for t in self.sim.texts], list(expected))
        self.assertLessEqual(max(self.ends), W)
        for text in expected:
            self.assertRegex(text.upper(), r"\A[ -Z]+\Z")

    def test_demo(self):
        with contextlib.redirect_stdout(io.StringIO()):
            mh.demo(self.dev)
        self.assert_texts("MEL007 HOST TEST", "BLIT 240 X 120: 1 MS (57600 KB/S)",
                          "FILL 480 X 320: 1 MS", "RLE: 1 MS")

    def test_pattern(self):
        ms.cmd_pattern(ms.make_parser().parse_args(["pattern"]))
        self.assert_texts("MEL007 TEST PATTERN")

    def test_calibrate(self):
        dots = [(100, 200), (0, 0), (W - 1, 0), (0, H - 1), (W - 1, H - 1)]
        taps = [TouchTest.panel(x, y) for x, y in ms.CAL_POINTS + dots]
        self.sim.touch_script = iter(
            [s for a, b in taps for s in [(True, int(a), int(b))] * 8 + [(False, 0, 0)] * 8])
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "cal.json")
            ms.cmd_calibrate(ms.make_parser().parse_args(["calibrate", "--calibration", path]))
            self.assertTrue(ms.Calibration.load(path)[1])
        self.assert_texts(*["TAP THE CROSS (%d/5)" % i for i in range(1, 6)],
                          "MAX ERROR 0 PX. DRAW FOR 15 S")
        for x, y in dots:                   # the finger draws, also at the edge
            self.assertEqual(self.sim.fb[y, x], 0xF800, (x, y))


class FlashTest(unittest.TestCase):
    def image(self, size=7388):
        img = bytearray(np.random.default_rng(6).integers(0, 256, size, dtype=np.uint8))
        img[0:8] = struct.pack("<II", 0x20001000, 0xC1)
        return bytes(img)

    def test_flash_through_bootloader(self):
        sim, dev = device()
        sim.aprom[:] = b"\x00" * len(sim.aprom)     # old firmware, all bits 0
        img = self.image()
        logs = []
        name = dev.flash_firmware(img, log=logs.append)
        self.assertEqual(name, sim.fw_name)
        self.assertFalse(sim.bootloader)
        self.assertEqual(bytes(sim.aprom[:len(img)]), img)
        self.assertIn("verified", logs)
        self.assertEqual(sim.frames[mh.CMD_BOOTLOADER], 1)

    def test_bad_image_refused(self):
        sim, dev = device()
        with self.assertRaises(ValueError):
            dev.flash_firmware(b"\xff" * 1024)
        self.assertFalse(sim.bootloader)

    def test_run_needs_valid_app(self):
        sim, dev = device()
        sim.bootloader = True
        with self.assertRaises(mh.Mel007Error):
            dev.request(mh.CMD_RUN)

    def test_crc_error_reported(self):
        sim, dev = device()
        sim.write(bytes([0xA5, 0x01, 0, 0, 0x55]))
        self.assertEqual(sim.read(6)[2], 1)


class FlippingSim(Mel007Sim):
    """The flash gets one bit wrong, the first time it is written."""

    def __init__(self, addr, bit, **kw):
        super().__init__(**kw)
        self.flip = (addr, bit)

    def _boot(self, cmd, p):
        super()._boot(cmd, p)
        if cmd == mh.CMD_WRITE and self.flip:
            start = struct.unpack_from("<I", p)[0]
            if start <= self.flip[0] < start + len(p) - 4:
                self.aprom[self.flip[0]] ^= self.flip[1]
                self.flip = None


class AbortingSim(Mel007Sim):
    """Everything stops at request number `at`: the request gets lost
    ("before"), is cut off halfway like when the power fails ("during") or
    is done and only the answer gets lost ("after")."""

    def __init__(self, at, how, **kw):
        super().__init__(**kw)
        self.at, self.how = at, how
        self.dead = False

    def write(self, data):
        if not self.dead:
            if self.at != 0:
                self.at -= 1
                return super().write(data)
            self.dead = True
            if self.how == "after":
                super().write(data)
            elif self.how == "during":
                self._half(data[1], data[4:-1])
            self.outbuf.clear()
        raise serial.SerialException("port gone")

    def _half(self, cmd, p):
        if cmd == mh.CMD_ERASE:
            addr, n = struct.unpack("<II", p)
            half = n // 2 // mh.FLASH_PAGE * mh.FLASH_PAGE
            if half:
                self._boot(cmd, struct.pack("<II", addr, half))
        elif cmd == mh.CMD_WRITE:
            self._boot(cmd, p[:4 + max(4, (len(p) - 4) // 8 * 4)])

    def power_cycle(self):
        self.at, self.dead = -1, False
        self.bootloader = not self._app_valid()


class UpdateTest(unittest.TestCase):
    """The bootloader starts whatever has plausible vectors, so a bad or
    unfinished update must never leave any."""

    def setUp(self):
        patch = mock.patch.object(mh, "time", FakeClock())
        patch.start()
        self.addCleanup(patch.stop)

    @staticmethod
    def image(size, seed=0):
        img = bytearray(np.random.default_rng(seed).integers(0, 256, size, dtype=np.uint8))
        pc = 0xC1 if size > 0xC1 else (size - 2) | 1
        img[0:8] = struct.pack("<II", 0x20001000, pc)
        return bytes(img)

    def install(self, sim, img):
        sim.aprom[:len(img)] = img
        self.assertTrue(sim._app_valid())

    def test_order(self):
        sim, dev = device()
        img, logs = self.image(5000), []
        dev.flash_firmware(img, log=logs.append)
        self.assertEqual(logs, ["bootloader: %s" % sim.bl_name, "erased 5120 bytes",
                                "written 5000 bytes", "verified",
                                "running: %s" % sim.fw_name])

    def test_flipped_bit_is_found_and_never_valid(self):
        old, new = self.image(6000, 1), self.image(7388, 2)
        # in the vectors (start address 0xC1 -> 0x81 still looks right), in
        # the rest of the first block, in the middle and in the last block
        for addr, bit in ((4, 0x40), (0, 0x01), (8, 0x01), (255, 0x80), (256, 0x01),
                          (len(new) // 2, 0x10), (len(new) - 1, 0x01)):
            with self.subTest(addr=addr):
                sim = FlippingSim(addr, bit)
                self.install(sim, old)
                dev, logs = mh.Mel007(None, ser=sim), []
                with self.assertRaisesRegex(mh.Mel007Error, "verify failed at"):
                    dev.flash_firmware(new, log=logs.append)
                self.assertIsNone(sim.flip)
                self.assertNotIn("verified", logs)
                self.assertFalse(sim._app_valid())
                self.assertTrue(sim.bootloader)
                self.assertNotIn(mh.CMD_RUN, sim.frames)
                dev.flash_firmware(new, log=logs.append)        # and once more
                self.assertEqual(bytes(sim.aprom[:len(new)]), new)
                self.assertFalse(sim.bootloader)

    def test_aborted_update_is_never_valid_but_incomplete(self):
        old, new = self.image(3000, 3), self.image(2100, 4)
        for how in ("before", "during", "after"):
            left = {"old": 0, "none": 0, "new": 0}
            for at in range(1000):
                sim = AbortingSim(at, how)
                self.install(sim, old)
                try:
                    mh.Mel007(None, ser=sim).flash_firmware(new, log=lambda s: None)
                except (mh.Mel007Error, serial.SerialException):
                    pass
                if not sim.dead:            # went through: every request had its turn
                    break
                with self.subTest(how=how, request=at):
                    if sim._app_valid():
                        found = "old" if sim.aprom[:len(old)] == old else "new"
                        self.assertEqual(sim.aprom[:len(new)], old[:len(new)]
                                         if found == "old" else new)
                    else:
                        found = "none"
                    left[found] += 1
                    sim.power_cycle()
                    mh.Mel007(None, ser=sim).flash_firmware(new, log=lambda s: None)
                    self.assertEqual(sim.aprom[:len(new)], new)
                    self.assertFalse(sim.bootloader)
            self.assertEqual(sim.aprom[:len(new)], new)
            self.assertTrue(all(left.values()), left)

    def test_odd_sizes(self):
        for size in (12, 250, 255, 256, 257, 262, 263, 264, 265, 511, 512, 513, 7389,
                     mh.APROM_SIZE - 1, mh.APROM_SIZE):
            with self.subTest(size=size):
                sim, dev = device()
                sim.aprom[:] = b"\x00" * len(sim.aprom)
                img = self.image(size)
                self.assertEqual(dev.flash_firmware(img, log=lambda s: None), sim.fw_name)
                end = -(-size // mh.FLASH_PAGE) * mh.FLASH_PAGE
                self.assertEqual(sim.aprom[:end], img + b"\xff" * (end - size))
                self.assertFalse(any(sim.aprom[end:]))      # the rest is left alone

    def test_image_the_bootloader_would_not_start(self):
        for pc in (1, 7, 0xC0, 0x8001):
            sim, dev = device()
            with self.assertRaises(ValueError):
                dev.flash_firmware(struct.pack("<II", 0x20001000, pc) + b"\xff" * 1000)
            self.assertFalse(sim.bootloader)


if __name__ == "__main__":
    unittest.main()
