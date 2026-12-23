# The update of the firmware, and what else goes through the bootloader, with
# the real programs: the images of the firmware and of the bootloader run in the
# chip simulator (tools/chipsim), and the project's own host tool and bridge talk
# to them over a simulated serial port, in simulated time. Everything here is
# simulated and does not replace a test on the display.
#
#   MEL007_FW_OLD=path      mel007.bin of the release 0.4.0; without it the
#                           tests that go back to it are skipped
#   MEL007_REQUIRE_FW=1     fail if something is missing, do not skip (CI)
import concurrent.futures
import functools
import hashlib
import os
import re
import struct
import sys
import tempfile
import threading
import unittest
from unittest import mock

import numpy as np
import serial

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for folder in ("tools", "pi", "tests", os.path.join("tools", "chipsim")):
    sys.path.insert(0, os.path.join(ROOT, folder))

import chipsim                      # noqa: E402
import live                         # noqa: E402
import mel007_host as mh            # noqa: E402
import mel007_screen as ms          # noqa: E402
import mel007_testpics as testpics  # noqa: E402
import test_firmware as firmware    # noqa: E402
import test_mel007_screen as screen     # noqa: E402

OLD_SHA256 = "2079838677d1245f561c62e233b718b1cb9e17774ab99755bb104822c80f2d89"
HANG = 0x7F                         # command of the test image, see hang() in main.c
PORT_ERRORS = (mh.Mel007Error,) + mh.PORT_ERRORS
FINGER = (2000, 2000)               # somewhere in the middle of the screen


class Time:
    """Takes the place of the module time. Each thread of these tests has its own
    display, and with it its own time."""

    def __init__(self):
        self.here = threading.local()

    def __getattr__(self, name):
        return getattr(self.here.display, name)


clock = Time()


def setUpModule():
    if not chipsim.find_compiler():
        firmware.unavailable("no C# compiler for the chip simulator, see tools/chipsim/README.md")
    global NEW, HANGTEST, BOOTLOADERS
    NEW, HANGTEST, usb, uart = (built(*image) for image in (
        ("mel007", "FW_SRC", "flash.ld"), ("mel007_hangtest", "FW_SRC", "flash.ld"),
        ("boot_usb", "BOOT_USB_SRC", "boot.ld"), ("boot", "BOOT_SRC", "boot.ld")))
    BOOTLOADERS = {"boot_usb": usb, "boot": uart}
    chipsim.program()                   # build it once, not in each thread
    for patch in (mock.patch.object(mh, "time", clock), mock.patch.object(ms, "time", clock),
                  mock.patch.object(serial, "Serial", lambda: clock.serial())):
        patch.start()
        unittest.addModuleCleanup(patch.stop)


def built(name, variable, script):
    path = os.path.join(os.path.dirname(firmware.IMAGE), name + ".bin")
    firmware.check_image(path, variable, script)
    return chipsim.content(path)


def old_firmware():
    path = os.environ.get("MEL007_FW_OLD")
    if not path:
        firmware.unavailable("MEL007_FW_OLD does not name the mel007.bin of release 0.4.0")
    image = chipsim.content(path)
    if hashlib.sha256(image).hexdigest() != OLD_SHA256:
        raise RuntimeError("%s is not the mel007.bin of release 0.4.0" % path)
    return image


def version_in(image):
    return re.search(rb"MEL007-FW [ -~]+", image).group().decode()


