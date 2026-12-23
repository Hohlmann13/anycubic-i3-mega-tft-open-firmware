# Tests of the real firmware: mel007.bin runs in the chip simulator
# (tools/chipsim) and gets its frames from the project's own host code.
# Everything here is simulated and does not replace a test on the display.
#
#   MEL007_FW=path          test this image, not firmware/build/mel007.bin
#   MEL007_REQUIRE_FW=1     fail if something is missing, do not skip (CI)
import glob
import hashlib
import os
import re
import struct
import sys
import unittest

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for folder in ("tools", "pi", os.path.join("tools", "chipsim")):
    sys.path.insert(0, os.path.join(ROOT, folder))

import chipsim                      # noqa: E402
import mel007_host as mh            # noqa: E402
import mel007_screen as ms          # noqa: E402
import mel007_testpics as testpics  # noqa: E402
from mel007_sim import Mel007Sim    # noqa: E402

FIRMWARE = os.path.join(ROOT, "firmware")
IMAGE = os.environ.get("MEL007_FW") or os.path.join(FIRMWARE, "build", "mel007.bin")
HANG_IMAGE = os.path.join(os.path.dirname(IMAGE), "mel007_hangtest.bin")
STACK_RESERVE = 256         # bytes that stay free between .bss and the stack
WHITE, RED = 0xFFFF, 0xF800


# ---- what the tests need ----

def unavailable(reason):
    """Skips the test, but in the CI that would hide that nothing is tested."""
    if os.environ.get("MEL007_REQUIRE_FW") == "1":
        raise RuntimeError(reason)
    raise unittest.SkipTest(reason)


def elf_of(image):
    return os.path.splitext(image)[0] + ".elf"


def check_image(image, variable, script):
    """The image has to be there with its ELF file and must not be older than
    its source: the C files in a variable of the Makefile, the linker script
    and all headers. MEL007_FW may name an old image on purpose."""
    for path in (image, elf_of(image)):
        if not os.path.exists(path):
            unavailable("%s is missing: build it with firmware/Makefile or "
                        "firmware/build.ps1" % path)
    if os.environ.get("MEL007_FW"):
        return
    with open(os.path.join(FIRMWARE, "Makefile"), encoding="utf-8") as f:
        names = re.search(r"^%s\s*:=(.*)$" % variable, f.read(), re.M).group(1).split()
    for path in [os.path.join(FIRMWARE, name) for name in names + [script]] \
            + glob.glob(os.path.join(FIRMWARE, "*.h")):
        if os.path.getmtime(path) > os.path.getmtime(image):
            unavailable("%s is newer than %s: rebuild the firmware" % (path, image))


def setUpModule():
    check_image(IMAGE, "FW_SRC", "flash.ld")
    if not chipsim.find_compiler():
        unavailable("no C# compiler for the chip simulator, see tools/chipsim/README.md")


# ---- frames ----

NAMES = {getattr(mh, name): name[4:] for name in dir(mh) if name.startswith("CMD_")}


def frame(cmd, payload=b"", crc_error=0):
    """A frame of the host; with crc_error=1 one bit of the CRC is wrong."""
    body = struct.pack("<BH", cmd, len(payload)) + payload
    return bytes([mh.SYNC_HOST]) + body + bytes([mh.crc8(body) ^ crc_error])


def answer(cmd, status=0, payload=b""):
    """The frame of the display that answers it."""
    body = struct.pack("<BBH", cmd, status, len(payload)) + payload
    return bytes([mh.SYNC_DEV]) + body + bytes([mh.crc8(body)])


def rect(x, y, w, h):
    return struct.pack("<4H", x, y, w, h)


def fill(x, y, w, h, color):
    return frame(mh.CMD_FILL, struct.pack("<5H", x, y, w, h, color))


def beep(ms, hz):
    return frame(mh.CMD_BEEP, struct.pack("<2H", ms, hz))


def text(x, y, scale, string, color=WHITE, background=0):
    return frame(mh.CMD_TEXT,
                 struct.pack("<HHBHH", x, y, scale, color, background) + string)


def pixels_of(request):
    """How many pixels a frame with a rectangle draws."""
    _, _, w, h = struct.unpack_from("<4H", request, 4)
    return w * h


def describe(request):
    """A frame in words, for messages."""
    name = NAMES.get(request[1], "command %02X" % request[1])
    if len(request) > 12 and (name.startswith("BLIT") or name == "FILL"):
        name += " x=%d y=%d w=%d h=%d" % struct.unpack_from("<4H", request, 4)
    return "%s, %d bytes" % (name, len(request))


PING = frame(mh.CMD_PING)
CLEAR = fill(0, 0, mh.WIDTH, mh.HEIGHT, 0)
# After a restart USB is there before the start screen; until the start beep is over
RESTARTED = chipsim.Request(timeout_ms=350)


# ---- tests ----

class FirmwareTest(unittest.TestCase):
    """Base class with what every run has to fulfil, whatever the host sends."""
    maxDiff = None
    image = IMAGE

    def simulate(self, requests, model="pc", timing="calibrated", resets=(), **options):
        result = chipsim.run(self.image, requests, model, timing, **options)
        self.assertSound(result, resets=resets)
        return result

    def assertSound(self, result, waits=True, resets=()):
        """waits=False: the host has sent the next frame before the answer, so
        the firmware may already draw again when the answer arrives. resets:
        who has to start the chip again, and from where."""
        self.assertIsNone(result.error)
        self.assertEqual([(reset.by, reset.to) for reset in result.resets], list(resets))
        self.assertEqual([text for text in result.violations
                          if waits or "still selected after an answer" not in text], [])
        self.assertEqual(result.ignored_writes, [])
        self.assertEqual(result.risky_writes, [])
        self.assertEqual(result.uart_overruns, 0)
        self.assertEqual(result.pixels_outside, 0)
        free = result.stack_low - chipsim.Elf(elf_of(self.image)).symbols["_ebss"]
        self.assertGreaterEqual(free, STACK_RESERVE,
                                "the stack comes too close to the variables")

        # What the controller of a real panel does with such a window is unknown
        self.assertEqual(result.bad_window_count, 0, result.bad_windows)
        self.assertQuiet(result)

    def assertQuiet(self, result):
        """Only the start, a restart and BEEP make a noise, and at the end the
        buzzer is off and its pin a GPIO again: left on, a current would flow
        through it all the time. So a run has to wait for its last tone."""
        self.assertTrue(result.buzzer_start)            # pulled up until the firmware starts
        if not result.resets or result.resets[-1].to != "LDROM":    # else it is pulled up again
            self.assertFalse(result.buzzer_on, "the buzzer stays on")
            self.assertEqual(result.ports["A"].function & 1 << 12, 0, "PA12 stays with the PWM")
        beeps = [got for got in result.answers if got.command == mh.CMD_BEEP]
        for tone in result.tones[1:]:                   # it starts low for up to 5 ms
            self.assertTrue(any(got.start_ms < tone.start_ms < got.start_ms + got.ms + 5.1
                                for got in beeps)
                            # the pin is pulled up for a moment, maybe right after a
                            # tone, and then comes the same beep as after power-on
                            or any(reset.ms - 5 < tone.start_ms
                                   < reset.ms + result.tones[0].start_ms + 30
                                   for reset in result.resets), "%s without BEEP" % (tone,))

    def assertPing(self, raw, flags):
        """raw is a whole answer to PING with exactly these flags, and with
        FLAG_TONE, which is always set."""
        self.assertRegex(raw, rb"(?s)^\x5a\x01\x00..MEL007-FW [ -~]+\0..$")
        self.assertEqual(raw, answer(mh.CMD_PING, 0, raw[5:-1]))
        self.assertEqual("%#04x" % raw[-2], "%#04x" % (flags | mh.FLAG_TONE))


def random_updates(picture, count):
    """Pictures of which each differs from the one before in one rectangle."""
    random = np.random.RandomState(1)
    for n in range(count):
        w, h = (random.randint(1, limit + 1)
                for limit in ((480, 320), (60, 60), (480, 3), (3, 320))[n % 4])
        x, y = random.randint(481 - w), random.randint(321 - h)
        kind = n // 4 % 4
        if kind == 0:
            content = random.randint(0, 65536, (h, w))
        elif kind == 1:                                 # more than the palette holds
            content = random.choice(random.randint(0, 65536, 200), (h, w))
        elif kind == 2:
            content = random.randint(0, 2, (h, w)) * WHITE
        else:
            content = random.randint(0, 65536)
        picture = picture.copy()
        picture[y:y + h, x:x + w] = content
        yield picture


