# Tests for the guided check of a display (tools/mel007_check.py): a simulated
# display on the simulated line of test_reconnect.py, a person with prepared answers,
# and a simulated clock.
#
#   python -m unittest tests.test_check -v
import contextlib
import io
import json
import os
import re
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _d in ("tools", "pi", "tests"):
    sys.path.insert(0, os.path.join(ROOT, _d))

import mel007_bench as bench        # noqa: E402
import mel007_check as check        # noqa: E402
import mel007_host as mh            # noqa: E402
import mel007_screen as ms          # noqa: E402
import mel007_testpics as testpics  # noqa: E402
import test_firmware as firmware    # noqa: E402
import test_reconnect as reconnect  # noqa: E402
from mel007_sim import Mel007Sim    # noqa: E402
from test_firmware import chipsim   # noqa: E402

OLD, NEW, SLOW = "MEL007-FW 0.4.0", "MEL007-FW 0.5.0", "MEL007-FW 0.5.0-slow"
HANG = NEW + "-hangtest"
ALL = ["link", "speed", "picture", "sound", "touch", "watchdog"]


def image(version, size=3000):
    """A file that looks like a firmware."""
    data = struct.pack("<II", 0x20001000, 0xC1) + bytes(200) + version.encode() + b"\0"
    return data + bytes(range(256)) * (size // 256 + 1)


class Terminal(io.StringIO):
    """Standard input with a person in front of it. The answers come from Person."""

    def isatty(self):
        return True


class Display(reconnect.UsbDisplay):
    """Runs the firmware that was written to it, as far as its version says what it can.
    The one that ends with -hangtest hangs on command 0x7F, and its watchdog starts it
    again."""

    BEEP_MS = 2000                      # like firmware 0.5.0
    watchdog = 6.6                      # seconds, None: it does nothing
    tells = True                        # the first PING says that it has hung
    nmi = True                          # the interrupt of the watchdog always gets through
    last_start = b"\0\1\0"              # what command 0x7F answers, as in the chip simulator
    bootloader_time = None              # seconds until something restarts the bootloader
    finger = None                       # error of the taps in pixels
    cross = (0, 0)
    late = 0.0                          # seconds that each answer takes longer
    writes = 0

    def __init__(self, **options):
        super().__init__(**options)
        self.orders = []                # (ms, Hz) of all BEEPs, also those with 0 ms

    def install(self, version):
        self.aprom[:] = image(version).ljust(mh.APROM_SIZE, b"\xff")
        self.power_on()

    def power_on(self):
        super().power_on()
        found = re.search(rb"MEL007-FW [ -~]+", self.aprom)
        if found:
            self.fw_name = found.group().decode()
        number = [int(n) for n in re.findall(r"\d+", self.fw_name)[1:4]]
        self.pal = number >= [0, 3, 3]
        self.more_flags = mh.FLAG_TONE if number >= [0, 5, 0] else 0
        if self.bootloader and self.bootloader_time:
            self.line.clock.after(self.bootloader_time, self._restart)

    def write(self, data):
        """Forgets a frame that does not go on for 100 ms."""
        self.writes += 1
        last = self.writes
        self.line.clock.after(0.1, lambda: self.inbuf.clear() if self.writes == last else None)
        return super().write(data)

    def _reply(self, cmd, status, payload=b""):
        self.line.clock.now += self.late
        if payload:                     # else it is no answer to a good PING
            super()._reply(cmd, status, payload)
            if cmd == mh.CMD_PING:      # like the firmware: it says so once
                self.more_flags &= ~mh.FLAG_OVERFLOW
        else:
            Mel007Sim._reply(self, cmd, status)

    def _firmware(self, cmd, p):
        if cmd == check.CMD_HANG and self.fw_name.endswith("-hangtest"):
            if len(p) != 1 or p[0] > 5:
                return self._reply(cmd, 3)
            self._reply(cmd, 0, self.last_start)
            if p[0]:
                self._hang(p[0])
        else:
            if cmd == mh.CMD_BEEP:
                self.orders.append(struct.unpack("<2H", p))
            elif cmd == mh.CMD_FILL and p[:8] == struct.pack("<4H", 0, 0, 480, 320):
                self.cross = None       # what comes now is a new one, also in the same place
            super()._firmware(cmd, p)

    def _hang(self, how):
        # in the first case the USB interrupt goes on taking what the host sends
        self.line.clock.after(0.001, lambda: setattr(self.line, "mute" if how == 1 else "hang",
                                                     True))
        # the interrupt is enough for the first, not for the last
        interrupt = how == 1 or how != 5 and self.nmi
        self.last_start = b"\1\x21\0" if interrupt else b"\0\5\0"
        if self.watchdog:
            self.line.clock.after(self.watchdog, self._bite)

    def _bite(self):
        self.line.unplug()
        self.line.clock.after(self.restart_time, self.switch_on)

    def switch_on(self, after_hang=True):
        self.line.hang = self.line.mute = False
        self.power_on()
        self.more_flags |= mh.FLAG_HANG if after_hang and self.tells else 0
        self.line.plug()

    def tap(self):
        """Somebody taps each yellow cross half a second after it has appeared."""
        rows, columns = np.nonzero(self.fb == 0xFFE0)
        cross = (columns.mean(), rows.mean()) if len(rows) else None
        now = self.line.clock.now
        if cross != self.cross:
            self.cross, self.since = cross, now
        if cross is None or self.finger is None or not 0.5 < now - self.since < 0.8:
            return False, 0, 0
        (ax, _, x0), (_, by, y0) = ms.Calibration().m
        return (True, round((cross[0] + self.finger - x0) / ax), round((cross[1] - y0) / by))


class Person:
    """Answers the questions. The usual answers are those for a good display; others are
    (part of a question, answer or function) and are used up in this order."""

    USUAL = (("to the display now", "y"), (check.QUESTION, "n"), ("Did ", "y"),
             ("tuner app show", ""), ("And now, is it quiet", "y"), ("What is wrong", ""),
             ("Press Enter", ""), ("Stop it for the check", "y"))

    def __init__(self, *others, stop_at=None):
        self.others, self.asked, self.stop_at = list(others), [], stop_at

    def __call__(self, prompt):
        self.asked.append(prompt)
        if len(self.asked) == self.stop_at:
            stop()
        found = next((item for item in self.others if item[0] in prompt), None)
        if found:
            self.others.remove(found)
        else:
            found = next(item for item in self.USUAL if item[0] in prompt)
        answer = found[1]
        return answer() if callable(answer) else answer


def stop():
    raise KeyboardInterrupt


class CheckTest(reconnect.LineTest):
    def setUp(self):
        super().setUp()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = folder.name
        self.sim = Display(usb=True)
        self.line.sim, self.sim.line = self.sim, self.line
        self.sim.install(NEW)
        self.sim.touch_script, self.sim.finger = self.sim.tap, 5
        self.clock.strftime = lambda form: "2026-01-02 03:04"
        self.service = mock.Mock(**{"running.return_value": False})
        for patch in (mock.patch.object(check, "time", self.clock),
                      mock.patch.object(bench, "time", self.clock),
                      mock.patch.object(ms, "log"),
                      mock.patch.object(sys, "stdin", Terminal()),
                      mock.patch.object(check, "Service", return_value=self.service),
                      mock.patch.object(check, "ERRORS",
                                        check.ERRORS + (reconnect.TermiosError,))):
            patch.start()
            self.addCleanup(patch.stop)

    def file(self, version, data=None):
        path = os.path.join(self.folder, version.replace(" ", "_") + ".bin")
        with open(path, "wb") as f:
            f.write(data or image(version))
        return path

    def check(self, *options, answers=(), stop_at=None):
        """Runs the program; returns its exit code. The last step is in self.end, the
        others are in self.results."""
        self.person, out = Person(*answers, stop_at=stop_at), io.StringIO()
        path = os.path.join(self.folder, "report.json")
        with mock.patch("builtins.input", self.person), contextlib.redirect_stdout(out):
            code = check.main(["/dev/mel007", "--report", path, "--calibration",
                               os.path.join(self.folder, "none.json"), *options])
        self.out = out.getvalue()
        self.assertFalse(any(port.is_open for port in self.line.ports))
        self.service.start.assert_called_with()
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                self.report = json.load(f)
            with open(path[:-5] + ".txt", encoding="utf-8") as f:
                self.text = f.read()
            self.end = self.report["steps"][-1]
            self.assertEqual(self.end["step"], "end")
            self.results = [(s["title"], s["result"]) for s in self.report["steps"][:-1]]
            # nothing but the end can tell of a display that is not as it has to be
            self.assertEqual("THE DISPLAY IS NOT READY" in self.out, self.end["result"] == "FAILED")
        return code

    def of(self, title):
        return next(s for s in self.report["steps"] if s["title"] == title)


class StepTest(CheckTest):
    def test_good_display(self):
        self.assertEqual(self.check(), 0)
        self.assertEqual(self.results, [(name, "passed") for name in ALL[:-1]]
                         + [("watchdog", "skipped")])
        self.assertIn("mel007_hangtest.bin", self.of("watchdog")["reason"])
        self.assertEqual(self.report["result"], "nothing failed")
        self.assertEqual({s["firmware"] for s in self.report["steps"]}, {NEW})
        self.assertEqual(self.end["result"], "passed")
        self.assertEqual(self.of("picture")["answers"],
                         {name: "n" for name, _, _ in check.PICTURES})
        self.assertEqual(self.sim.beeps, [(200, 2700), (2000, 440)] + [(200, hz) for hz in (
            523, 587, 659, 698, 784, 880, 988, 1047)]
            + [(2000, 523), (2000, 1047), (2000, 1000)])
        self.assertIn("THE PITCH WAS NOT CHECKED: no tuner", self.of("sound")["facts"])
        self.assertGreater(self.of("speed")["numbers"]["results"]["page"]["ms"], 0)
        self.assertEqual(self.of("touch")["numbers"],
                         {"errors_px": [5.0] * 5, "calibrated": False})
        self.assertIn("6. watchdog", self.out)
        self.assertIn("Result: nothing failed (6 passed, 0 FAILED, 1 skipped)", self.text)

    def test_report_tells_nothing_about_the_computer(self):
        self.clock.after(1, self.line.unplug)
        self.assertEqual(self.check("--steps", "link"), 1)
        self.assertIn("SerialException", self.of("link")["reason"])
        for text in (self.text, json.dumps(self.report)):
            self.assertNotIn("/dev/", text)
            self.assertNotIn(os.path.basename(self.folder), text)
        self.assertEqual(set(self.report), {
            "tool", "started", "ended", "result", "steps", "python", "numpy", "machine", "model"})

    def test_what_the_display_shows_at_each_question(self):
        shown, texts = [], []

        def look():
            texts.append(self.sim.texts[-1:])
            shown.append(self.sim.fb.copy())
            return "n"

        for version in ("MEL007-FW 0.3.2", NEW):        # without and with BLIT_PAL
            with self.subTest(version=version):
                self.sim.install(version)
                shown.clear()
                texts.clear()
                self.assertEqual(self.check("--steps", "picture",
                                            answers=[(check.QUESTION, look)] * 5), 0)
                last_page = testpics.label_change(testpics.page(29 // 2 % 4), 29)
                for name, picture, expected in zip(
                        [p[0] for p in check.PICTURES], shown,
                        (testpics.solid(0x001F), testpics.checker(), check.dots_picture(),
                         check.framed_pattern(), last_page)):
                    np.testing.assert_array_equal(picture, expected, name)
                self.assertEqual(texts[3], [(10, 10, check.TITLE)])
                self.assertGreaterEqual(set(self.sim.frames), {
                    mh.CMD_FILL, *check.picture_commands(mock.Mock(pal=self.sim.pal))})
                self.assertEqual(self.sim.rle_pixel_errors, 0)

    def test_which_side_is_up(self):
        """The person has to know that before the first picture."""
        texts = []
        self.check("--steps", "picture", answers=[
            (check.SIDE_UP, lambda: texts.extend(self.sim.texts) or "")])
        self.assertEqual(texts, [(96, 10, check.SIDE_UP)])

    def test_dots_have_runs_of_many_lengths(self):
        part = check.dots_picture()[:, :160].reshape(-1)
        lengths = set(ms.split_runs(part, 1 << 20)[1].tolist())
        self.assertLessEqual(set(range(1, 17)), lengths)
        self.assertGreater(max(lengths), 2000)

    def test_wrong_picture(self):
        code = self.check("--steps", "picture", answers=[
            (check.QUESTION, "n"), (check.QUESTION, "r"), (check.QUESTION, "what?"),
            (check.QUESTION, "Y"), ("What is wrong", "left part, white dots")])
        self.assertEqual(code, 1)
        step = self.of("picture")
        self.assertEqual((step["result"], step["reason"]), ("FAILED", "wrong picture: fine lines"))
        self.assertEqual(list(step["answers"].values()), ["n", "y", "n", "n", "n"])
        self.assertIn("fine lines: left part, white dots", step["facts"])
        self.assertIn("--flash SLOW.bin --steps picture", self.out)
        self.assertEqual(self.out.count("chessboard"), 2)       # r shows it once more

    def test_old_firmware(self):
        for version in ("MEL007-FW 0.3.2", OLD):
            with self.subTest(version=version):
                self.sim.install(version)
                self.assertEqual(self.check(), 0)
                self.assertEqual(self.results, [
                    ("link", "passed"), ("speed", "passed"), ("picture", "passed"),
                    ("sound", "skipped"), ("touch", "passed"), ("watchdog", "skipped")])
                self.assertIn("0.5.0", self.of("sound")["reason"])

    def test_frames_of_the_link(self):
        """Lengths around those of one and two USB packets."""
        lengths, write = [], self.sim.write
        self.sim.write = lambda data: lengths.append(len(data)) or write(data)
        self.assertEqual(self.check("--steps", "link"), 0)
        self.assertLessEqual({62, 63, 64, 65, 66, 126, 127, 128, 129, 130}, set(lengths))

    def test_link_finds_faults(self):
        def answers(cmd, status):
            """The display answers this command with another status."""
            reply = self.sim._reply
            return mock.patch.object(self.sim, "_reply", lambda c, s, p=b"": reply(
                c, status if c == cmd else s, p))

        for patch, reason in (
                (answers(mh.CMD_BLIT_RLE, 3), "display says: bad arguments"),
                (answers(mh.CMD_PING, 0), "status 0 instead of 1 for a wrong CRC"),
                (answers(0x7E, 0), "status 0 instead of 2 for an unknown command"),
                (mock.patch.object(self.sim, "late", 0.06), "far too slow: 60 ms")):
            with self.subTest(reason=reason), patch:
                self.assertEqual(self.check("--steps", "link"), 1)
                self.assertIn(reason, self.of("link")["reason"])

    def test_flags_that_only_one_ping_tells(self):
        """Whichever PING it is: one of the random frames, of the benchmark, or the first."""
        def raised(flag, cmd, number):
            """The display sets the flag after so many of these commands."""
            command, count = self.sim._firmware, []

            def firmware_with_fault(c, p):
                command(c, p)
                count.append(c)
                if c == cmd and count.count(c) == number:
                    self.sim.more_flags |= flag
            return mock.patch.object(self.sim, "_firmware", firmware_with_fault)

        for name, cmd, number in (("link", mh.CMD_PING, 50), ("link", mh.CMD_TEXT, 5),
                                  ("speed", mh.CMD_PING, 50), ("speed", mh.CMD_TOUCH, 50),
                                  ("picture", mh.CMD_FILL, 5)):
            for flag, reason in ((mh.FLAG_OVERFLOW, "the display has lost data (receive overflow)"),
                                 (mh.FLAG_HANG, "the display has hung and started again")):
                with self.subTest(name=name, number=number, flag=flag), raised(flag, cmd, number):
                    self.assertEqual(self.check("--steps", name), 1)
                    self.assertEqual(self.of(name)["reason"], reason + " in this step")
                self.sim.more_flags = mh.FLAG_TONE | flag       # already before the check
                self.assertEqual(self.check("--steps", "touch"), 0)
                self.assertIn(reason + " before this step", self.of("touch")["facts"])

    def test_hang_during_a_step(self):
        def restart():
            self.sim.more_flags |= mh.FLAG_HANG
            return "n"

        self.assertEqual(self.check("--steps", "picture", answers=[
            (check.QUESTION, "n")] * 4 + [(check.QUESTION, restart)]), 1)
        self.assertIn("hung and started again in this step", self.of("picture")["reason"])

    def test_sound(self):
        self.assertEqual(self.check("--steps", "sound", answers=[
            ("steady", "r"), ("steady", ""), ("higher", "n")]), 1)
        self.assertEqual(self.of("sound")["answers"], {
            "beep": "y", "440 Hz": "n", "scale": "n", "change and stop": "y", "silence": "y"})
        self.assertEqual(self.sim.beeps[1:3], [(2000, 440)] * 2)
        self.sim.late = 2.0                     # it answers when the tone is over
        self.assertEqual(self.check("--steps", "sound"), 1)
        self.assertIn("nothing else while a tone plays", self.of("sound")["reason"])

    def test_pitch(self):
        for answers, hz, code in ((["440,3 Hz"], 440.3, 0), (["448"], 448, 0),
                                  (["132"], 132, 1), (["r", "a", "nan", "451"], 451, 1)):
            with self.subTest(answers=answers):
                self.sim.beeps.clear()
                self.assertEqual(self.check("--steps", "sound", answers=[
                    ("tuner app show", answer) for answer in answers]), code)
                step = self.of("sound")
                self.assertEqual(step["numbers"]["tuner_hz"], hz)
                self.assertEqual(step["reason"], "wrong sound: not 440 Hz" if code else "")
                self.assertIn("the tuner shows %g Hz" % hz, self.text)
                self.assertEqual(self.sim.beeps.count((2000, 440)), 1 + answers.count("r"))
                self.assertNotIn("NOT CHECKED", self.text)

    def test_tone_that_does_not_stop(self):
        """The program stops it, and before each step and at the end once more."""
        for quiet in "yn":
            with self.subTest(quiet=quiet):
                self.sim.orders.clear()
                self.assertEqual(self.check("--steps", "sound,touch", answers=[
                    ("Did it stop", "n"), ("And now, is it quiet", lambda quiet=quiet: (
                        self.assertEqual(self.sim.orders[-1][0], 0), quiet)[1])]), 1)
                self.assertEqual(self.of("sound")["answers"]["quiet after a stop command"], quiet)
                self.assertEqual(self.of("sound")["reason"], "wrong sound: silence")
                self.assertEqual("Pull the cable" in "".join(self.person.asked), quiet == "n")
                self.assertEqual([length for length, _ in self.sim.orders[-3:]], [0, 0, 0])

    def test_stopped_during_a_tone(self):
        beep = mh.Mel007.beep

        def interrupted(dev, length=100, frequency=2700):
            beep(dev, length, frequency)
            if length == 10000:
                raise KeyboardInterrupt

        with mock.patch.object(mh.Mel007, "beep", interrupted):
            self.assertEqual(self.check("--steps", "sound"), 1)
        self.assertEqual([length for length, _ in self.sim.orders[-2:]], [10000, 0])

    def test_no_long_tones_if_the_buzzer_is_silent(self):
        self.assertEqual(self.check("--steps", "sound", answers=[("short tone", "n")]), 1)
        self.assertEqual(self.sim.beeps, [(200, 2700)])
        self.assertEqual(self.of("sound")["reason"], "wrong sound: beep")

    def test_touch(self):
        for self.sim.finger, excused in (25, True), (90, False):    # that is no calibration
            self.assertEqual(self.check("--steps", "touch"), 1)
            self.assertIn("calibrate --port /dev/mel007", self.out)
            self.assertEqual(self.of("touch")["reason"],
                             "more than 15 pixels away: calibrate the touch")
            self.assertEqual(bool(self.of("touch")["excused"]), excused)
        self.sim.finger = None
        self.assertEqual(self.check("--steps", "touch"), 1)
        self.assertEqual(self.of("touch")["reason"], "no touch at 20,20")

    def test_touch_that_slips_once(self):
        """The same cross comes again, also if nobody has touched it."""
        for slip in (30, None):
            with self.subTest(slip=slip):
                text, command = [], self.sim._firmware

                def firmware_with_finger(cmd, p, slip=slip, text=text, command=command):
                    if cmd == mh.CMD_TEXT:
                        text.append(p[9:])
                        self.sim.finger = slip if len(text) == 2 else 5
                    command(cmd, p)

                with mock.patch.object(self.sim, "_firmware", firmware_with_finger):
                    self.assertEqual(self.check("--steps", "touch"), 0)
                self.assertEqual([t[-4:-1] for t in text[:-1]],
                                 [b"1/5", b"2/5", b"2/5", b"3/5", b"4/5", b"5/5"])
                self.assertEqual(self.of("touch")["numbers"]["errors_px"], [5.0] * 5)
                self.assertRegex(self.text, "cross at 460,20: (touch at 479,20, 19 pixels|no touch)")

    def test_touch_with_the_own_calibration(self):
        path = os.path.join(self.folder, "mine.json")
        ms.Calibration([[0.1543, 0.0, -53.4], [0.0, -0.1172, 377.3]]).save(path)
        self.assertEqual(self.check("--steps", "touch", "--calibration", path), 0)
        self.assertEqual(self.of("touch")["numbers"], {"errors_px": [0.0] * 5, "calibrated": True})

    def test_port_vanishes_for_a_moment(self):
        def pulled():
            self.line.unplug()
            self.clock.after(3, self.line.plug)
            return "n"

        code = self.check("--steps", "picture,link", answers=[(check.QUESTION, pulled)])
        self.assertEqual(code, 1)
        self.assertEqual(self.results, [("picture", "FAILED"), ("link", "passed")])
        self.assertNotIn("What does that mean", self.out)   # nobody has seen a wrong picture

    def test_compare(self):
        for rate, options, code in ((60000, (), 0), (120000, ("--compare",), 0),
                                    (30000, ("--compare",), 1)):
            self.line.RATE = rate
            path = os.path.join(self.folder, "before.json")
            self.assertEqual(self.check("--steps", "speed", *options, *[path] * len(options)), code)
            if rate == 60000:
                os.replace(os.path.join(self.folder, "report.json"), path)
        self.assertIn("slower than before: page, whole bridge, noise", self.of("speed")["reason"])
        self.assertNotIn("NOT MUCH FASTER", self.text)      # it is the same firmware
        with open(path, encoding="utf-8") as f:
            speed = json.load(f)["steps"][0]["numbers"]
        with open(path, "w", encoding="utf-8") as f:
            json.dump(speed, f)                 # as from mel007_screen.py bench --json
        self.assertEqual(check.load_speed(path), speed)

    def test_new_firmware_that_is_not_faster(self):
        """Not a failure, but nobody may overlook it."""
        path = os.path.join(self.folder, "before.json")
        self.sim.install(OLD)
        self.assertEqual(self.check("--steps", "speed"), 0)
        os.replace(os.path.join(self.folder, "report.json"), path)
        for rate, told in (70000, True), (300000, False):
            self.sim.install(NEW)
            self.line.RATE = rate
            self.assertEqual(self.check("--steps", "speed", "--compare", path), 0)
            self.assertEqual("NOT MUCH FASTER" in self.text, told)

    def test_far_too_slow(self):
        self.sim.late = 0.3
        self.assertEqual(self.check("--steps", "speed"), 1)
        self.assertEqual(self.of("speed")["reason"], "far too slow: more than 1000 ms for a page")

    def test_no_terminal(self):
        def nobody():
            raise EOFError

        self.assertEqual(self.check("--steps", "picture,link", answers=[("Enter", nobody)]), 1)
        self.assertIn("needs a terminal", self.out)
        self.assertEqual((self.results, self.report["result"]), ([("picture", "skipped")], "stopped"))

    def test_text_that_is_no_utf8(self):
        """From a terminal with another coding: Python refuses the bytes, or hands them over
        in a form that no file takes."""
        def refused():
            return b"wei\xdf".decode()

        self.assertEqual(self.check("--steps", "picture,link", answers=[
            (check.QUESTION, "y"), ("What is wrong", refused), ("What is wrong", "wei\udcdf")]), 1)
        self.assertEqual(self.results, [("picture", "FAILED"), ("link", "passed")])
        self.assertEqual(self.of("picture")["facts"], ["plain colours: wei?"])
        self.assertIn("plain colours: wei?", self.text)
        self.assertIn("without special letters", self.out)

    def test_full_disk(self):
        """The last good report stays."""
        write, files = open, []

        def full(name, mode="r", **options):
            files.append(name)
            file = write(name, mode, **options)
            if files.count(name) > 1 and mode == "w":       # not at the first step
                file.write = mock.Mock(side_effect=OSError(28, "No space left on device"))
            return file

        with mock.patch.object(check, "open", full, create=True), self.assertRaises(AssertionError):
            self.check("--steps", "link,touch")             # looks for the end in the report
        self.assertEqual([s["title"] for s in self.report["steps"]], ["link"])
        self.assertIn("No space left", self.out)
        self.assertIn("passed   touch", self.out)

    def test_no_display(self):
        self.line.unplug()
        self.assertEqual(self.check(), 1)
        self.assertIn("Is the cable in?", self.out)
        self.assertFalse(os.path.exists(os.path.join(self.folder, "report.json")))


class WatchdogTest(CheckTest):
    def setUp(self):
        super().setUp()
        self.sim.install(HANG)

    def test_good_image(self):
        """But it must not stay on the display."""
        self.assertEqual(self.check("--steps", "watchdog"), 1)
        self.assertEqual(self.results, [("watchdog", "passed")])
        self.assertEqual(self.of("watchdog")["excused"], "")
        self.assertEqual((self.end["result"], self.end["reason"]),
                         ("FAILED", "the test image must not stay on the display"))
        self.assertIn("--flash mel007.bin", self.out)
        numbers = self.of("watchdog")["numbers"]
        self.assertEqual(list(numbers), ["hang %d" % n for n in range(1, 6)])
        for n, hang in enumerate(numbers.values(), 1):
            self.assertAlmostEqual(hang.pop("seconds"), 7.1, delta=0.6)
            self.assertEqual(hang, {"first_ping": True, "second_ping": False,
                                    "cause": "000500" if n == 5 else "012100"})
        self.assertFalse(self.sim.bootloader)
        np.testing.assert_array_equal(self.sim.fb[200:], np.zeros((120, 480)))      # CHECK DONE

    def test_time_out_of_a_slow_oscillator(self):
        self.sim.watchdog = 13.1
        self.check("--steps", "watchdog")
        self.assertEqual(self.results, [("watchdog", "passed")])

    def test_interrupt_that_does_not_get_through(self):
        """Then only the reset helps, and that is not what the firmware counts on."""
        self.sim.nmi = False
        self.assertEqual(self.check("--steps", "watchdog"), 1)
        self.assertEqual(self.of("watchdog")["reason"], "; ".join(
            "hang %d: %s" % (n, check.NOT_THE_NMI) for n in (2, 3, 4)))

    def test_no_restart(self):
        self.sim.watchdog = None
        code = self.check("--steps", "watchdog", answers=[
            ("Switch it off and on", lambda: self.sim.switch_on(False) or "")] * 5)
        self.assertEqual(code, 1)
        self.assertEqual(self.of("watchdog")["reason"],
                         "; ".join("hang %d: no restart" % n for n in range(1, 6)))

    def test_bootloader_after_the_restart(self):
        """With CONFIG0.CBS = 0 it stays there if the host talks to it in time, as this
        program does over J1. For hang 5 that is no fault."""
        self.sim._bite = lambda: (self.sim.switch_on(), setattr(self.sim, "bootloader", True))
        self.assertEqual(self.check("--steps", "watchdog"), 1)
        self.assertEqual(self.of("watchdog")["reason"], "; ".join(
            "hang %d: %s" % (n, check.NOT_THE_NMI) for n in range(1, 5)))
        self.assertRegex(self.text, r"hang 5 .*: in the bootloader after \d")
        self.assertFalse(self.sim.bootloader)

    def test_flag_is_missing(self):
        self.sim.tells = False
        self.assertEqual(self.check("--steps", "watchdog"), 1)
        self.assertIn("hang 1: the PINGs do not tell", self.of("watchdog")["reason"])

    def test_something_restarts_the_bootloader(self):
        self.sim.bootloader_time = 6.6
        self.assertEqual(self.check("--steps", "watchdog"), 1)
        self.assertRegex(self.of("watchdog")["reason"], "^the bootloader did not wait for 20 s")
        self.assertFalse(self.sim.bootloader)

    def test_image_with_fewer_hangs(self):
        command = self.sim._firmware
        self.sim._firmware = lambda cmd, p: (
            self.sim._reply(cmd, 3) if cmd == check.CMD_HANG and p in (b"\0", b"\5")
            else command(cmd, p))
        self.check("--steps", "watchdog")
        self.assertEqual(self.results, [("watchdog", "passed")])
        self.assertEqual(len(self.of("watchdog")["numbers"]), 4)

    def test_stopped_while_the_bootloader_waits(self):
        sleep = self.clock.sleep

        def interrupted(seconds):
            if seconds == check.BOOTLOADER_WAIT:
                self.assertTrue(self.sim.bootloader)
                raise KeyboardInterrupt
            sleep(seconds)

        with mock.patch.object(self.clock, "sleep", interrupted):
            self.assertEqual(self.check("--steps", "watchdog"), 1)
        self.assertFalse(self.sim.bootloader)
        self.assertEqual(self.report["result"], "stopped")

    def test_stopped_several_times(self):
        """Ctrl-C twice, or the signals of a closed terminal: the first one stops the check,
        the others must not stop the cleanup, wherever it is."""
        sleep, first = self.clock.sleep, []

        def interrupted(seconds):
            if first or seconds == check.BOOTLOADER_WAIT:
                first.append(seconds)
                signal.raise_signal(signal.SIGTERM)
            sleep(seconds)

        with mock.patch.object(self.clock, "sleep", interrupted):
            self.assertEqual(self.check("--steps", "watchdog"), 1)
        self.assertGreater(len(first), 2)
        self.assertFalse(self.sim.bootloader)
        self.assertEqual(self.sim.texts[-1][2], "CHECK DONE")
        self.assertEqual((self.report["result"], self.end["firmware"]), ("stopped", HANG))

    def test_stopped_while_the_display_hangs(self):
        request = mh.Mel007.request

        def interrupted(dev, cmd, payload=b""):
            answer = request(dev, cmd, payload)
            if cmd == check.CMD_HANG:
                raise KeyboardInterrupt
            return answer

        with mock.patch.object(mh.Mel007, "request", interrupted):
            self.assertEqual(self.check("--steps", "watchdog"), 1)
        self.assertEqual(self.end["firmware"], HANG)
        self.assertFalse(self.line.hang or self.line.mute)


class FlashTest(CheckTest):
    def setUp(self):
        super().setUp()
        self.sim.install(OLD)
        # what the steps measure and draw is not the question here
        result = {"ms": 1.0, "kb_s": 1.0, "cpu_ms": 1.0, "max_ms": 1.0, "bytes": 1,
                  "cpu_percent": 1.0}
        for patch in (mock.patch.object(bench, "bench", lambda dev: dict.fromkeys(
                          bench.MEASUREMENTS, result)),
                      mock.patch.object(check, "PICTURES", check.PICTURES[2:4])):
            patch.start()
            self.addCleanup(patch.stop)

    def round(self, *options, **more):
        return self.check("--round", self.file(NEW), *options, **more)

    def writes(self):
        return [question for question in self.person.asked if "to the display now" in question]

    def on_display(self):
        self.assertFalse(self.sim.bootloader)
        data = image(self.sim.fw_name)
        self.assertEqual(self.sim.aprom[:len(data)], data)
        return self.sim.fw_name

    def test_flash(self):
        self.assertEqual(self.check("--flash", self.file(NEW)), 0)
        self.assertEqual(self.results, [("write " + NEW, "passed")])
        self.assertEqual(self.on_display(), NEW)
        self.assertRegex(self.out, NEW + r", \d+ bytes, SHA256 [0-9a-f]{64}")
        self.assertEqual(self.of("write " + NEW)["numbers"]["bytes"], len(image(NEW)))

    def test_no_pipe_writes(self):
        """yes | mel007_check.py ... --flash"""
        with mock.patch.object(sys, "stdin", io.StringIO("y\n" * 99)):
            self.assertEqual(self.check("--flash", self.file(NEW)), 1)
        self.assertEqual(self.on_display(), OLD)
        self.assertEqual(self.person.asked, [])
        self.assertIn("needs a terminal", self.out)

    def test_sha256(self):
        path, text = self.file(NEW), "%s *%s\n%s  %s\n"
        right = check.Image(path).sha256
        sums = os.path.join(self.folder, "SHA256SUMS")
        name = os.path.basename(path)
        for content, compared in ((None, False), ("nonsense\n\n", False),
                                  (text % ("0" * 64, "boot.bin", right, name), True),
                                  (text % ("0" * 64, "boot.bin", right.upper(), "a.bin"), True),
                                  (text % ("0" * 64, "boot.bin", "1" * 64, "a.bin"), False)):
            with self.subTest(content=content):
                if content:
                    with open(sums, "w", encoding="utf-8") as f:
                        f.write(content)
                self.assertEqual(self.check("--flash", path), 0)
                self.assertEqual(self.of("write " + NEW)["numbers"]["compared"], compared)
                self.assertEqual("SHA256 NOT COMPARED" in self.out, not compared)
                self.assertEqual(", not compared" in self.text, not compared)

    def test_sha256_from_windows(self):
        path = self.file(NEW)
        line = "%s *%s\r\n" % (check.Image(path).sha256, os.path.basename(path))
        for encoding in "utf-16", "utf-8-sig":      # both with a byte order mark
            with self.subTest(encoding), open(os.path.join(self.folder, "SHA256SUMS"), "wb") as f:
                f.write(line.encode(encoding))
                f.flush()
                self.assertTrue(check.Image(path).compared)

    def test_only_y_writes(self):
        for answer in ("", "n", "no"):
            self.assertEqual(self.check("--flash", self.file(NEW), "--steps", "link",
                                        answers=[("to the display", answer)]), 0)
            self.assertEqual(self.results, [("write " + NEW, "skipped"), ("link", "passed")])
            self.assertEqual(self.on_display(), OLD)

    def test_display_that_waits_in_the_bootloader(self):
        self.sim.aprom[:] = b"\xff" * mh.APROM_SIZE
        self.sim.bootloader = True
        self.assertEqual(self.check("--flash", self.file(NEW), "--steps", "link"), 0)
        self.assertEqual(self.on_display(), NEW)

    def test_update_fails_once(self):
        """The person is asked again before the second attempt."""
        self.sim.WRITES = 0
        boot = self.sim._boot

        def fails_once(cmd, p):
            self.sim.WRITES += cmd == mh.CMD_WRITE
            if self.sim.WRITES == 5:
                self.sim.WRITES += 1
                return self.sim._reply(cmd, 6)
            return boot(cmd, p)

        self.sim._boot = fails_once
        self.assertEqual(self.check("--flash", self.file(NEW)), 1)
        self.assertEqual(self.results, [("write " + NEW, "FAILED"), ("write " + NEW, "passed")])
        self.assertIn("flash error", self.report["steps"][0]["reason"])
        self.assertEqual((len(self.writes()), self.on_display()), (2, NEW))
        self.assertIn("The display waits in its bootloader now", self.out)
        # and it is no reason to go back
        self.sim.WRITES = 0
        self.assertEqual(self.round("--back", self.file(OLD)), 1)
        self.assertEqual((len(self.writes()), self.on_display()), (2, NEW))

    def test_update_that_nobody_repeats(self):
        self.sim._boot = lambda cmd, p, boot=self.sim._boot: (
            self.sim._reply(cmd, 6) if cmd == mh.CMD_ERASE else boot(cmd, p))
        code = self.check("--flash", self.file(NEW), answers=[
            ("to the display", "y"), ("to the display", "n")])
        self.assertEqual(code, 1)
        self.assertEqual(self.results, [("write " + NEW, "FAILED"), ("write " + NEW, "skipped")])
        self.assertFalse(self.sim.bootloader)       # nothing was erased: the old one runs
        self.assertEqual(self.end["result"], "passed")

    def test_another_firmware_runs_afterwards(self):
        with mock.patch.object(mh.Mel007, "flash_firmware", return_value=OLD):
            self.assertEqual(self.check("--flash", self.file(NEW), answers=[
                ("to the display", "y"), ("to the display", "n")]), 1)
        self.assertEqual(self.report["steps"][0]["reason"], "the display says it is " + OLD)
        self.assertIn("The display runs this firmware now", self.out)
        self.assertNotIn("bootloader", self.out)

    def test_new_firmware_that_does_not_start(self):
        def dead(cmd, p, boot=self.sim._boot):
            boot(cmd, p)
            self.line.hang = cmd == mh.CMD_RUN

        self.sim._boot = dead
        self.assertEqual(self.check("--flash", self.file(NEW), answers=[
            ("to the display", "y"), ("to the display", "n")]), 1)
        self.assertIn("The display does not answer", self.out)
        self.assertNotIn("waits in its bootloader", self.out)
        self.assertEqual(self.end["result"], "FAILED")

    def test_image_that_was_on_the_display_before(self):
        """The slower bus does not help, and the program has no file of the other one."""
        self.sim.install(NEW)
        slow = ("--steps", "picture", "--slow", self.file(SLOW))
        self.assertEqual(self.check(*slow, answers=[(check.QUESTION, "y")] * 4), 1)
        self.assertEqual((self.on_display(), self.end["result"]), (SLOW, "FAILED"))
        self.assertEqual(self.end["reason"], NEW + " has to be on the display")
        # with its file it comes back
        self.assertEqual(self.check("--flash", self.file(NEW), *slow,
                                    answers=[(check.QUESTION, "y")] * 4), 1)
        self.assertEqual((self.on_display(), self.end["result"]), (NEW, "passed"))
        # and if it helps, it stays
        self.assertEqual(self.check(*slow, answers=[(check.QUESTION, "y")]), 1)
        self.assertEqual((self.on_display(), self.end["result"]), (SLOW, "passed"))

    def test_test_image_step_by_step(self):
        """It must not stay, whatever the options are."""
        self.sim.install(NEW)
        self.assertEqual(self.check("--flash", self.file(HANG), "--steps", "watchdog"), 1)
        self.assertEqual(self.results, [("write " + HANG, "passed"), ("watchdog", "passed")])
        self.assertEqual((self.on_display(), self.end["result"]), (HANG, "FAILED"))
        self.assertIn("--flash mel007.bin", self.out)
        self.assertNotIn("--flash " + self.file(HANG), self.out)
        self.assertEqual(self.check("--flash", self.file(NEW)), 0)
        self.assertEqual(self.on_display(), NEW)

    def test_display_that_is_gone_at_the_end(self):
        def pulled():
            self.line.unplug()
            return "n"

        self.assertEqual(self.round(answers=[(check.QUESTION, "n"), (check.QUESTION, "n"),
                                             ("Did it stop", lambda: pulled() and "y")]), 1)
        self.assertEqual(self.end["result"], "FAILED")
        self.assertIn("Is its cable in?", self.out)
        self.assertNotIn("/dev/", self.text)
        # also at the first question about a write
        self.line.plug()
        self.sim.install(OLD)
        self.assertEqual(self.round(answers=[("to the display", pulled)]), 1)
        self.assertEqual(self.results[-1], ("write " + NEW, "skipped"))

    def test_ctrl_c_waits_for_the_update(self):
        boot = self.sim._boot
        for number in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(number=number):
                self.sim.install(OLD)

                def interrupted(cmd, p, number=number):
                    if cmd == mh.CMD_ERASE:
                        signal.raise_signal(number)
                    boot(cmd, p)

                self.sim._boot = interrupted
                before = signal.getsignal(number)
                self.assertEqual(self.check("--flash", self.file(NEW), "--steps", "link"), 1)
                self.assertEqual(self.results, [("write " + NEW, "passed")])
                self.assertEqual((self.report["result"], self.on_display()), ("stopped", NEW))
                self.assertEqual(signal.getsignal(number), before)

    def test_round_without_test_image(self):
        self.assertEqual(self.round(), 0)
        self.assertEqual(self.results[-1], ("touch", "passed"))
        self.assertEqual(len(self.writes()), 1)

    def test_round_declined(self):
        self.assertEqual(self.round("--hangtest", self.file(HANG), "--back", self.file(OLD),
                                    answers=[("to the display", "n")]), 0)
        self.assertEqual(self.results, [("speed before", "passed"), ("write " + NEW, "skipped")])
        self.assertEqual((len(self.writes()), self.on_display()), (1, OLD))

    def test_round_with_the_new_firmware_there_already(self):
        self.sim.install(NEW)
        self.assertEqual(self.round(answers=[("to the display", "n")]), 0)
        self.assertEqual(self.results[1:3], [("write " + NEW, "skipped"), ("link", "passed")])
        self.assertEqual(len(self.results), 7)

    def test_round_with_a_wrong_picture(self):
        slow = ("--slow", self.file(SLOW), "--hangtest", self.file(HANG))
        # the slower bus helps
        self.assertEqual(self.round(*slow, answers=[(check.QUESTION, "y")]), 1)
        self.assertEqual(self.results[4:9], [("picture", "FAILED"), ("write " + SLOW, "passed"),
                                             ("picture with the slower bus", "passed"),
                                             ("link with the slower bus", "passed"),
                                             ("speed with the slower bus", "passed")])
        self.assertIn("(before: 1.0 ms)", self.of("speed with the slower bus")["facts"][0])
        self.assertEqual((self.on_display(), self.end["result"]), (SLOW, "passed"))
        # it does not
        self.assertEqual(self.round(*slow, answers=[(check.QUESTION, "y")] * 3), 1)
        self.assertEqual(self.results[6:9], [("picture with the slower bus", "FAILED"),
                                             ("write " + NEW, "passed"), ("sound", "passed")])
        self.assertEqual(self.on_display(), NEW)
        self.assertEqual(self.of("watchdog")["result"], "passed")
        self.assertRegex(self.text, "nobody was asked about the picture after the restarts")
        # nobody wants to try it
        self.assertEqual(self.round(*slow, answers=[(check.QUESTION, "y"), (SLOW, "n")]), 1)
        self.assertEqual(self.results[5:7], [("write " + SLOW, "skipped"), ("sound", "passed")])
        self.assertEqual(self.on_display(), NEW)

    def test_round_in_which_the_slower_bus_helps(self):
        """The test image has the fast bus: its picture is wrong, too. That is no new fault,
        and all of that no reason to go back to the old firmware."""
        def look():
            return "n" if self.sim.fw_name.startswith(SLOW) else "y"

        def run(hangtest):
            return self.round("--slow", self.file(SLOW), "--hangtest", self.file(hangtest),
                              "--back", self.file(OLD), answers=[(check.QUESTION, look)] * 9)

        self.assertEqual(run(HANG), 1)
        self.assertEqual([title for title, result in self.results if result != "passed"],
                         ["picture"])
        self.assertEqual(self.of("picture")["excused"], "solved: the slower bus helps")
        self.assertEqual(self.results[-2:], [("watchdog", "passed"), ("write " + SLOW, "passed")])
        self.assertEqual((self.on_display(), self.end["result"]), (SLOW, "passed"))
        self.assertNotIn(OLD + ")", "".join(self.person.asked))
        questions = len(self.person.asked)
        self.assertEqual(run(SLOW + "-hangtest"), 1)        # this one can be judged
        self.assertEqual(len(self.person.asked), questions + 1)
        self.assertEqual(self.of("watchdog")["answers"], {"test pattern after the restarts": "n"})

    def test_round_with_a_touch_that_needs_a_calibration(self):
        """That is no reason to go back, but a touch that does nothing is one."""
        for finger, goes_back in (25, False), (None, True):
            with self.subTest(finger=finger):
                self.sim.install(OLD)
                self.sim.finger = finger
                self.assertEqual(self.round("--back", self.file(OLD)), 1)
                self.assertEqual(self.on_display(), OLD if goes_back else NEW)
                self.assertEqual("This has failed: touch." in self.out, goes_back)

    def test_round_with_a_watchdog_that_helps_in_another_way(self):
        """That is no reason to go back to a firmware without one, but no restart is."""
        def again():
            self.sim.switch_on(False)
            return ""

        for name, value, goes_back in (("nmi", False, False), ("tells", False, False),
                                       ("watchdog", None, True)):
            with self.subTest(name), mock.patch.object(self.sim, name, value):
                self.sim.install(OLD)
                self.assertEqual(self.round("--hangtest", self.file(HANG), "--back", self.file(OLD),
                                            answers=[("Switch it off and on", again)] * 5), 1)
                self.assertEqual(self.of("watchdog")["result"], "FAILED")
                self.assertEqual(self.on_display(), OLD if goes_back else NEW)
                self.assertEqual("This has failed: watchdog." in self.out, goes_back)

    def test_round_goes_back(self):
        options = ("--hangtest", self.file(HANG), "--back", self.file(OLD))
        self.assertEqual(self.round(*options, answers=[(check.QUESTION, "y")]), 1)
        self.assertEqual(self.results[-1], ("write " + OLD, "passed"))
        self.assertEqual(self.on_display(), OLD)
        # or not: then the new one replaces the test image
        self.assertEqual(self.round(*options, answers=[(check.QUESTION, "y"), (OLD + ")", "n")]), 1)
        self.assertEqual(self.results[-2:], [("write " + OLD, "skipped"), ("write " + NEW, "passed")])
        self.assertEqual(self.on_display(), NEW)

    def test_round_that_leaves_the_test_image(self):
        """The person is told what to do, and the report says it, too."""
        self.assertEqual(self.round("--hangtest", self.file(HANG), answers=[
            ("test pattern", stop), (NEW + ")", "y"), (HANG, "y"), (NEW + ")", "")]), 1)
        self.assertEqual(self.on_display(), HANG)
        self.assertEqual(self.report["result"], "FAILED")
        self.assertRegex(self.text, "FAILED +display at the end")
        self.assertIn("the test image must not stay on the display", self.text)
        self.assertIn("--flash " + self.file(NEW), self.out.split("Result:")[1])

    def test_stopped_at_every_question(self):
        """A firmware runs afterwards, and the service comes back."""
        options = ("--hangtest", self.file(HANG))
        self.round(*options)
        questions = self.person.asked
        self.assertEqual(len(questions), 15)
        for n, question in enumerate(questions, 1):
            with self.subTest(question=question):
                self.sim.install(OLD)
                self.service.start.reset_mock()
                self.assertEqual(self.round(*options, stop_at=n), 1)
                self.assertEqual(self.person.asked, questions[:n])
                self.assertEqual(self.report["result"], "stopped")
                self.assertIn(self.on_display(), (OLD, NEW, HANG))
                self.assertEqual(self.end["result"],
                                 "FAILED" if self.sim.fw_name == HANG else "passed")
                self.assertIn("Result: stopped", self.out)


class RoundTest(CheckTest):
    def test_whole_round(self):
        self.sim.install(OLD)
        self.assertEqual(self.check("--round", self.file(NEW), "--hangtest", self.file(HANG),
                                    "--slow", self.file(SLOW), "--back", self.file(OLD)), 0)
        self.assertEqual(self.results, [(title, "passed") for title in (
            "speed before", "write " + NEW, "link", "speed after", "picture", "sound", "touch",
            "write " + HANG, "watchdog", "write " + NEW)])
        self.assertEqual(self.sim.fw_name, NEW)
        self.assertEqual(self.of("speed before")["firmware"], OLD)
        self.assertRegex(" ".join(self.of("speed after")["facts"]), r"page, .*\(before: ")
        self.assertEqual(len(self.person.asked), 18)
        self.assertEqual((self.end["result"], self.end["firmware"]), ("passed", NEW))


class CommandLineTest(CheckTest):
    def refused(self, *options):
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors), self.assertRaises(SystemExit) as e:
            check.parse(["/dev/mel007", *options])
        self.assertEqual(e.exception.code, 2)
        return errors.getvalue()

    def test_mistakes(self):
        new, hang = self.file(NEW), self.file(HANG)
        text = os.path.join(self.folder, "text.json")
        with open(text, "w", encoding="utf-8") as f:
            f.write("[1, 2]")
        boot = self.file("boot", image("MEL007-BL 0.3U"))
        source = self.file("source", b'#define VERSION "MEL007-FW 0.5.0"\n' * 99)
        zeros = self.file("zeros", bytes(512) + image(HANG)[512:])
        for options, message in (
                (("--steps", "link,sond"), "'sond' is not one of link, speed"),
                (("--steps", "end"), "'end' is not one of link, speed"),
                (("--flash", boot), "boot.bin is not a firmware for this display"),
                (("--flash", source), "source.bin is not a firmware for this display"),
                (("--round", new, "--hangtest", zeros), "zeros.bin is not a firmware"),
                (("--report", os.path.join(self.folder, "a.TXT")), "the name of the JSON file"),
                (("--flash", self.folder + "/nothing.bin"), "No such file"),
                (("--compare", text), "is not a file from bench"),
                (("--round", new, "--steps", "link"), "--round does everything"),
                (("--round", hang), "is the test image"),
                (("--round", new, "--slow", hang), "--slow: %s is the test image" % HANG),
                (("--round", new, "--back", hang), "--back: %s is the test image" % HANG),
                (("--round", new, "--hangtest", new), "is not the test image"),
                (("--hangtest", hang), "are for --round"),
                (("--back", new), "are for --round")):
            with self.subTest(options=options):
                self.assertIn(message, self.refused(*options))
        with open(os.path.join(self.folder, "SHA256SUMS"), "w", encoding="utf-8") as f:
            f.write("0" * 64 + "  " + os.path.basename(new) + "\n")
        self.assertIn("is damaged", self.refused("--flash", new))

    def test_plan(self):
        args = check.parse(["/dev/mel007", "--round", self.file(NEW), "--hangtest", self.file(HANG),
                            "--report", os.path.join(self.folder, "x.json")])
        self.assertEqual(re.findall(r"^ +\d+\. (\S+)", check.plan(args), re.MULTILINE),
                         ["speed", "flash", "link", "speed", "picture", "sound", "touch",
                          "flash", "watchdog", "flash"])
        self.assertIn("Together about 9 minutes", check.plan(args))

    def test_real_images(self):
        """The version is in a real image, too, and no bootloader looks like a firmware."""
        build = os.path.dirname(firmware.IMAGE)
        if not os.path.exists(firmware.IMAGE):
            firmware.unavailable("%s is missing" % firmware.IMAGE)
        self.assertRegex(check.Image(firmware.IMAGE).version, r"^MEL007-FW \d+\.\d+\.\d+")
        for name in ("boot.bin", "boot_usb.bin"):
            with self.assertRaises(ValueError):
                check.Image(os.path.join(build, name))


class RealFirmwareTest(CheckTest, firmware.FirmwareTest):
    """The real firmware in the chip simulator gives the same answers to the frames of
    the check as the simulated display above. Simulated, no test on the display."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        firmware.setUpModule()

    def test_same_answers(self):
        with open(firmware.IMAGE, "rb") as f:
            self.sim.install(re.search(rb"MEL007-FW [ -~]+", f.read()).group().decode())
        sent, write = [], reconnect.FakeSerial.write

        def recorded(port, data):
            done = write(port, data)
            sent.append((bytes(data), bytes(self.sim.outbuf)))
            return done

        with mock.patch.object(reconnect.FakeSerial, "write", recorded):
            self.assertEqual(self.check("--steps", "link,picture"), 0)
        self.assertGreater(len(sent), 800)
        # a pause after a frame that was broken off, else its answer
        result = self.simulate([chipsim.Request(data, timeout_ms=3000 if answer else 600)
                                for data, answer in sent])
        for n, ((data, answer), got) in enumerate(zip(sent, result.answers)):
            if data[1:2] in (b"\x01", b"\x05"):     # with values and flags of its own
                self.assertEqual(got.raw[:3], answer[:3], n)
                self.assertFalse(data[1] == 1 and got.payload and got.payload[-1] & mh.FLAG_OVERFLOW)
            else:
                self.assertEqual(got.raw, answer, n)
        np.testing.assert_array_equal(result.picture[:140], self.sim.fb[:140])  # CHECK DONE


class ServiceTest(unittest.TestCase):
    """The commands for systemd. No systemd, no sudo."""

    ORDER = ["sudo", "systemd-run", "--quiet", "--collect", "--working-directory=" + check.PI,
             "flock", "mel007_flash.sh", "systemctl", "start", "mel007-screen.service"]
    STOP = ["sudo", "systemctl", "stop", "mel007-screen.service"]
    START = ["sudo", "systemctl", "start", "mel007-screen.service"]

    def setUp(self):
        self.state, self.calls, self.fails = "active", [], None
        self.locked = self.busy = False
        fcntl = types.SimpleNamespace(LOCK_EX=2, LOCK_NB=4, flock=self.flock)
        clock = reconnect.EventClock()
        self.out = io.StringIO()
        for patch in (mock.patch.object(check, "fcntl", fcntl),
                      mock.patch.object(check, "time", clock),
                      mock.patch.object(check.shutil, "which", lambda name: "/bin/" + name),
                      mock.patch.object(check.subprocess, "run", self.run_command),
                      mock.patch.object(sys, "stdout", self.out)):
            patch.start()
            self.addCleanup(patch.stop)
        self.service = check.Service()

    def flock(self, file, _how):
        if self.busy:
            raise BlockingIOError
        self.locked = file

    def run_command(self, command, **_):
        if command[0] == "sudo":
            self.assertTrue(self.locked)        # systemd has to wait for the lock
            self.calls.append(command)
            if command == self.fails:
                return subprocess.CompletedProcess(command, 1)
            if "systemd-run" not in command:
                self.state = "inactive" if "stop" in command else "active"
        elif self.locked and self.locked.closed and self.ORDER in self.calls and self.works:
            self.state = "active"               # systemd has got the lock
        return subprocess.CompletedProcess(command, 0, stdout=self.state + "\n")

    works = True

    def test_stop_and_start(self):
        for state in ("active", "activating"):
            self.state = state
            self.calls.clear()
            self.assertTrue(self.service.take_lock())
            self.assertTrue(self.service.running())
            self.assertTrue(self.service.stop())
            self.assertEqual(self.calls, [self.ORDER, self.STOP])
            self.assertFalse(self.service.running())
            self.service.start()
            self.assertEqual(len(self.calls), 2)        # no password at the end
            self.assertIn("runs again", self.out.getvalue())

    def test_not_running(self):
        for state in ("inactive", "failed", ""):
            self.state = state
            self.assertFalse(self.service.running())
        self.state = "active"
        with mock.patch.object(check.shutil, "which", lambda name: None):   # a PC
            self.assertFalse(self.service.running())
            with mock.patch.object(check, "fcntl", None):                   # with Windows
                self.assertTrue(self.service.take_lock())
                self.service.start()
        self.assertTrue(self.service.take_lock())
        self.service.start()
        self.assertTrue(self.locked.closed)
        self.assertEqual(self.calls, [])

    def test_systemd_does_not_start_it(self):
        self.works = False
        self.service.take_lock()
        self.service.stop()
        self.service.start()
        self.assertEqual(self.calls, [self.ORDER, self.STOP, self.START])

    def test_sudo_fails(self):
        for step in (self.ORDER, self.STOP):
            self.fails = step
            self.calls.clear()
            self.service.take_lock()
            self.assertFalse(self.service.stop())
            self.assertEqual(self.calls[-1], self.fails)
            self.service.start()
            self.assertTrue(self.locked.closed)

    def test_update_is_running(self):
        """Or another check, which has stopped the service already."""
        self.busy = True
        for self.state in "active", "inactive":
            self.assertFalse(self.service.take_lock())
            self.assertEqual(self.main(True), (1, False))
        self.assertEqual(self.calls, [])
        self.assertIn("is running. Try again later.", self.out.getvalue())

    def main(self, answer):
        checker = mock.Mock(**{"run.side_effect": KeyboardInterrupt, "ask.return_value": answer})
        with mock.patch.object(check, "parse"), mock.patch.object(check, "plan"), \
                mock.patch.object(check, "Check", return_value=checker):
            return check.main([]), checker.run.called

    def test_main(self):
        self.assertEqual(self.main(False), (1, False))
        self.assertEqual(self.calls, [])
        self.assertEqual(self.main(True), (1, True))
        self.assertEqual((self.calls, self.state), ([self.ORDER, self.STOP], "active"))

    def test_main_without_the_service(self):
        """Somebody has stopped it by hand: the lock is needed all the same."""
        self.state = "inactive"
        self.assertEqual(self.main(None), (1, True))
        self.assertTrue(self.locked.closed)
        self.assertEqual((self.calls, self.state), ([], "inactive"))


@unittest.skipUnless(shutil.which("flock"), "no flock")
class RealLockTest(unittest.TestCase):
    def test_lock(self):
        service = check.Service()
        command = ["flock", "-n", os.path.join(check.PI, service.LOCK), "true"]
        self.assertTrue(service.take_lock())
        self.assertNotEqual(subprocess.run(command).returncode, 0)
        self.assertFalse(check.Service().take_lock())       # a second check
        service.start()
        self.assertEqual(subprocess.run(command).returncode, 0)


if __name__ == "__main__":
    unittest.main()