def in_flash(image, before=b""):
    """The flash with this image in it. An update erases only the pages that it
    needs: behind them the end of a larger firmware from before is left."""
    pages = -(-len(image) // mh.FLASH_PAGE) * mh.FLASH_PAGE
    whole = image.ljust(pages, b"\xff") + before[pages:]
    return whole.ljust(mh.APROM_SIZE, b"\xff")


def looks_valid(aprom):
    """What the bootloader checks before it starts a firmware."""
    sp, pc = struct.unpack_from("<2I", aprom)
    return 0x20000000 < sp <= 0x20001000 and pc & 1 and 8 < pc < mh.APROM_SIZE


class DisplayTest(unittest.TestCase):
    """Base class: displays like the one on the printer, whose bootloader starts
    first (CONFIG0.CBS = 0), and what a user of the host tool does with them."""

    def display(self, image, bootloader="boot_usb", model="pc", on=True, **options):
        """A thread has only one at a time: each of them takes 40 MB."""
        if hasattr(clock.here, "display"):
            clock.here.display.end()
        display = live.Display(image, BOOTLOADERS[bootloader], model, **{"cbs": 0, **options})
        self.addCleanup(display.end)
        clock.here.display = display
        display.power(on)
        return display

    def connect(self, seconds=5.0, **options):
        """Opens the port as soon as it is there."""
        end = clock.monotonic() + seconds
        while True:
            try:
                return mh.Mel007("/dev/mel007", **options)
            except serial.SerialException:
                if clock.monotonic() > end:
                    raise
                clock.sleep(0.02)

    def flash(self, device, image):
        """Writes the image as "mel007_host.py PORT flash" does. Checks what is in
        the flash then, and returns how long it took."""
        before = clock.state().aprom
        start = clock.monotonic()
        name = device.flash_firmware(image, log=lambda text: None)
        seconds = clock.monotonic() - start
        self.assertEqual(name, version_in(image))
        state = clock.state()
        self.assertTrue(state.aprom == in_flash(image, before), "something else is in the flash")
        self.assertEqual(state.resets[-1][1:3], ("firmware", "APROM"))
        return seconds

    def assertSound(self, state, *resets):
        """Nothing happened that the chip would not do. resets, if given: all
        since power-on, by whom and into what."""
        if resets:
            self.assertEqual([(reset.by, reset.to) for reset in state.resets], list(resets))
        self.assertEqual((state.error, state.faults, state.violations, state.ignored_writes,
                          state.bad_windows), (None, [], [], [], []))

    def assertStays(self, device, seconds, flags=mh.FLAG_BOOTLOADER | mh.FLAG_XTAL):
        """The bootloader waits so long without starting anything."""
        before = clock.state().resets
        clock.sleep(seconds)
        self.assertEqual(clock.state().resets, before)
        self.assertEqual(device.ping_raw()[1], flags)

    def in_parallel(self, function, cases):
        """Several displays at the same time."""
        with concurrent.futures.ThreadPoolExecutor(chipsim.MAX_PARALLEL) as pool:
            futures = {name: pool.submit(function, *case) for name, case in cases.items()}
        results = {}
        for name, future in futures.items():
            with self.subTest(name):
                results[name] = future.result()
        return results


POWER_ON = [("power", "LDROM"), ("firmware", "APROM")]
UPDATE = [("firmware", "LDROM"), ("firmware", "APROM")]
RESCUE = mh.FLAG_BOOTLOADER | mh.FLAG_XTAL | mh.FLAG_RESCUE
# Looks like a firmware, but never answers: "b ." at address 8
HANGING = struct.pack("<2I2H", 0x20000FF0, 8 | 1, 0xE7FE, 0xE7FE)


class SimulatorTest(DisplayTest):
    """The serial port of the simulated display, and the time in which it lives."""

    def test_port(self):
        display = self.display(NEW, on=False)
        port = clock.serial()
        with self.assertRaises(serial.SerialException):
            port.open()                                 # nothing there yet
        display.power(True)
        display.sleep(1)
        port.open()
        port.timeout = 0.25
        before = display.now
        self.assertEqual(port.read(8), b"")
        self.assertAlmostEqual(display.now - before, 0.25, places=6)
        port.write(firmware.frame(mh.CMD_PING))
        self.assertEqual(port.read(1), b"\x5a")
        self.assertGreater(port.in_waiting, 10)
        port.reset_input_buffer()
        self.assertEqual(port.in_waiting, 0)
        # the display is gone, and comes back under another name because of the
        # old port that is still open
        display.power(False)
        for use in (lambda: port.read(1), lambda: port.write(b"x"), port.reset_input_buffer):
            with self.assertRaises(serial.SerialException):
                use()
        display.power(True)
        display.sleep(1)
        with self.assertRaises(serial.SerialException):
            clock.serial().open()
        port.close()
        with self.assertRaises(serial.SerialException):
            port.open()
        display.power(False)
        display.power(True)
        display.sleep(1)
        port.open()

    def test_baud_rate(self):
        """J1 needs the right one, for USB it means nothing."""
        self.display(NEW, model="uart").sleep(1)
        with self.assertRaisesRegex(AssertionError, "9600 baud"):
            self.connect(baud=9600)
        self.assertEqual(self.connect().ping()[0], version_in(NEW))
        self.display(NEW).sleep(1)
        self.assertEqual(self.connect(baud=9600).ping()[0], version_in(NEW))

    def test_crash(self):
        """That must not look like a display that is gone."""
        display = self.display(NEW)
        device = self.connect()
        display.process.kill()
        display.process.wait()
        for use in device.ping, lambda: device.flash_firmware(NEW), display.state:
            with self.assertRaisesRegex(live.SimulationError, "crashed"):
                use()
        display.end()
        nothing = [sys.executable, "-c", ""]
        with mock.patch.object(chipsim, "command_line", return_value=nothing), \
                self.assertRaisesRegex(live.SimulationError, "crashed"), \
                live.Display(NEW) as display:
            display.sleep(1)

    def test_without_a_bootloader(self):
        display = live.Display(NEW, cbs=0)
        self.addCleanup(display.end)
        clock.here.display = display
        display.power(True)
        display.sleep(1)
        with self.assertRaisesRegex(live.SimulationError, "there is none"):
            self.connect().enter_bootloader()

    def test_waits_that_are_left_out(self):
        """The simulator does not go through every round of a loop that only
        waits. That must not change anything."""
        def life(model, every_round):
            display = self.display(HANGTEST, "boot_usb", model, every_round=every_round)
            display.sleep(1.2345)
            device = self.connect()
            times = [display.now]
            device.enter_bootloader()
            times.append(display.now)
            display.sleep(3.3333)
            device.ping_raw()
            times.append(display.now)
            self.flash(device, NEW)
            display.touch(FINGER)
            device.touch()
            return times, display.ask("state")

        states = self.in_parallel(life, {
            (model, every): (model, every) for model in ("pc", "uart") for every in (0, 1)})
        for model in "pc", "uart":
            self.assertEqual(states[model, 0][0], states[model, 1][0])
            for name, value in states[model, 1][1].items():
                self.assertTrue(states[model, 0][1][name] == value, name)


class PowerOnTest(DisplayTest):
    def test_firmware_starts(self):
        """The bootloader listens on J1 for 300 ms, then it starts the firmware."""
        def start(bootloader, model, crystal):
            display = self.display(NEW, bootloader, model, crystal=crystal)
            if model == "uart":
                display.sleep(0.5)          # a byte in the 300 ms would keep the bootloader
            device = self.connect(timeout=0.1)
            while True:
                try:
                    name, flags = device.ping_raw()
                    break
                except mh.Mel007Error:
                    self.assertLess(display.now, 2)
            self.assertEqual(name, version_in(NEW))
            self.assertEqual(flags, mh.FLAG_PAL | mh.FLAG_TONE | (mh.FLAG_XTAL if crystal else 0)
                             | (0 if model == "uart" else mh.FLAG_USB))
            state = display.state()
            self.assertSound(state, *POWER_ON)
            self.assertTrue(300 < state.resets[1].ms < 420, state.resets)
            return display.now

        for name, seconds in self.in_parallel(start, {
                "USB": ("boot_usb", "pc", 1), "USB, Pi": ("boot_usb", "pi", 1),
                "J1": ("boot", "uart", 1), "J1, no crystal": ("boot_usb", "uart", 0)}).items():
            self.assertLess(seconds, 1.2, name)

    def test_finger_on_the_screen(self):
        """Then the bootloader stays, even if the firmware hangs from the start."""
        def rescue(image, bootloader, model):
            display = self.display(image, bootloader, model, on=False)
            display.touch(FINGER)
            display.power(True)
            display.sleep(1)
            tone, = [tone for tone in display.state().tones if tone.hz > 100]
            self.assertTrue(300 < tone.ms < 450 and 1000 < tone.hz < 2000, tone)
            device = self.connect()
            self.assertEqual(device.ping_raw()[1], RESCUE)
            display.touch(None)
            self.assertStays(device, 65, RESCUE)        # without the finger, and with no limit
            device.close()
            with self.assertRaisesRegex(mh.Mel007Error, "rescue mode"):
                ms.open_display("/dev/mel007")          # the bridge leaves it alone
            device = self.connect()
            self.flash(device, NEW)
            self.assertSound(display.state(), ("power", "LDROM"), ("firmware", "APROM"))

        self.in_parallel(rescue, {
            "USB": (NEW, "boot_usb", "pc"), "USB, hangs": (HANGING, "boot_usb", "pc"),
            "J1": (NEW, "boot", "uart"), "J1, hangs": (HANGING, "boot_usb", "uart")})

    def test_first_moments_on_j1(self):
        """mel007_host.py PORT rescue: switch the display off and on meanwhile."""
        def rescue(image, bootloader, crystal):
            display = self.display(image, bootloader, "uart", crystal=crystal)
            display.sleep(1)
            device = self.connect()
            display.power(False, after=0.4)
            display.power(True, after=0.9)
            name = device.rescue()
            self.assertIn("MEL007-BL 0.3", name)
            self.flash(device, NEW)
            self.assertSound(display.state(), *POWER_ON, *POWER_ON)

        self.in_parallel(rescue, {
            "boot_usb": (HANGING, "boot_usb", 1), "boot": (HANGING, "boot", 1),
            "good firmware": (NEW, "boot_usb", 1), "no crystal": (HANGING, "boot", 0)})


class UpdateTest(DisplayTest):
    def test_there_and_back(self):
        """From the release 0.4.0 to this firmware, back, and once more."""
        old = old_firmware()

        def update(bootloader, model):
            display = self.display(old, bootloader, model)
            display.sleep(1)
            device = self.connect()
            seconds = [self.flash(device, image) for image in (NEW, old, NEW)]
            self.assertSound(display.state(), *POWER_ON, *UPDATE * 3)
            return seconds

        for name, seconds in self.in_parallel(update, {
                "USB": ("boot_usb", "pc"), "USB, Pi": ("boot_usb", "pi"),
                "J1": ("boot_usb", "uart"), "J1 only": ("boot", "uart")}).items():
            self.assertLess(max(seconds), 4, name)

    def test_slowest_flash(self):
        """The largest image, and a flash that is as slow as the data sheet
        allows: the display does not answer for 2.6 s while it erases."""
        display = self.display(NEW, erase_ms=40, write_us=55)
        device = self.connect()
        rest = np.random.default_rng(1).bytes(mh.APROM_SIZE - len(NEW))
        self.flash(device, NEW + rest)
        self.assertSound(display.state(), *POWER_ON, *UPDATE)

    def test_bad_word_in_the_flash(self):
        """Reading back finds it, and the bootloader stays for another try. Wrong
        vectors can still look right, so the host tool erases them again."""
        def update(bootloader, model, address, part):
            display = self.display(HANGTEST, bootloader, model, bad_word=address)
            display.sleep(1)
            device = self.connect()
            with self.assertRaisesRegex(mh.Mel007Error, "verify failed at 0x%05x" % part):
                device.flash_firmware(NEW, log=lambda text: None)
            state = display.state()
            erased = [change.address for change in state.flash_changes if change.what == "erase"]
            self.assertEqual(erased.count(0), 2 if part == 0 else 1)
            self.assertFalse(looks_valid(state.aprom))
            self.assertStays(device, 65)
            display.set(bad_word=-1)
            self.flash(device, NEW)
            self.assertSound(display.state(), *POWER_ON, *UPDATE)

        code = 8 + 3 * mh.READ_CHUNK
        self.in_parallel(update, {
            "USB, start address": ("boot_usb", "pc", 4, 0),
            "USB, code": ("boot_usb", "pc", code + 4, code),
            "J1, stack pointer": ("boot", "uart", 0, 0),
            "J1, first word": ("boot", "uart", 8, 8)})

    def test_old_firmware_misses_the_bootloader(self):
        """In 0.4.0 an interrupt at the wrong moment leads back into the
        firmware. That does no harm, and the next try works."""
        display = self.display(old_firmware())
        display.sleep(1)
        device = self.connect()
        display.set(tick_after_write=0x50000100)        # REGWRPROT: always in that moment
        device._wait_for = functools.partial(device._wait_for, timeout=0.6)     # not 10 s
        with self.assertRaisesRegex(mh.Mel007Error, "bootloader does not answer"):
            device.flash_firmware(NEW, log=lambda text: None)
        state = display.state()
        self.assertEqual(state.flash_changes, [])
        self.assertEqual(state.resets[-1].to, "APROM")
        display.set(tick_after_write=0)
        device.close()
        self.flash(self.connect(), NEW)

    def test_program_ends_in_the_middle(self):
        """Nobody goes on with the update: Ctrl-C, or the computer is switched off."""
        class Ended(Exception):
            pass

        def update(last_words, half_a_frame):
            def log(text):
                if text.startswith(last_words):
                    raise Ended

            display = self.display(HANGTEST)
            device = self.connect()
            with self.assertRaises(Ended):
                device.flash_firmware(NEW, log)
            if half_a_frame:
                device.ser.write(firmware.frame(mh.CMD_WRITE, bytes(260))[:100])
            device.close()
            display.sleep(70)                           # there is nothing it could start
            self.assertSound(display.state(), *POWER_ON, UPDATE[0])
            self.flash(self.connect(), NEW)

        self.in_parallel(update, {
            "erased": ("erased", False), "written": ("written", False),
            "in a frame": ("erased", True)})

    def test_bootloader_waits(self):
        """After the command BOOTLOADER for 60 s, then the firmware starts again.
        No watchdog cuts that short, also if its oscillator is too fast."""
        def wait(image, options):
            display = self.display(image, **options)
            display.sleep(1)
            device = self.connect()
            device.enter_bootloader()
            self.assertStays(device, 20)
            self.assertStays(device, 59)
            device.close()
            display.sleep(65)
            self.assertEqual(self.connect().ping()[0], version_in(image))
            state = display.state()
            self.assertSound(state, *POWER_ON, *UPDATE)
            self.assertFalse(any(reset.watchdog_on for reset in state.resets))

        self.in_parallel(wait, {"nominal": (HANGTEST, {}), "fast": (NEW, {"slow_clock": 15000})})


class PowerCutTest(DisplayTest):
    """The power fails during an update. Afterwards there is a whole firmware or
    a bootloader that waits, and the next update works. In two short moments a
    broken firmware can be left that starts: then it takes a finger on the
    screen, see test_what_only_looks_valid."""
    PAGE, WORD = 0.020, 40e-6           # seconds to erase and to write
    # What starts afterwards, for each thing that the display was doing
    STARTS = {"waiting": "old", "erasing": "bootloader", "writing": "bootloader",
              "comparing": "bootloader", "writing the vectors": "bootloader",
              "comparing the vectors": "new", "running": "new"}
    ONLY_LOOKS_VALID = "first page, begin", "start address, almost"

    def start(self, **options):
        display = self.display(HANGTEST, **options)
        display.sleep(1)
        return display, self.connect()

    def moments(self):
        """{name: (when, what the display is doing)}, in seconds since power-on.
        They are the same each time."""
        display, device = self.start()
        self.flash(device, NEW)
        state = display.state()
        erased, written = ([change.ms / 1000 for change in state.flash_changes
                            if change.what == what] for what in ("erase", "write"))
        self.assertEqual((len(erased), len(written)), (-(-len(NEW) // 512), len(NEW) // 4))
        self.assertEqual([change.address for change in state.flash_changes[-3:]],
                         [len(NEW) - 4, 0, 4])          # the vectors come last
        bootloader, run = (reset.ms / 1000 for reset in state.resets[-2:])
        code, sp, pc = written[-3:]
        half = self.WORD / 2
        return {
            "bootloader starts": (bootloader + 0.002, "waiting"),
            "its USB starts": (bootloader + 0.15, "waiting"),
            "before the first page": (erased[0] - 1e-5, "waiting"),
            "first page, begin": (erased[0] + 0.005 * self.PAGE, "erasing"),
            "first page, half": (erased[0] + self.PAGE / 2, "erasing"),
            "first page, almost": (erased[0] + 0.99 * self.PAGE, "erasing"),
            "second page, half": (erased[1] + self.PAGE / 2, "erasing"),
            "a page in the middle": (erased[len(erased) // 2] + self.PAGE / 4, "erasing"),
            "last page": (erased[-1] + self.PAGE / 2, "erasing"),
            "all erased": (written[0] - 1e-5, "erasing"),
            "first word, half": (written[0] + half, "writing"),
            "first block": (written[40] + self.WORD, "writing"),
            "a quarter": (written[len(written) // 4] + half, "writing"),
            "one half": (written[len(written) // 2] + half, "writing"),
            "three quarters": (written[3 * len(written) // 4] + half, "writing"),
            "last word, half": (code + half, "writing"),
            "comparing, begin": (code + self.WORD + 1e-5, "comparing"),
            "comparing, middle": ((code + sp) / 2, "comparing"),
            "comparing, end": (sp - 1e-5, "comparing"),
            "stack pointer, half": (sp + half, "writing the vectors"),
            "between the vectors": ((sp + self.WORD + pc) / 2, "writing the vectors"),
            "start address, half": (pc + half, "writing the vectors"),
            "start address, almost": (pc + 0.95 * self.WORD, "writing the vectors"),
            "start address written": (pc + self.WORD + 1e-6, "comparing the vectors"),
            "comparing again": ((pc + self.WORD + run) / 2, "comparing the vectors"),
            "new firmware starts": (run + 0.05, "running"),
        }

    def doing(self, state, when):
        """What the display was doing at that moment, as its history shows."""
        if [reset for reset in state.resets if reset.ms < 1000 * when][-1].to == "APROM":
            return "running"
        if not state.flash_changes:
            return "waiting"
        last = state.flash_changes[-1]
        if last.what == "erase":
            return "erasing"
        vectors = " the vectors" if last.address < 8 else ""
        complete = last.address in (len(NEW) - 4, 4) and when > last.ms / 1000 + self.WORD
        return ("comparing" if complete else "writing") + vectors

    def cut(self, when, doing, finger=False, **options):
        """The host tool notices it, and the power comes back later."""
        display, device = self.start(**options)
        display.power(False, after=when - display.now)
        with self.assertRaises(PORT_ERRORS):
            device.flash_firmware(NEW, log=lambda text: None)
        self.assertLess(display.now, when + 15)
        device.close()
        display.touch(FINGER if finger else None)
        display.power(True, after=0.5)
        display.sleep(1)
        self.assertEqual(self.doing(display.state(), when), doing)
        return display, self.connect()

    def test_any_moment(self):
        def update(when, doing):
            display, device = self.cut(when, doing)
            flags = device.ping_raw()[1]
            aprom = display.state().aprom
            starts = self.STARTS[doing]
            if starts == "bootloader":
                self.assertFalse(looks_valid(aprom))
                self.assertStays(device, 65)
            else:
                self.assertEqual(flags & mh.FLAG_BOOTLOADER, 0)
                self.assertTrue(aprom == (in_flash(HANGTEST) if starts == "old"
                                          else in_flash(NEW, in_flash(HANGTEST))))
            self.flash(device, NEW)
            self.assertSound(display.state())

        moments = {name: moment for name, moment in self.moments().items()
                   if name not in self.ONLY_LOOKS_VALID}
        self.assertGreaterEqual(len(moments), 20)
        self.in_parallel(update, moments)

    def test_what_only_looks_valid(self):
        """The worst cases: the erase has just begun, and the code is damaged while
        the vectors still look right, or the last word is almost written, and the
        start address is a wrong one that looks right. The bootloader would start
        this firmware. A finger on the screen keeps it from doing that."""
        def update(when, doing):
            whole = in_flash(HANGTEST), in_flash(NEW, in_flash(HANGTEST))
            for seed in range(1, 41):           # which bits have changed is a matter of luck
                display, device = self.cut(when, doing, finger=True, seed=seed)
                aprom = display.state().aprom
                if looks_valid(aprom) and aprom not in whole:
                    break
            else:
                self.fail("this never happened")
            self.assertEqual(device.ping_raw()[1], RESCUE)
            self.flash(device, NEW)
            self.assertSound(display.state())

        moments = self.moments()
        self.in_parallel(update, {name: moments[name] for name in self.ONLY_LOOKS_VALID})


class WatchdogTest(DisplayTest):
    """What the watchdog leads to when the bootloader comes first."""
    CLOCK = 40000                       # Hz, 4 times too fast: comes after 1.6 s

    def hang(self, how, finger, **options):
        """Returns the display when something answers again, and its flags."""
        display = self.display(HANGTEST, slow_clock=self.CLOCK, **options)
        display.sleep(1)
        device = self.connect()
        device.ping()
        display.touch(finger)
        device.request(HANG, bytes([how]))
        device.close()
        display.sleep(3)
        device = self.connect()
        return display, device, device.ping_raw()[1]

    def test_finger_on_the_hanging_screen(self):
        """The interrupt of the watchdog starts the firmware, never the rescue mode.
        That needs the NMI, except for hang 1. If the chip does not make the
        interrupt the NMI (nmi=0), only the reset helps, and the finger leads into
        the rescue mode as in test_only_its_reset_helps."""
        def hang(how, nmi):
            display, device, flags = self.hang(how, FINGER, nmi=nmi)
            resets = POWER_ON + [("firmware", "APROM")]
            if nmi == 0 and how != 1:
                self.assertEqual(flags, RESCUE)
                self.assertEqual(device.run_firmware(), version_in(HANGTEST))
                flags = device.flags
                resets.insert(2, ("watchdog", "LDROM"))
            self.assertEqual(flags & (mh.FLAG_BOOTLOADER | mh.FLAG_HANG), mh.FLAG_HANG)
            state = display.state()
            self.assertEqual([(reset.by, reset.to) for reset in state.resets], resets)
            self.assertEqual((state.ignored_writes, len(state.faults)), ([], how == 3))

        self.in_parallel(hang, {(how, nmi): (how, nmi) for how in (1, 2, 3, 4)
                                for nmi in (0, 1, 2)})

    def test_only_its_reset_helps(self):
        """Then the bootloader starts, and it cannot tell that from power-on. The
        manual does not say whether RSTSRC still names the watchdog when the
        bootloader has started the firmware; if not, the PING does not either."""
        def hang(finger, keep_sources):
            display, device, flags = self.hang(5, finger, keep_sources=keep_sources)
            resets = POWER_ON + [("watchdog", "LDROM")]
            if finger:
                self.assertEqual(flags, RESCUE)
                display.touch(None)
                self.assertStays(device, 65, RESCUE)
                self.assertEqual(device.run_firmware(), version_in(HANGTEST))
                flags = device.flags
            self.assertSound(display.state(), *resets, ("firmware", "APROM"))
            self.assertEqual(flags & (mh.FLAG_BOOTLOADER | mh.FLAG_HANG),
                             mh.FLAG_HANG if keep_sources else 0)

        self.in_parallel(hang, {
            (finger, keep): (finger, keep) for finger in (None, FINGER) for keep in (1, 0)})

    # What if the firmware did not stop the watchdog before BOOTLOADER, and the
    # restart did not either? Both would have to go wrong.

    def test_watchdog_goes_on_in_the_bootloader(self):
        """An update at once is over before it comes. If the host waits first, the
        display is back in its firmware, and can be updated from there."""
        display = self.display(HANGTEST, watchdog_stays=1)
        display.sleep(1)
        device = self.connect()
        self.flash(device, NEW)
        device.enter_bootloader()
        device.close()
        display.sleep(20)
        state = display.state()
        self.assertSound(state, *POWER_ON, *UPDATE, UPDATE[0], ("watchdog", "LDROM"),
                         ("firmware", "APROM"))
        self.assertTrue(state.resets[-3].watchdog_on)
        self.flash(self.connect(), HANGTEST)

    def test_watchdog_cuts_an_update_short(self):
        """Its reset stops it at last. The bootloader finds no firmware then and
        waits, and the next update works."""
        display = self.display(HANGTEST, watchdog_stays=1, slow_clock=70000)
        display.sleep(1)
        device = self.connect()
        with self.assertRaises(PORT_ERRORS):
            device.flash_firmware(NEW, log=lambda text: None)
        device.close()
        display.sleep(20)
        state = display.state()
        self.assertSound(state, *POWER_ON, UPDATE[0], ("watchdog", "LDROM"))
        self.assertFalse(looks_valid(state.aprom))
        self.assertTrue(state.flash_changes)
        self.flash(self.connect(), NEW)


class BridgeTest(DisplayTest):
    """The whole bridge, "mel007_screen.py run", with the real firmware."""

    def test_page_touch_and_hang(self):
        for model in "pc", "pi":
            with self.subTest(model):
                self.run_bridge(model)

    def run_bridge(self, model):
        display = self.display(HANGTEST, model=model, slow_clock=WatchdogTest.CLOCK)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        screen_file = os.path.join(folder.name, "Xvfb_screen0")
        page, other = testpics.page(0), testpics.page(1)
        screen.write_xwd(screen_file, page, 16, (0xF800, 0x07E0, 0x001F))
        devices, events, logs = [], [], []

        def shows(picture):
            np.testing.assert_array_equal(display.state().picture, picture)

        def draw():
            shows(page)
            with open(screen_file, "r+b") as f:
                f.seek(-other.nbytes, os.SEEK_END)
                f.write(other.astype("<u2").tobytes())

        def hang():
            shows(other)
            devices[-1].request(HANG, b"\x02")

        steps = [(3.0, draw), (4.0, lambda: display.touch((1892, 1849))),
                 (4.5, lambda: display.touch(None)), (5.0, hang)]

        def should_stop():
            """The bridge asks for this all the time, but never inside a frame."""
            if steps and display.now > steps[0][0]:
                steps.pop(0)[1]()
            return display.now > 12

        def open_display(port):
            device, name = real_open(port)
            self.assertEqual(name, version_in(HANGTEST))
            devices.append(device)
            return device, name

        real_open = ms.open_display
        pointer = mock.Mock(event=lambda *event: events.append(event))
        args = ms.make_parser().parse_args([
            "run", "--port", "/dev/mel007", "--fbdir", folder.name, "--moonraker=",
            "--calibration", os.path.join(folder.name, "none.json")])
        bridge = {"open_display": open_display, "make_pointer": lambda *_: pointer,
                  "log": logs.append}
        with mock.patch.multiple(ms, **bridge):
            ms.cmd_run(args, should_stop)
        self.assertEqual(steps, [])
        shows(other)                    # drawn again after the restart
        self.assertEqual([kind for kind, _, _ in events], ["down", "up"])
        for _, x, y in events:
            self.assertTrue(abs(x - 240) < 8 and abs(y - 160) < 8, events)
        self.assertEqual(len(devices), 2)
        self.assertIn("the display restarted by itself after a hang (watchdog)", logs)
        self.assertSound(display.state(), *POWER_ON, ("firmware", "APROM"))


if __name__ == "__main__":
    unittest.main()