class PictureTest(FirmwareTest):
    """Pictures from the bridge, on every link and in every encoding."""

    RUNS = [("pal", "pc", "calibrated"), ("pal", "pi", "calibrated"),
            ("pal", "uart", "calibrated"), ("pal", "pc", "no waits"),
            ("pal", "pc", "pessimistic"),
            ("rle", "pi", "calibrated"), ("rle", "uart", "calibrated"),
            ("rle", "pc", "no waits"),
            ("raw", "pi", "calibrated"), ("raw", "uart", "calibrated"),
            ("raw", "pc", "no waits")]

    # Limits for the panel bus in CPU cycles of 20.8 ns, see WR_HOLD() in
    # panel.h. The controller of the panel is unknown, so no data sheet allows
    # less. They have to hold without any wait states, which is faster than the
    # chip can be.
    LIMITS = {"low": 3, "high": 2, "period": 5, "setup": 3, "hold": 3,
              "select_setup": 3, "select_hold": 3}

    @classmethod
    def setUpClass(cls):
        cls.frames = {encoding: cls.frames_for(encoding) for encoding in ("pal", "rle", "raw")}
        jobs = {run: ((IMAGE, [request for request, _ in cls.frames[run[0]]] + [PING],
                       *run[1:]), {}) for run in cls.RUNS}
        cls.results = chipsim.run_all(jobs)

    @staticmethod
    def frames_for(encoding):
        """[(frame, picture_crc after it)], starting with a black screen"""
        pictures = [ms.test_pattern(), testpics.stripes(), testpics.noise(1)]
        if encoding != "raw":           # 307 KB for each picture
            page = testpics.page(2)
            pictures += [testpics.checker(), testpics.solid(0xF81F), testpics.page(0),
                         testpics.page(1), page, testpics.label_change(page)]
            pictures += random_updates(pictures[-1], 60)
        return [(CLEAR, chipsim.picture_crc(testpics.solid(0)))] \
            + sum(chipsim.bridge_frames(pictures, encoding), [])

    def test_pictures_are_exact(self):
        start = self.simulate([]).pixels
        for run, result in self.results.items():
            with self.subTest(run):
                self.assertSound(result)
                self.check(self.frames[run[0]], result, *run[1:])
                # Pixels that are too many start again at the top of the
                # rectangle, where the picture does not always show them.
                self.assertEqual(result.pixels - start,
                                 sum(pixels_of(request) for request, _ in self.frames[run[0]]))
                # 0x02 would be a receive overflow, 0x08 is the USB host
                self.assertPing(result.answers[-1].raw, 0x21 if run[1] == "uart" else 0x29)

    def test_usb_is_not_slower(self):
        # raw pixels on a Raspberry Pi 3: 109 KB/s on the display (docs/protocol.md)
        frames = [request for request, _ in self.frames["raw"]]
        answers = self.results["raw", "pi", "calibrated"].answers
        ms = answers[len(frames)].start_ms - answers[1].start_ms        # without CLEAR and PING
        self.assertGreater(sum(map(len, frames[1:])) / ms, 100)

    def check(self, frames, result, *run):
        for n, ((request, crc), got) in enumerate(zip(frames, result.answers)):
            self.assertEqual(got.raw, answer(request[1]), "frame %d: %s" % (n, describe(request)))
            if got.picture_crc != crc:
                requests = [request for request, _ in frames[:n + 1]]
                self.fail("frame %d: %s: %s" % (n, describe(request),
                                                self.difference(requests, *run)))

    @staticmethod
    def difference(requests, *run):
        """What is wrong on the panel after these requests."""
        shown = chipsim.run(IMAGE, requests, *run).picture
        display = Mel007Sim(pal=True)
        display.write(b"".join(requests))
        y, x = np.nonzero(shown != display.fb)
        return "%d pixels are wrong, x %d-%d, y %d-%d, the first is %04X instead of %04X" % (
            len(x), x.min(), x.max(), y.min(), y.max(), shown[y[0], x[0]],
            display.fb[y[0], x[0]])

    def test_bus_timing(self):
        for timing in "calibrated", "no waits":
            with self.subTest(timing):
                shortest = self.shortest_times(timing)
                self.assertLessEqual({"commands", "start screen", "FILL", "TEXT", "BLIT",
                                      "BLIT_RLE", "BLIT_PAL"}, set(shortest))
                too_short = {what for what, times in shortest.items()
                             for field, limit in self.LIMITS.items()
                             if getattr(times, field) < limit}
                self.assertEqual(too_short, set(), shortest)

    def shortest_times(self, timing):
        """{what the firmware writes to the panel: BusTiming}"""
        others = [CLEAR, fill(479, 319, 1, 1, 0xA5A5), fill(7, 7, 2, 1, WHITE),
                  text(3, 5, 1, b"Hello 12"), text(100, 200, 4, b"%-/?", 0xA5A5, 0x5A5A),
                  frame(mh.CMD_RAW, b"\x36\x28"), frame(mh.CMD_RAW, bytes(64))]
        runs = [(others, self.simulate(others, timing=timing))]
        runs += [([request for request, _ in self.frames[run[0]]], result)
                 for run, result in self.results.items() if run[2] == timing]
        shortest = {}
        for requests, result in runs:
            times = [("commands", result.start_commands), ("start screen", result.start_pixels)]
            for request, got in zip(requests, result.answers):
                times += [("commands", got.commands), (NAMES[request[1]], got.pixels)]
            for what, time in times:
                if time.low is not None:
                    shortest[what] = shortest.get(what, chipsim.BusTiming()) + time
        return shortest


class CommandTest(FirmwareTest):
    """What the pictures do not reach."""

    def test_start_screen(self):
        result = self.simulate([])
        self.assertTrue(result.panel_on)
        self.assertEqual((result.panel_format, result.panel_madctl), (0x55, 0x28))
        bars = [WHITE, 0xFFE0, 0x07FF, 0x07E0, 0xF81F, RED, 0x001F, 0]
        np.testing.assert_array_equal(result.picture[290:], np.tile(np.repeat(bars, 60), (30, 1)))
        np.testing.assert_array_equal(result.picture[:12, 468:], RED)
        np.testing.assert_array_equal(result.picture[:8, :468], 0x001F)

    def test_pins(self):
        """What the pins do between two commands, see docs/hardware.md. mode has
        two bits for each pin: 0 input, 1 output, 3 weak pull-up."""
        ports = self.simulate([PING, CLEAR]).ports      # black: the data lines are low
        unused = chipsim.Port(0xFFFFFFFF, input_off=0, output=0xFFFF, mask=0, function=0)
        self.assertEqual(ports, {
            # D4 to D11, D13 to D15; PA12, the buzzer, is off; PA0 and PA2 pull
            # one layer of the touch foil down, PA1 and PA3 listen to the other.
            # The mask protects these five from the pixels.
            "A": chipsim.Port(0x55555511, input_off=0, output=0x000A, mask=0x100F, function=0),
            # D0 to D3, D12, WR; PB4 and PB5 are the UART. Nobody knows what PB8
            # is for, so it stays as the chip starts it.
            "B": chipsim.Port(0x7DFFFF55, input_off=0, output=0xEFF0, mask=0, function=0x30),
            "C": unused._replace(mode=0xFFFF5FFF),      # RS and CS, both high
            "D": unused, "E": unused})

    def test_touch_draws_until_the_host_comes(self):
        finger = [chipsim.Request(touch=touch, timeout_ms=60)
                  for touch in ((596, 2870), (3188, 827), (4095, 0))]
        before, after = self.simulate([]).picture, self.simulate(finger).picture
        y, x = np.nonzero((after == RED) & (before != RED))
        boxes = {(px // 4 * 4, py // 4 * 4) for px, py in zip(x.tolist(), y.tolist())}
        self.assertEqual(boxes, {(40, 40), (440, 280), (476, 316)})
        with_host = self.simulate([PING, chipsim.Request(touch=(596, 2870), timeout_ms=60)])
        np.testing.assert_array_equal(with_host.picture, before)

    def test_touch_values(self):
        fingers = [(596, 2870), (3188, 827), (0, 4095), (4095, 0), (1, 2), None, (2048, 2047)]
        for model in "pc", "uart":
            result = self.simulate([chipsim.Request(frame(mh.CMD_TOUCH), touch=finger)
                                    for finger in fingers], model)
            for finger, got in zip(fingers, result.answers):
                self.assertEqual(struct.unpack("<BHH", got.payload),
                                 (1, *finger) if finger else (0, 0, 0))

    def test_touch_settling_time(self):
        """How accurate the touch is was measured on the display with four
        pauses of about 0.3 ms. The simulator has ideal layers, so nothing but
        this test notices when one is missing or gets shorter."""
        requests = [PING, frame(mh.CMD_TOUCH),
                    chipsim.Request(frame(mh.CMD_TOUCH), touch=(1000, 2000))]
        for model, options in ("pc", {}), ("uart", {"crystal": 0}):
            with self.subTest(model=model, **options):
                ping, up, down = self.simulate(requests, model, **options).answers
                # on the UART the longer answer to PING takes 0.01 ms per byte
                extra = 0.01 * (len(ping.raw) - len(up.raw)) if model == "uart" else 0
                first = up.ms - ping.ms + extra
                self.assertTrue(0.25 < first < 0.4, first)
                # the other three only follow when the screen is pressed
                self.assertTrue(3 * 0.32 < down.ms - up.ms < 3 * 0.4, down.ms - up.ms)

    def test_text(self):
        letter = np.array([[c == "#" for c in row] for row in (
            "####  ",
            "#   # ",
            "#   # ",
            "####  ",
            "# #   ",
            "#  #  ",
            "#   # ",
            "      ")])
        result = self.simulate([CLEAR, text(100, 40, 2, b"rR", 0x1234, 0x5678)])
        expected = testpics.solid(0).copy()
        expected[40:56, 100:124] = np.where(np.kron(np.tile(letter, 2), np.ones((2, 2))),
                                            0x1234, 0x5678)
        np.testing.assert_array_equal(result.picture, expected)
        self.assertEqual(result.answers[1].payload, struct.pack("<H", 124))

    def test_fill_draws_each_pixel_once(self):
        # the picture would not show pixels that are too many
        fills = [fill(3, 5, w, h, RED) for h in (1, 2) for w in range(1, 21)] + [CLEAR]
        start = self.simulate([]).pixels
        self.assertEqual(self.simulate(fills).pixels - start, sum(map(pixels_of, fills)))

    def test_fill_is_not_slower(self):
        # 25 ms simulated; up to 0.4.0 it was 42 ms, like on the display
        # (docs/protocol.md, "Measurements", and test_chipsim.py)
        self.assertLess(self.simulate([CLEAR]).answers[0].ms, 28)

    def test_without_crystal(self):
        # only the UART works then, from the RC oscillator
        result = self.simulate([PING, fill(0, 0, 480, 320, 0x1234), PING], "uart", crystal=0)
        self.assertPing(result.answers[0].raw, 0x20)
        self.assertPing(result.answers[2].raw, 0x20)
        np.testing.assert_array_equal(result.picture, 0x1234)

    def test_uart_has_no_flow_control(self):
        """Of the frames that docs/protocol.md recommends for J1 nothing gets
        lost. When a larger one loses bytes, the next PING says so, once."""
        short = one_color(320, 900)
        self.assertLess(len(short), 1000)
        flat = [one_color(31, dots) for dots in (900, 1200, 1500, 2000, 4000)]
        for timing, crystal, frames in (("calibrated", 1, flat + [short]),
                                        ("pessimistic", 1, flat + [short]),
                                        ("pessimistic", 0, [short])):
            with self.subTest(timing=timing, crystal=crystal):
                result = self.simulate(frames + [PING], "uart", timing, crystal=crystal)
                self.assertEqual([got.status for got in result.answers], [0] * (len(frames) + 1))
                self.assertPing(result.answers[-1].raw, 0x20 | crystal)
        lost, first, second, filled = self.simulate(
            [chipsim.Request(one_color(320, 4000), timeout_ms=500), PING, PING, CLEAR],
            "uart").answers
        self.assertEqual(lost.raw, b"")
        self.assertPing(first.raw, 0x23)
        self.assertPing(second.raw, 0x21)
        self.assertEqual(filled.picture_crc, chipsim.picture_crc(testpics.solid(0)))

    def test_bootloader_command(self):
        for model, payload in ("pc", b""), ("uart", b""), ("pc", bytes(64)):
            result = self.simulate([frame(mh.CMD_BOOTLOADER, payload), chipsim.Request(timeout_ms=5)],
                                   model, resets=[("firmware", "LDROM")])
            self.assertEqual(result.answers[0].raw, answer(mh.CMD_BOOTLOADER))
            # an update takes longer than the time-out of the watchdog
            self.assertFalse(result.resets[0].watchdog_on)
            # tells the bootloader to stay (BOOT_MAGIC_STAY in nuc120.h)
            self.assertEqual(result.sram[0xFF8:0xFFC], struct.pack("<I", 0x4D454C42))

    def test_restart_with_interrupts(self):
        """An interrupt between the three writes to REGWRPROT voids them. The
        start of the bootloader must not depend on when SysTick comes."""
        result = self.simulate([frame(mh.CMD_BOOTLOADER), chipsim.Request(timeout_ms=5)],
                               tick_after_write=0x50000100, resets=[("firmware", "LDROM")])
        self.assertEqual(result.reset_to, "LDROM")

    def test_usb_descriptors(self):
        control = {request: bytes.fromhex(reply) for request, reply
                   in self.simulate([PING]).control.items() if reply != "STALL"}
        device = control["8006000100001200"]
        self.assertEqual((len(device), struct.unpack_from("<HH", device, 8)), (18, (0x1209, 1)))
        configuration = control["800600020000ff00"]
        self.assertEqual(struct.unpack_from("<H", configuration, 2)[0], len(configuration))
        # Linux sets the line coding and reads it back
        self.assertEqual(control["a121000000000700"], struct.pack("<IBBB", 1000000, 0, 0, 8))


class LinkTest(FirmwareTest):
    """Computers that are faster, slower or stranger than the models of the PC
    and the Pi: every byte arrives once, and nothing gets stuck."""

    TIMINGS = [
        {"gap": 0, "nak": 0}, {"gap": 0, "nak": 100}, {"gap": 50, "nak": 1000},
        {"gap": 0, "packet": 1}, {"packet": 7, "nak": 1000}, {"gap": 0, "packet": 63},
        {"gap": 0, "repeat": 2}, {"gap": 0, "empty": 2},
        {"gap": 10, "nak": 300, "packet": 50, "repeat": 3, "empty": 5},
        {"gap": 0, "control_noise": 1000}, {"nak": 1000, "packet": 9, "control_noise": 1000},
    ]

    def test_any_timing(self):
        page = testpics.page(0)
        frames = [(CLEAR, chipsim.picture_crc(testpics.solid(0)))] \
            + sum(chipsim.bridge_frames([page, *random_updates(page, 8)]), [])
        requests = [request for request, _ in frames]
        for number, result in chipsim.run_all({
                n: ((IMAGE, requests, "pc"), options)
                for n, options in enumerate(self.TIMINGS)}).items():
            with self.subTest(self.TIMINGS[number]):
                self.assertSound(result)
                self.assertEqual([got.raw for got in result.answers],
                                 [answer(request[1]) for request in requests])
                self.assertEqual([got.picture_crc for got in result.answers],
                                 [crc for _, crc in frames])
                # the same request always got the same reply
                self.assertEqual(set(result.transfers), set(result.control.items()))

    def test_many_frames_at_once(self):
        """The host does not wait for the answers. While the screen is filled,
        the receive ring gets full and a packet has to wait, and then frames
        end at every possible place."""
        random = np.random.RandomState(1)
        picture, frames = testpics.solid(0).copy(), [CLEAR]
        for _ in range(60):
            w, h = random.randint(1, 12, 2)
            x, y = random.randint(400), random.randint(300)
            picture[y:y + h, x:x + w] = pixels = random.randint(0, 65536, (h, w))
            frames.append(frame(mh.CMD_BLIT, rect(x, y, w, h) + pixels.astype("<u2").tobytes()))
        # every pause takes at least one answer
        requests = [b"".join(frames)] + [chipsim.Request(timeout_ms=20)] * len(frames)
        for model in "pc", "pi":
            with self.subTest(model):
                result = chipsim.run(IMAGE, requests, model)
                self.assertSound(result, waits=False)
                self.assertGreater(result.naks, 0)
                self.assertEqual(b"".join(got.raw for got in result.answers),
                                 b"".join(answer(request[1]) for request in frames))
                np.testing.assert_array_equal(result.picture, picture)

    def test_interrupted(self):
        """The host resets the bus or configures the display again in the
        middle of a frame, or bytes come over the UART at the same time. That
        frame is lost, the next one works."""
        pattern = ms.test_pattern()
        good = [request for request, _ in chipsim.bridge_frames([pattern])[0]]
        noise = chipsim.bridge_frames([testpics.noise(1)], "raw")[0][-1][0]
        events = [{"uart_noise": count} for count in (1, 100, 5000, 20000)]
        # 15 packets fit into the receive ring while the screen is filled, the
        # 16th has to wait in the USB controller
        events += [{event: packets} for event in ("reset_after", "configure_after")
                   for packets in (1, 2, 15, 16, 17, 100, 101)]
        events = [(CLEAR + noise, event) for event in events]
        # A short last packet and the new configuration are both there before
        # the firmware has copied the packet in front of them.
        events += [((CLEAR + noise)[:8 * 64 + size], {"gap": 0, "configure_after": 9})
                   for size in (1, 2, 4, 8)]
        # the display is quiet again when the PING comes
        rest = [chipsim.Request(timeout_ms=350)] * 3 + [PING] + good
        jobs = {(model, n): ((IMAGE, [first] + rest, model), event)
                for n, (first, event) in enumerate(events) for model in ("pc", "pi")}
        for (model, n), result in chipsim.run_all(jobs).items():
            first, event = events[n]
            with self.subTest(model=model, bytes=len(first), **event):
                self.assertSound(result, waits=False)
                ping = result.answers[4].raw
                # nothing holds the UART back when the ring is full
                lost = ping[-2] & 0x02 if "uart_noise" in event else 0
                self.assertPing(ping, 0x29 | lost)
                np.testing.assert_array_equal(result.picture, pattern)

    def test_empty_packet_is_not_a_byte(self):
        """The answer goes to the link the last byte came from."""
        # 4 bytes over USB, one over the UART, an empty packet
        result = self.simulate([PING], packet=4, gap=5000, uart_noise=1, empty=2,
                               configure_after=2)
        self.assertEqual(result.packets, 2)
        last_from_usb = chipsim.Elf(elf_of(IMAGE)).symbols["rx_from_usb"] - 0x20000000
        self.assertEqual(result.sram[last_from_usb], 0)

    def test_repeated_usb_packets(self):
        """A computer that misses an ACK sends its packet again. Taken for a new
        one it would shift the rest of the frame."""
        requests = [request for request, _ in chipsim.bridge_frames([testpics.page(0)])[0]
                    + chipsim.bridge_frames([testpics.noise(1)], "raw")[0]]
        result = self.simulate(requests, repeat=5)
        self.assertEqual([got.raw for got in result.answers], [answer(r[1]) for r in requests])
        np.testing.assert_array_equal(result.picture, testpics.noise(1))

    def test_nobody_reads_the_answers(self):
        """The display gives up an answer after 100 ms and goes on."""
        requests = [chipsim.Request(PING, timeout_ms=1),
                    chipsim.Request(fill(0, 0, 480, 320, RED), timeout_ms=300)]
        result = self.simulate(requests, fetch=5e6)     # the first one would be read after 5 s
        self.assertEqual([got.raw for got in result.answers], [b"", b""])
        np.testing.assert_array_equal(result.picture, RED)

    def test_overflow_is_reported(self):
        """All other tests rely on this flag of PING. The UART has no flow
        control: what comes during a FILL has to fit into 1 KB, and even the
        fastest FILL of the whole screen takes longer than 1024 bytes."""
        requests = [CLEAR + bytes(5000), PING, PING]
        first, *pings = self.simulate(requests, "uart").answers
        self.assertEqual(first.raw, answer(mh.CMD_FILL))
        for got, flags in zip(pings, (0x23, 0x21)):     # reported once
            self.assertPing(got.raw, flags)
        first, *pings = self.simulate(requests).answers
        self.assertEqual(first.raw, answer(mh.CMD_FILL))
        for got in pings:                               # USB makes the computer wait
            self.assertPing(got.raw, 0x29)


class WatchdogTest(FirmwareTest):
    """The watchdog must not restart a display that works."""
    # Its oscillator may be 50 % too fast: the time-out is 4.37 s then.
    FASTEST, TIMEOUT_MS = 15000, 65536 / 15

    def assertNeverRestarts(self, *cases, waits=True, **options):
        """cases: (requests, all answers to them, model)"""
        jobs = {n: ((IMAGE, requests + [PING], model), {"slow_clock": self.FASTEST, **options})
                for n, (requests, _, model) in enumerate(cases)}
        for n, result in chipsim.run_all(jobs).items():
            _, wanted, model = cases[n]
            with self.subTest(case=n, model=model):
                self.assertSound(result, waits)
                self.assertTrue(result.watchdog_on)
                *answers, ping = result.answers
                self.assertEqual(b"".join(got.raw for got in answers), wanted)
                self.assertPing(ping.raw, 0x21 if model == "uart" else 0x29)
                self.assertGreater(ping.start_ms - answers[0].start_ms, 1.2 * self.TIMEOUT_MS)

    def test_quiet_display(self):
        """Nobody ever came, or the host is gone, also in the middle of a frame."""
        silence = chipsim.Request(timeout_ms=6000)
        half = fill(0, 0, 9, 9, RED)[:7]
        self.assertNeverRestarts(([silence], b"", "pc"), ([silence], b"", "uart"),
                                 ([CLEAR, silence], answer(mh.CMD_FILL), "pc"),
                                 ([CLEAR + half, silence], answer(mh.CMD_FILL), "pc"))

    def test_slow_frame(self):
        """A frame may take as long as it wants if no pause is too long."""
        cases = []
        for request, model in (
                (frame(mh.CMD_BLIT, rect(1, 1, 5, 5) + bytes(50)), "pc"),
                (frame(mh.CMD_BLIT_RLE, rect(1, 1, 17, 1) + 17 * runs((1, 5))), "uart"),
                (frame(mh.CMD_BLIT_PAL, rect(1, 1, 45, 1) + codes([1, 2], *[0] * 45)), "pc"),
                (frame(0x60, bytes(120)), "uart")):     # unknown, and longer than the others
            pieces = [chipsim.Request(request[n:n + 1], timeout_ms=95)
                      for n in range(len(request) - 1)] + [request[-1:]]
            cases.append((pieces, answer(request[1], 2 if request[1] == 0x60 else 0), model))
        self.assertNeverRestarts(*cases)

    def test_busy_display(self):
        beeps = [request for hz in (100, 440, 2700)
                 for request in (beep(65535, hz), chipsim.Request(timeout_ms=2100))]
        noise = [request for request, _ in chipsim.bridge_frames([testpics.noise(1)], "raw")[0]]
        self.assertNeverRestarts(
            (beeps, 3 * answer(mh.CMD_BEEP), "pc"),
            (12 * noise, 12 * len(noise) * answer(mh.CMD_BLIT), "pc"),
            (2 * noise, 2 * len(noise) * answer(mh.CMD_BLIT), "uart"))

    def test_busy_without_a_break(self):
        """The next frames are already there, and nobody reads the answers: the
        display waits 100 ms before it drops one."""
        fills = 250 * CLEAR
        rest = 80 * [chipsim.Request(timeout_ms=60)]    # each one ends with an answer
        self.assertNeverRestarts(([fills, *rest], 250 * answer(mh.CMD_FILL), "pc"), waits=False)
        result = chipsim.run(IMAGE, [chipsim.Request(60 * PING, timeout_ms=7000)],
                             fetch=1e8, slow_clock=self.FASTEST)
        self.assertSound(result, waits=False)

    def test_without_its_oscillator(self):
        """Then the display works like one without a watchdog."""
        page = chipsim.bridge_frames([testpics.page(0)])[0]
        for model in "pc", "uart":
            result = self.simulate([PING] + [request for request, _ in page], model, slow_clock=0)
            self.assertFalse(result.watchdog_on)
            self.assertPing(result.answers[0].raw, 0x21 if model == "uart" else 0x29)
            self.assertEqual(result.answers[-1].picture_crc, page[-1][1])
        self.simulate([frame(mh.CMD_BOOTLOADER), chipsim.Request(timeout_ms=5)], slow_clock=0,
                      resets=[("firmware", "LDROM")])


class HangTest(FirmwareTest):
    """A display that hangs comes back by itself. The test image can hang on
    command, see hang() in main.c."""
    image = HANG_IMAGE
    ENDLESS, INTERRUPTS_OFF, HARD_FAULT, IN_USB_INTERRUPT, ONLY_RESET = HANGS = range(1, 6)
    CLOCK = 40000               # Hz, 4 times too fast: the tests do not take so long
    INTERRUPT, RESET = ("firmware", "APROM"), ("watchdog", "APROM")     # who helps

    @classmethod
    def setUpClass(cls):
        check_image(HANG_IMAGE, "FW_SRC", "flash.ld")
        cls.picture = chipsim.bridge_frames([ms.test_pattern()])[0]

    @staticmethod
    def hang(how, model="pc"):
        """The command, and a pause until the display is back. Over USB the
        host sees that itself."""
        return [frame(0x7F, bytes([how])), chipsim.Request(timeout_ms=2500 if model == "uart" else 60000)]

    def check(self, helpers, **options):
        """helpers: {(how, model): who has to help}. Returns how long the
        display was away each time."""
        away = {}
        jobs = {(how, model): ((HANG_IMAGE, [PING] + self.hang(how, model) + [PING, PING]
                                + [request for request, _ in self.picture], model),
                               {"hard_fault": 1, **options}) for how, model in helpers}
        for (how, model), result in chipsim.run_all(jobs).items():
            with self.subTest(how, model=model):
                self.assertSound(result, resets=[helpers[how, model]])
                before, command, _, first, second, *drawn = result.answers
                self.assertEqual(command.payload, bytes([0, 1, options.get("nmi") == 2]))
                usual = 0x21 if model == "uart" else 0x29
                for got, flags in (before, usual), (first, usual | mh.FLAG_HANG), (second, usual):
                    self.assertPing(got.raw, flags)
                self.assertEqual([got.raw for got in drawn],
                                 [answer(request[1]) for request, _ in self.picture])
                self.assertEqual(drawn[-1].picture_crc, self.picture[-1][1])
                self.assertEqual(len(result.faults), 1 if how == self.HARD_FAULT else 0)
                away[how] = first.start_ms + first.ms - command.start_ms - command.ms
        return away

    def test_comes_back(self):
        self.check({(how, model): self.RESET if how == self.ONLY_RESET else self.INTERRUPT
                    for how in self.HANGS for model in ("pc", "pi", "uart")}, slow_clock=self.CLOCK)

    def test_comes_back_with_an_enable_bit_for_the_nmi(self):
        """The manual does not have it, but Nuvoton's header does."""
        self.check({(how, "pc"): self.RESET if how == self.ONLY_RESET else self.INTERRUPT
                    for how in self.HANGS}, slow_clock=self.CLOCK, nmi=2)

    def test_comes_back_without_nmi(self):
        """If the chip does not make the interrupt the NMI, the reset helps."""
        self.check({(how, "pc"): self.INTERRUPT if how == self.ENDLESS else self.RESET
                    for how in self.HANGS}, slow_clock=self.CLOCK, nmi=0)

    def test_comes_back_while_the_host_goes_on(self):
        """Interrupts that still work do not feed the watchdog."""
        pings = [chipsim.Request(PING, timeout_ms=30)] * 100        # the time-out is 1.6 s
        # each late answer ends one of these, the others last until the start beep is over
        rest = [chipsim.Request(timeout_ms=5)] * 100
        jobs = {model: ((HANG_IMAGE, self.hang(self.ENDLESS)[:1] + pings + [PING] + rest, model),
                        {"slow_clock": self.CLOCK}) for model in ("pc", "uart")}
        for model, result in chipsim.run_all(jobs).items():
            with self.subTest(model=model):
                self.assertSound(result, waits=False, resets=[self.INTERRUPT])
                self.assertLess(result.resets[0].ms - result.answers[0].start_ms, 1700)
                answers = [got.raw for got in result.answers[1:] if got.raw]
                got, size = b"".join(answers), len(answers[-1])
                flags = [got[end - 2] for end in range(size, len(got) + 1, size)]
                usual = (0x21 if model == "uart" else 0x29) | mh.FLAG_TONE
                self.assertGreater(len(flags), 10)
                self.assertEqual(flags, [usual | mh.FLAG_HANG] + [usual] * (len(flags) - 1))

    def test_comes_back_without_crystal(self):
        """The watchdog does not need it. (Only J1 works then.)"""
        requests = [PING] + self.hang(self.INTERRUPTS_OFF, "uart") + [PING, PING]
        result = self.simulate(requests, "uart", resets=[self.INTERRUPT], crystal=0,
                               slow_clock=self.CLOCK)
        for n, flags in (0, 0x20), (3, 0x20 | mh.FLAG_HANG), (4, 0x20):
            self.assertPing(result.answers[n].raw, flags)

    def test_how_long_it_takes(self):
        """With the clock that the oscillator should have."""
        away = self.check({(self.INTERRUPTS_OFF, "pc"): self.INTERRUPT,
                           (self.ONLY_RESET, "pc"): self.RESET})
        for how, ms_away in away.items():
            self.assertTrue(6400 < ms_away < 6554 + 103 + 1000, (how, ms_away))

    def test_bootloader_first(self):
        """With CONFIG0.CBS = 0 only the interrupt leads back into the firmware;
        after the reset the bootloader starts, as at power-on."""
        requests = [PING] + self.hang(self.INTERRUPTS_OFF) + [RESTARTED]
        options = {"slow_clock": self.CLOCK, "cbs": 0}
        self.simulate(requests, resets=[self.INTERRUPT], **options)
        self.simulate(requests, resets=[("watchdog", "LDROM")], nmi=0, **options)

    def test_start_screen_says_it(self):
        started = chipsim.Request(timeout_ms=500)
        for requests, resets, colors in (([started], [], {0}),
                                         (self.hang(self.ENDLESS) + [started], [self.INTERRUPT],
                                          {0, 0xFFE0})):
            result = self.simulate(requests, resets=resets, slow_clock=self.CLOCK)
            self.assertEqual(set(result.picture[250:266].flat), colors)

    def test_hang_during_a_tone(self):
        """Nobody ends it when the interrupts are off, but the restart does."""
        for how, helper in (self.INTERRUPTS_OFF, self.INTERRUPT), (self.ONLY_RESET, self.RESET):
            with self.subTest(how):
                result = self.simulate([beep(2000, 440)] + self.hang(how) + [RESTARTED],
                                       resets=[helper], slow_clock=self.CLOCK)
                tone = max(result.tones, key=lambda tone: tone.ms)
                self.assertAlmostEqual(tone.hz, 440, delta=2)
                self.assertLess(tone.start_ms + tone.ms, result.resets[0].ms + 1)
                self.assertAlmostEqual(result.tones[-1].ms, 60, delta=1.1)

    def test_one_hang_after_the_other(self):
        """What the first one leaves behind is cleared."""
        ask = frame(0x7F, b"\0")            # mark of the interrupt, RSTSRC, NMI_SEL
        bad_ping = frame(mh.CMD_PING, crc_error=1)
        requests = [ask] + self.hang(self.ONLY_RESET) + [ask] + self.hang(self.ENDLESS) \
            + [ask, RESTARTED, bad_ping, PING, PING]
        result = self.simulate(requests, resets=[self.RESET, self.INTERRUPT], slow_clock=self.CLOCK)
        self.assertEqual([result.answers[n].payload for n in (0, 3, 6)],
                         [b"\x00\x01\x00", b"\x00\x05\x00", b"\x01\x21\x00"])
        self.assertEqual(result.sram[0xFFC:], bytes(4))
        self.assertPing(result.answers[-2].raw, 0xA9)   # one with a wrong CRC does not count
        self.assertPing(result.answers[-1].raw, 0x29)

    def test_not_in_the_normal_image(self):
        version = self.simulate([PING]).answers[0].payload[:-2]
        self.assertTrue(version.endswith(b"-hangtest"), version)
        with open(IMAGE, "rb") as f:
            self.assertNotIn(b"hangtest", f.read())
        # that the normal image does not know the command: test_same_answers


class ToneTest(FirmwareTest):
    """BEEP plays in the background: the tones at the pin of the buzzer, and what
    the display does meanwhile."""

    # the chip at both of its clocks, and with more and less wait states
    CHIPS = [("pc", "calibrated", {}), ("pc", "no waits", {}),
             ("uart", "calibrated", {"crystal": 0}), ("uart", "pessimistic", {"crystal": 0})]
    # also with an interrupt between reading and writing GPA_MFP, which the end
    # of a tone changes
    TICKS = {}, {"tick_after_read": 0x50000030}

    def play(self, tones, model="pc", timing="calibrated", meanwhile=b"", **options):
        """Sends a BEEP for each (ms, Hz) and waits until it is over."""
        requests = []
        for length, hz in tones:
            requests += [beep(length, hz),
                         chipsim.Request(meanwhile, timeout_ms=min(length, 2000) + 20)]
        result = self.simulate(requests, model, timing, **options)
        for got in result.answers[::2]:
            self.assertEqual(got.raw, answer(mh.CMD_BEEP))
            self.assertLess(got.ms, 0.5)                # does not wait for the tone
        return result

    def assertTone(self, tone, ms, hz):
        """It lasts up to 1 ms longer than asked. When it ends in the low half of
        a period, that half is not heard."""
        self.assertAlmostEqual(tone.hz / hz, 1, delta=0.003)
        self.assertAlmostEqual(tone.duty, 0.5, delta=0.02)
        self.assertGreater(tone.ms, ms - 500 / hz - 0.01, tone)
        self.assertLess(tone.ms, ms + 1.01, tone)

    def test_tones(self):
        # the last ones are not a whole number of periods
        tones = [(200, 100), (100, 440), (100, 2700), (100, 5000),
                 (100, 101), (100, 107), (100, 111), (150, 107), (197, 100), (203, 100)]
        for model, timing, options in self.CHIPS:
            for noise in b"", bytes(500):
                with self.subTest(model=model, timing=timing, noise=len(noise), **options):
                    start, *heard = self.play(tones, model, timing, noise, **options).tones
                    self.assertTone(start, 60, 2700)
                    self.assertEqual(len(heard), len(tones))
                    for tone, asked in zip(heard, tones):
                        self.assertTone(tone, *asked)

    def test_limits(self):
        """The model of the display knows what sounds."""
        asked = [(65535, 65535), (2001, 5001), (100, 99), (50, 1), (0, 440), (50, 0), (0, 0)]
        heard = self.play(asked).tones[1:]
        model = Mel007Sim()
        model.write(b"".join(beep(*tone) for tone in asked))
        self.assertEqual(model.beeps, [(2000, 5000), (2000, 5000), (100, 100), (50, 100),
                                       (50, 2700)])
        self.assertEqual(len(heard), len(model.beeps))
        for tone, expected in zip(heard, model.beeps):
            self.assertTone(tone, *expected)

    def test_short_tones(self):
        """At least one period: a shorter tone could end before its first pulse."""
        heard = self.play([(1, 100), (9, 100), (8, 300), (1, 300), (1, 5000), (0, 440)]).tones[1:]
        self.assertEqual(len(heard), 5)
        for tone, expected in zip(heard, [(10, 100), (10, 100), (8, 300), (4, 300), (1, 5000)]):
            self.assertTone(tone, *expected)

    def test_new_tone_replaces_the_old_one(self):
        # (ms, Hz) and the time until the next one
        tones = [((500, 1000), 50), ((100, 2700), 150), ((60, 2700), 50), ((300, 500), 320),
                 ((2000, 440), 30), ((0, 0), 50), ((20, 5000), 5), ((0, 5000), 30)]
        requests = [request for tone, wait in tones
                    for request in (beep(*tone), chipsim.Request(timeout_ms=wait))]
        heard = self.simulate(requests).tones[1:]
        expected = [(min(ms, wait), hz) for (ms, hz), wait in tones if ms]
        self.assertEqual(len(heard), len(expected))
        for tone, (length, hz) in zip(heard, expected):
            self.assertAlmostEqual(tone.hz / hz, 1, delta=0.02)
            self.assertAlmostEqual(tone.ms, length, delta=1.1 + 500 / hz)

    def test_beep_around_the_end_of_a_tone(self):
        """The end of the old tone does not touch the new one."""
        requests = []
        for n in range(150):
            requests += [beep(1, 1000), chipsim.Request(timeout_ms=0.1 + n / 70),
                         beep(5, 4000), chipsim.Request(timeout_ms=8)]
        for options in self.TICKS:
            with self.subTest(**options):
                new = [tone for tone in self.simulate(requests, **options).tones[1:]
                       if tone.ms > 3]          # the old one lasts 2 ms at most
                self.assertEqual(len(new), 150)
                for tone in new:                # one pulse may be counted to the wrong tone
                    self.assertAlmostEqual(tone.hz, 4000, delta=60)
                    self.assertAlmostEqual(tone.ms, 5.5, delta=0.8)

    def test_touch_around_the_end_of_a_tone(self):
        """The touch switches its pins in the register that the end of a tone
        changes, in an interrupt. Neither may undo what the other did."""
        finger = (1000, 3000)
        touch = chipsim.Request(frame(mh.CMD_TOUCH), touch=finger)
        requests = []
        for n in range(300):
            requests += [beep(2 + n % 3, 5000), chipsim.Request(timeout_ms=n * 0.0137 % 1),
                         touch, touch, touch, touch]
        for options in self.TICKS:
            with self.subTest(**options):
                result = self.simulate(requests, **options)
                self.assertEqual({got.payload for got in result.answers
                                  if got.command == mh.CMD_TOUCH},
                                 {struct.pack("<BHH", 1, *finger)})
                heard = result.tones[1:]
                self.assertEqual(len(heard), 300)
                for n, tone in enumerate(heard):
                    if options:                 # more ticks: the tones are shorter
                        self.assertAlmostEqual(tone.hz, 5000, delta=100)
                    else:
                        self.assertTone(tone, 2 + n % 3, 5000)

    def test_pictures_meanwhile(self):
        """They are exact, and the tone keeps its length and pitch."""
        page = testpics.page(0)
        frames = [(CLEAR, chipsim.picture_crc(testpics.solid(0)))] \
            + sum(chipsim.bridge_frames([page, *random_updates(page, 12)]), [])
        requests = [request for request, _ in frames]
        for model, timing in ("pi", "calibrated"), ("pc", "pessimistic"), ("uart", "calibrated"):
            with self.subTest(model=model, timing=timing):
                result = self.simulate([beep(2000, 440), *requests,
                                        chipsim.Request(timeout_ms=2010)], model, timing)
                first, *drawn, _ = result.answers
                self.assertEqual([got.raw for got in drawn], [answer(r[1]) for r in requests])
                self.assertEqual([got.picture_crc for got in drawn], [crc for _, crc in frames])
                self.assertLess(drawn[-1].start_ms + drawn[-1].ms, first.start_ms + 2000)
                _, tone = result.tones
                self.assertTone(tone, 2000, 440)

    def test_start_beep(self):
        """The display does not wait for its end."""
        tone, = self.simulate([]).tones
        self.assertTone(tone, 60, 2700)
        result = self.simulate([CLEAR, PING, chipsim.Request(timeout_ms=70)],
                               start_ms=tone.start_ms + 2)
        self.assertPing(result.answers[1].raw, 0x29)
        self.assertLess(result.answers[1].start_ms, tone.start_ms + 50)
        self.assertTone(result.tones[0], 60, 2700)

    def test_bootloader_stops_the_tone(self):
        result = self.simulate([beep(2000, 440), chipsim.Request(timeout_ms=50),
                                frame(mh.CMD_BOOTLOADER), chipsim.Request(timeout_ms=5)],
                               resets=[("firmware", "LDROM")])
        self.assertEqual(result.reset_to, "LDROM")
        self.assertTone(result.tones[1], 50, 440)


class SpeedTest(FirmwareTest):
    """The firmware decides how fast the pictures come, not USB, so it must not
    get slower by accident. Every limit also has to hold on a chip that is
    slower than what was measured ("pessimistic")."""
    HOSTS = [(model, timing) for model in ("pi", "pc") for timing in ("calibrated", "pessimistic")]
    # ms for the same page, and for a label of 100 x 30 on it, with firmware
    # 0.4.0 at these hosts, simulated as well
    PAGE_0_4_0 = [163.3, 192.6, 167.8, 208.9]
    LABEL_0_4_0 = [10.7, 11.2, 8.1, 10.3]

    @classmethod
    def setUpClass(cls):
        page = testpics.page(0)
        pictures = {"raw": chipsim.bridge_frames([testpics.noise(1)], "raw")[0],
                    "page": chipsim.bridge_frames([page])[0],
                    "label": chipsim.bridge_frames([page, testpics.label_change(page)])[1]}
        requests = {name: [request for request, _ in frames] for name, frames in pictures.items()}
        cls.raw_size = sum(map(len, requests["raw"]))
        jobs = {(name, *host): ((IMAGE, requests[name], *host), {})
                for name in requests for host in cls.HOSTS}
        # somebody else asks for the descriptors meanwhile
        jobs.update({("control", *host): ((IMAGE, requests["raw"], *host), {"control_noise": 1000})
                     for host in cls.HOSTS})
        cls.results = chipsim.run_all(jobs)

    def test_raw_pixels(self):
        for model, timing in self.HOSTS:
            speed = self.raw_size / self.results["raw", model, timing].total_ms     # KB/s
            self.assertGreater(speed, 500 if timing == "calibrated" else 400, (model, timing))
        # A Pi waits 1 ms after every NAK; 0.4.0 made it wait after every other
        # packet.
        result = self.results["raw", "pi", "calibrated"]
        self.assertLess(result.naks / result.packets, 0.1)

    def test_page_and_label(self):
        for name, times in ("page", self.PAGE_0_4_0), ("label", self.LABEL_0_4_0):
            for host, before in zip(self.HOSTS, times):
                self.assertLess(self.results[(name, *host)].total_ms, before / 1.7, (name, host))

    def test_interrupts_wait_only_briefly(self):
        # The FIFO of the UART is full after 160 us at 1 Mbaud. The longest wait
        # is for a control transfer and a packet that are handled together.
        for name, result in self.results.items():
            self.assertSound(result)
            self.assertLess(result.blocked / 48, 80, name)


def random_rect(random):
    """Anything, around the edges of the screen, or one that fits."""
    kind = random.randint(3)
    if kind == 0:
        return rect(*random.randint(0, 65536, 4))
    if kind == 1:
        return rect(*random.choice([0, 1, 319, 320, 479, 480, 481, 65535], 4))
    return rect(*random.randint(0, 250, 2), *random.randint(1, 40, 2))


def bad_frame(random):
    """A frame with something wrong; by chance a few of them are right."""
    blits = [mh.CMD_BLIT, mh.CMD_BLIT_RLE, mh.CMD_BLIT_PAL]
    kind = random.randint(8)
    if kind == 0:
        return frame(random.randint(0x40, 0x100), random.bytes(random.randint(80)))
    if kind == 1:
        return frame(mh.CMD_BLIT_PAL, random_rect(random) + random.bytes(random.randint(1, 400)))
    if kind == 2:                       # often a wrong length
        cmd = random.choice([mh.CMD_FILL, mh.CMD_TOUCH, mh.CMD_TEXT])
        return frame(cmd, random.bytes(random.randint(70)))
    if kind == 3:                       # text anywhere
        x, y, scale = random.randint(600), random.randint(600), random.randint(12)
        return text(x, y, scale, random.bytes(random.randint(60)))
    data = frame(random.choice(blits), random_rect(random) + random.bytes(random.randint(1, 600)))
    if kind == 4:                       # a wrong bit
        data = bytearray(data)
        data[random.randint(4, len(data))] ^= 1 << random.randint(8)
    if kind == 5:                       # the host stops in the middle
        data = data[:random.randint(1, len(data))]
    return bytes(data)


class BadFrameTest(FirmwareTest):
    def test_random_bad_frames(self):
        """After each bad frame the next command works, at the end a picture."""
        pattern = ms.test_pattern()
        good = [request for request, _ in chipsim.bridge_frames([pattern])[0]]
        jobs = {}
        for seed, model in enumerate(("pc", "uart", "pi", "pc", "uart", "pc")):
            random = np.random.RandomState(seed)
            # when the rest of a frame is missing, the firmware drops it after 100 ms
            requests = [chipsim.Request(data, timeout_ms=110) for _ in range(60)
                        for data in (bad_frame(random), PING)]
            jobs[seed, model] = ((IMAGE, requests + good, model), {})
        for name, result in chipsim.run_all(jobs).items():
            with self.subTest(name):
                self.assertSound(result)
                requests = jobs[name][0][1]
                for n in range(0, 120, 2):
                    self.check_answer(requests[n].data, result.answers[n])
                    self.assertPing(result.answers[n + 1].raw, 0x21 if name[1] == "uart" else 0x29)
                np.testing.assert_array_equal(result.picture, pattern)

    def test_pauses_inside_a_frame(self):
        """Up to 100 ms may pass between two bytes of a frame."""
        box = fill(1, 1, 5, 5, WHITE)
        pixel = frame(mh.CMD_BLIT, rect(1, 1, 1, 1) + b"12")
        cuts = [(box, 1), (box, 3), (box, 6), (box, 14), (pixel, 12), (pixel, 13), (pixel, 14)]
        requests = [part for request, at in cuts
                    for part in (chipsim.Request(request[:at], timeout_ms=95), request[at:])]
        for model in "pc", "uart":
            with self.subTest(model):
                answers = self.simulate(requests, model).answers
                self.assertEqual([got.raw for got in answers],
                                 [raw for request, _ in cuts for raw in (b"", answer(request[1]))])

    def test_silence_after_half_a_frame(self):
        """After 0.5 s without a byte the display takes the next frame for a new
        one, even if it had to fill the whole screen in the meantime."""
        screen = one_color(320)
        requests = [screen, chipsim.Request(screen[:-1], timeout_ms=500), PING]
        for model, timing, options in (("pc", "calibrated", {}), ("pi", "calibrated", {}),
                                       ("uart", "pessimistic", {"crystal": 0})):
            with self.subTest(model=model, timing=timing, **options):
                whole, half, ping = self.simulate(requests, model, timing, **options).answers
                self.assertEqual((whole.raw, half.raw), (answer(mh.CMD_BLIT_PAL), b""))
                self.assertPing(ping.raw, 0x20 if options else 0x29)

    def check_answer(self, request, got):
        """Every whole frame gets exactly one answer."""
        if len(request) > 4 and len(request) == 5 + struct.unpack_from("<H", request, 2)[0]:
            self.assertIn(got.status, (0, 1, 2, 3), describe(request))
            self.assertEqual(got.raw, answer(request[1], got.status, got.payload))


def runs(*pairs):
    """Data of BLIT_RLE: (count, colour), ..."""
    return b"".join(struct.pack("<BH", count - 1, color) for count, color in pairs)


def codes(colors, *data):
    """Data of BLIT_PAL: a palette and the codes as numbers."""
    return bytes([len(colors)]) + struct.pack("<%dH" % len(colors), *colors) + bytes(data)


def one_color(rows, dots=0):
    """A BLIT_PAL that fills the first rows with one colour. Its last dots (an
    even number) are single pixels of two colours, which take a byte each."""
    left, data = mh.WIDTH * rows - 1 - dots, [0]
    while left:
        count = min(left, 8192)
        data += [0xC0 | (count - 1) >> 8, (count - 1) & 0xFF]
        left -= count
    return frame(mh.CMD_BLIT_PAL, rect(0, 0, mh.WIDTH, rows)
                 + codes([0x1234, WHITE], *data, *[1, 0] * (dots // 2)))


def conformance_cases():
    """{name: frames}: what the documentation allows, and what it does not"""
    blit, rle, pal = mh.CMD_BLIT, mh.CMD_BLIT_RLE, mh.CMD_BLIT_PAL
    box = rect(30, 30, 10, 10)                          # 100 pixels
    outside = rect(479, 30, 2, 2)
    pixels = bytes(range(200))
    cases = {
        "FILL everything": [fill(0, 0, 480, 320, 0x1234)],
        "FILL last pixel": [fill(479, 319, 1, 1, WHITE)],
        "BLIT": [frame(blit, box + pixels)],
        "BLIT without pixels": [frame(blit, box)],
        "BLIT half a pixel missing": [frame(blit, box + pixels[:-1])],
        "BLIT one pixel missing": [frame(blit, box + pixels[:-2])],
        "BLIT too many pixels": [frame(blit, box + pixels + b"12")],
        "BLIT twice the pixels": [frame(blit, box + pixels + pixels[::-1])],
        "BLIT outside": [frame(blit, outside + pixels[:8])],
        "BLIT outside without pixels": [frame(blit, outside)],
        "BLIT no width": [frame(blit, rect(1, 1, 0, 5) + pixels[:10])],
        "BLIT half a rectangle": [frame(blit, box[:7])],
        "RLE": [frame(rle, box + runs((60, 5), (1, 6), (39, 7)))],
        "RLE longest run": [frame(rle, rect(0, 0, 256, 1) + runs((256, 5)))],
        "RLE without runs": [frame(rle, box)],
        "RLE too few pixels": [frame(rle, box + runs((60, 5), (39, 7)))],
        "RLE too many pixels": [frame(rle, box + runs((60, 5), (41, 7)))],
        "RLE runs after the last pixel": [frame(rle, box + runs((60, 5), (40, 7), (256, 9), (1, 1)))],
        "RLE part of a run": [frame(rle, box + runs((60, 5), (40, 7)) + b"12")],
        "RLE outside": [frame(rle, outside + runs((4, 5)))],
        "RLE half a rectangle": [frame(rle, box[:5])],
        "PAL": [frame(pal, box + codes([1, 2, 3], 0, 0x89, 1, 2, 0xFF, 0x34, 0x12, 0xC0, 85))],
        "PAL starts with a repeat": [frame(pal, box + codes([1, 2, 3], 0xC0, 99))],
        "PAL longest repeat": [frame(pal, rect(0, 0, 480, 18)
                                     + codes([9], 0, 0xDF, 0xFF, 0xC1, 0xBE))],
        "PAL no colours": [frame(pal, box + codes([], 0xFF, 1, 2, 0xC0, 98))],
        "PAL 128 colours": [frame(pal, box + codes(range(128), 127, 0xC0, 98))],
        "PAL 129 colours": [frame(pal, box + codes(range(129), 0, 0xC0, 98))],
        "PAL part of the palette": [frame(pal, box + b"\x05\1\2\3")],
        "PAL no such colour": [frame(pal, box + codes([1, 2, 3], 0, 3, 0xC0, 97))],
        "PAL code E0": [frame(pal, box + codes([1, 2, 3], 0, 0xE0, 0xC0, 97))],
        "PAL code FE": [frame(pal, box + codes([1, 2, 3], 0, 0xC0, 98, 0xFE))],
        "PAL half a colour": [frame(pal, box + codes([1, 2, 3], 0, 0xC0, 97, 0xFF, 1))],
        "PAL half a repeat": [frame(pal, box + codes([1, 2, 3], 0, 0xC0))],
        "PAL no codes": [frame(pal, box + codes([1, 2, 3]))],
        "PAL too few pixels": [frame(pal, box + codes([1, 2, 3], 0, 0xC0, 97))],
        "PAL too many pixels": [frame(pal, box + codes([1, 2, 3], 0, 1, 0xC0, 98))],
        "PAL no palette size": [frame(pal, box)],
        # the CRC of this frame is A5, like the first byte of the next one
        "PAL no palette size, CRC A5": [frame(pal, rect(30, 138, 10, 10)), PING],
        "PAL outside": [frame(pal, outside + codes([1], 0, 0x82))],
        "PAL half a rectangle": [frame(pal, box[:7])],
        "TOUCH": [frame(mh.CMD_TOUCH)],
        "RAW": [frame(mh.CMD_RAW, b"\x36\x28")],
        "BEEP": [beep(1, 5000)],
        "BEEP 0": [beep(0, 0)],
        "TEXT": [text(10, 50, 2, b"Hello 12")],
        "TEXT longest": [text(0, 50, 1, b"A" * 51)],
        "TEXT too long": [text(0, 50, 1, b"A" * 52)],
        "TEXT without letters": [text(10, 50, 2, b"")],
        "TEXT scale 0": [text(10, 50, 0, b"AB")],
        "TEXT over the right edge": [text(470, 50, 1, b"AB")],
        "TEXT in the last column": [text(479, 50, 1, b"AB")],
        "TEXT right of the screen": [text(480, 50, 1, b"AB")],
        "TEXT at x=65535": [text(65535, 50, 2, b"AB")],
        "TEXT at the bottom": [text(10, 312, 1, b"AB")],
        "TEXT one line too low": [text(10, 313, 1, b"AB")],
        "TEXT too high for its place": [text(10, 310, 3, b"AB")],
        "TEXT below the screen": [text(10, 400, 1, b"AB")],
        "TEXT at y=65535": [text(10, 65535, 1, b"AB")],
        "TEXT largest scale": [text(470, 0, 40, b"AB")],
        "TEXT scale 41": [text(0, 0, 41, b"AB")],
        "TEXT scale 255": [text(0, 0, 255, b"AB")],
        "TEXT with a 0 byte": [text(10, 50, 1, b"A\0B")],
        "TEXT not ASCII": [text(10, 50, 1, b"A\xe9B")],
        "garbage before a frame": [b"\x00\x11\x5a\xff" + PING],
        "sync byte before a frame": [b"\xa5" + PING, PING],
    }
    for x, y, w, h in ((0, 0, 0, 5), (0, 0, 5, 0), (471, 0, 10, 5), (0, 316, 5, 5), (480, 0, 1, 1),
                       (0, 320, 1, 1), (65535, 0, 1, 1), (1, 0, 65535, 1), (0, 1, 1, 65535)):
        cases["FILL x=%d y=%d w=%d h=%d" % (x, y, w, h)] = [fill(x, y, w, h, 1)]
    # payload sizes that are wrong, at the size of a USB packet, or too long
    sizes = {mh.CMD_PING: (0, 5, 58, 59, 60, 64, 65), mh.CMD_FILL: (0, 9, 11, 65),
             mh.CMD_TOUCH: (3, 65), mh.CMD_RAW: (0, 64, 65), mh.CMD_BEEP: (0, 3, 5, 65),
             mh.CMD_TEXT: (0, 8, 65), mh.CMD_BOOTLOADER: (65, 1000), 0x0B: (64, 65, 1000)}
    for cmd, lengths in sizes.items():
        for length in lengths:
            cases["%s with %d bytes" % (NAMES.get(cmd, "unknown"), length)] \
                = [frame(cmd, bytes(length))]
    for cmd in 0x00, 0x0B, mh.CMD_ERASE, mh.CMD_WRITE, mh.CMD_READ, mh.CMD_RUN, 0x7F, 0xA5, 0xFF:
        cases["command %02X" % cmd] = [frame(cmd)]
    # the same with a wrong CRC, which comes first
    for name in ("FILL everything", "BLIT", "BLIT one pixel missing", "BLIT outside",
                 "BLIT half a rectangle", "RLE", "RLE too many pixels", "PAL", "PAL 129 colours",
                 "PAL code E0", "PAL no palette size", "PAL too many pixels", "TOUCH", "RAW",
                 "BEEP", "TEXT", "TEXT below the screen", "PING with 0 bytes",
                 "FILL with 9 bytes", "FILL with 65 bytes", "command 0B",
                 "unknown with 65 bytes", "unknown with 1000 bytes"):
        request, = cases[name]
        cases["wrong CRC: " + name] = [request[:-1] + bytes([request[-1] ^ 1])]
    cases["wrong CRC: BOOTLOADER"] = [frame(mh.CMD_BOOTLOADER, crc_error=1)]
    # the host stops in the middle of a frame and starts again 110 ms later
    for name, lengths in (("PING with 0 bytes", (1, 2, 4)), ("FILL everything", (3, 9, 14)),
                          ("BLIT", (4, 11, 12, 13, 212)), ("BLIT outside", (12, 18)),
                          ("BLIT half a rectangle", (8, 11)), ("RLE", (12, 13, 14, 21)),
                          ("PAL", (12, 13, 14, 19, 24, 25, 30)), ("unknown with 65 bytes", (40,))):
        for length in lengths:
            cases["%s, only %d bytes" % (name, length)] = [cases[name][0][:length], PING]
    return cases


# The cases in which the firmware and tools/mel007_sim.py do not agree today:
# {name: (why, what the firmware answers, CRC of the picture after that)}, the
# answers as a list of command, status and payload in hex, without the payload
# of PING. Whoever makes them agree has to remove the entry here.
KNOWN_DIFFERENCES = {}


class ConformanceTest(FirmwareTest):
    """All other tests talk to tools/mel007_sim.py. It has to behave like the
    firmware: same status, same payload, same picture, also after an error."""
    DRAW = (mh.CMD_FILL, mh.CMD_BLIT, mh.CMD_BLIT_RLE, mh.CMD_BLIT_PAL)     # both draw these

    def test_same_answers(self):
        cases = {name: [CLEAR] + frames for name, frames in conformance_cases().items()}
        requests = [chipsim.Request(request, timeout_ms=110)
                    for request in [PING] + sum(cases.values(), [])]
        results = chipsim.run_all({link: ((IMAGE, requests, link), {}) for link in ("pc", "uart")})
        for link, result in results.items():
            with self.subTest(link):
                self.assertSound(result)
                version, *answers = result.answers
                model = Mel007Sim(fw_name=version.payload[:-2].decode(), usb=link != "uart", pal=True,
                                  tone=True)
                self.check(cases, iter(answers), model)

    def check(self, cases, answers, model):
        known, new = {}, {}
        for name, frames in cases.items():
            got = [next(answers) for _ in frames]
            difference = self.difference(frames, got, model)
            if difference and name in KNOWN_DIFFERENCES:
                known[name] = [[self.in_hex(one) for one in got[1:]], got[-1].picture_crc]
            elif difference:
                new[name] = difference
        self.assertEqual(new, {})
        self.assertEqual(KNOWN_DIFFERENCES.keys() - known.keys(), set(),
                         "the same now, take them out of KNOWN_DIFFERENCES")
        self.assertEqual(known, {name: today for name, (_, *today) in KNOWN_DIFFERENCES.items()},
                         "the firmware does something else now, but still not what the model does")

    def difference(self, frames, got, model):
        """How the firmware and the model differ, or None."""
        wanted = [self.ask(model, request) for request in frames]
        if [one.raw for one in got] != wanted:
            return "firmware %s, model %s" % ([one.raw.hex(" ") for one in got[1:]],
                                              [one.hex(" ") for one in wanted[1:]])
        if frames[-1][1] in self.DRAW and got[-1].picture_crc != chipsim.picture_crc(model.fb):
            return "another picture"
        return None

    @staticmethod
    def in_hex(got):
        if not got.ok:
            return got.raw.hex(" ")
        payload = b"" if got.command == mh.CMD_PING else got.payload
        return (bytes([got.command, got.status]) + payload).hex(" ")

    @staticmethod
    def ask(model, request):
        """The answer of the model. It has no clock, so what is left of an
        unfinished frame is dropped here."""
        model.write(request)
        model.inbuf.clear()
        return model.read(1000)


class BootloaderTest(unittest.TestCase):
    """The bootloader is the way back when a firmware does not work, on a
    board that is hard to reach. So it must not change by accident: it shares
    clock.c, startup.c, panel.c, usb_cdc.c and the headers with the firmware."""
    COMPILER = "15.2.1"
    IMAGES = {
        "boot": ("BOOT_SRC", "c811ef4c0f5e6bef15543f62e27cce0972e35e12601e1100733a62f3a7558604"),
        "boot_usb": ("BOOT_USB_SRC",
                     "dbc186159943892cd9c096866862546d9bc01dd89b5dda2820c251ba625b9272"),
    }

    def test_unchanged(self):
        for name, (variable, digest) in self.IMAGES.items():
            with self.subTest(name):
                image = os.path.join(os.path.dirname(IMAGE), name + ".bin")
                check_image(image, variable, "boot.ld")
                compiler = self.compiler_of(elf_of(image))
                if not compiler:
                    unavailable("%s does not say which compiler built it: no debug information"
                                % elf_of(image))
                if compiler != self.COMPILER:
                    unavailable("%s was built with GCC %s, its hash is known for GCC %s"
                                % (image, compiler, self.COMPILER))
                with open(image, "rb") as f:
                    self.assertEqual(
                        hashlib.sha256(f.read()).hexdigest(), digest,
                        "%s.bin is no longer the bootloader that is on the displays. If a "
                        "change in shared code did this, undo it or keep it out of the "
                        "bootloader. Only if the bootloader is meant to change: test it on a "
                        "display with a debug probe at hand, then put the new hash here." % name)

    @staticmethod
    def compiler_of(elf):
        """The version of GCC, from the debug information: the linker scripts
        leave out the section .comment."""
        producer = re.search(rb"GNU (?:C\d*|GIMPLE) (\d+\.\d+\.\d+)",     # GIMPLE: with -flto
                             chipsim.Elf(elf).section(".debug_str"))
        return producer.group(1).decode() if producer else None


if __name__ == "__main__":
    unittest.main()
