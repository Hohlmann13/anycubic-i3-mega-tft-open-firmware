#!/usr/bin/env python3
# Guided check of a real MEL007 display. It sends pictures and tones, asks short
# questions, measures, and writes a report. Runs on the Raspberry Pi (over SSH) and
# on a PC, and works with every firmware since 0.3.2.
#
#   python3 tools/mel007_check.py /dev/mel007                       all steps
#   python3 tools/mel007_check.py /dev/mel007 --steps link,touch    only these
#   python3 tools/mel007_check.py /dev/mel007 --flash mel007.bin    writes a firmware
#   python3 tools/mel007_check.py /dev/mel007 --round NEW.bin --hangtest HANG.bin \
#           --slow SLOW.bin --back OLD.bin                          a whole test round
#
# Every write to the display is a question first; no option and no pipe answers it. If
# the service mel007-screen runs, the program offers to stop it, and starts it again at
# the end, however it ends. Ctrl-C stops the check at any time.
#
# Exit code: 0 nothing failed and the right firmware is on the display, 1 something
# failed or the check was stopped, 2 wrong command line. The report (JSON and text) has
# no names and no paths in it. See docs/testing.md.
#
# This file may be distributed under the terms of the GNU GPLv3 license.
import argparse
import contextlib
import hashlib
import itertools
import json
import math
import os
import random
import re
import shutil
import signal
import struct
import subprocess
import sys
import time

import numpy as np

try:
    import fcntl
except ImportError:             # Windows
    fcntl = None

HERE = os.path.dirname(os.path.abspath(__file__))
PI = os.path.join(os.path.dirname(HERE), "pi")
sys.path.insert(0, PI)
import mel007_bench as bench  # noqa: E402
import mel007_host as mh  # noqa: E402
import mel007_screen as ms  # noqa: E402
import mel007_testpics as testpics  # noqa: E402

W, H = mh.WIDTH, mh.HEIGHT
CMD_HANG = 0x7F             # only in the image mel007_hangtest.bin
HANGS = {
    1: "endless loop in the main program",
    2: "endless loop with interrupts off",
    3: "HardFault",
    4: "endless loop inside the USB interrupt",
    5: "endless loop without the interrupt of the watchdog",
}
ONLY_RESET = 5
NOT_THE_NMI = "only the reset of the watchdog has helped, its interrupt (NMI) does not work"
NO_RESTART = "no restart"
HANG_LIMIT = 20             # seconds until the display has to answer again
BOOTLOADER_WAIT = 20        # longer than any watchdog time-out (at most 13.1 s)
# After this time without a byte every firmware has given up a frame that was
# broken off, see docs/protocol.md.
SILENCE = 0.6
TARGETS = [(20, 20), (W - 20, 20), (W - 20, H - 20), (20, H - 20), (W // 2, H // 2)]
TOUCH_LIMIT = 15            # pixels; about 9 are normal after a calibration
TOUCH_TRIES = 2             # for each cross: a finger slips
CALIBRATION_LIMIT = 60      # pixels; more is no matter of the calibration
TUNE = 440                  # Hz
TUNE_LIMIT = 0.02           # the next note is 6 % away
SLOWER = 1.25               # so many times the time from before is a failure
FASTER = 1.5                # firmware 0.5.0 should be more than that, about 5 on a Pi 3
# Far away from every link that works: a PING takes up to 4 ms, over J1 with an adapter
# that collects its data perhaps 20 ms. The slowest page was 0.5 s.
ANSWER_LIMIT, PAGE_LIMIT = 50, 1000     # ms

PASSED, FAILED, SKIPPED = "passed", "FAILED", "skipped"
QUESTION = "Any wrong pixels, stripes, shifted lines or wrong colours?"
HANGTEST = "-hangtest"      # so ends the version of the image that hangs on command
RESCUE = ("pull out its cable, hold a finger on the screen, put the cable in, and let go\n"
          "when it beeps. Then try again.")
ERRORS = ms.PORT_ERRORS + (ValueError,)


class Failed(Exception):
    """The step has failed; the text says why."""


class Skip(Exception):
    """The step cannot be done here; the text says why."""


def say(text=""):
    """print() that goes on when the terminal is gone (SSH was closed)."""
    try:
        print(text, flush=True)
    except (OSError, ValueError):
        pass


# ---- stopping ----

class Signals:
    """Ctrl-C, SIGTERM, and SIGHUP (the terminal was closed) stop the check with a
    KeyboardInterrupt. Only the first one does: impatient people press Ctrl-C twice, a
    closed terminal can send more than one signal, and what comes after the first is
    the cleanup."""

    def __init__(self):
        self.seen = False           # one has come
        self.hold = False           # nothing may be interrupted now
        self.before = []

    def __enter__(self):
        for name in ("SIGINT", "SIGTERM", "SIGHUP"):
            number = getattr(signal, name, None)        # Windows has no SIGHUP
            if number:
                self.before.append((number, signal.signal(number, self.stop)))
        return self

    def __exit__(self, *_):
        for number, handler in self.before:
            signal.signal(number, handler)

    def stop(self, *_):
        self.seen = True
        if not self.hold:
            self.hold = True
            raise KeyboardInterrupt

    @contextlib.contextmanager
    def held(self):
        """Ctrl-C has to wait until the end of this: a firmware that is written only
        in part does not start."""
        self.hold = True
        yield                       # after an error in it only the cleanup is left
        self.hold = False
        if self.seen:
            self.stop()


# ---- the service mel007-screen ----

class Service:
    """Stops the screen bridge for the check. Like pi/mel007_flash.sh this gives
    systemd the order to start the service again before it stops: systemd waits for
    a lock that this program holds. So the service comes back however the
    program ends, also without a terminal to ask for the password of sudo. It is
    the lock of that script, so nobody can start an update during the check, and no
    second check. It is needed without the service, too: the port is free while a
    question waits."""

    UNIT = "mel007-screen.service"
    LOCK = "mel007_flash.sh"

    def __init__(self):
        self.lock = None
        self.stopped = False

    def state(self):
        done = subprocess.run(["systemctl", "is-active", self.UNIT],
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        return done.stdout.strip()

    def running(self):
        """Also if it waits for its next automatic restart ("activating")."""
        return bool(shutil.which("systemctl")) and self.state() in (
            "active", "activating", "deactivating", "reloading")

    def take_lock(self):
        """Returns False if somebody else has it."""
        if not fcntl:
            return True
        lock = open(os.path.join(PI, self.LOCK), "rb")
        for _ in range(20):             # after an update systemd holds it for a moment
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.lock = lock
                return True
            except OSError:
                time.sleep(0.1)
        lock.close()
        return False

    def stop(self):
        """With the lock. Returns False if it still runs."""
        self.stopped = True
        for command in (["systemd-run", "--quiet", "--collect", "--working-directory=" + PI,
                         "flock", self.LOCK, "systemctl", "start", self.UNIT],
                        ["systemctl", "stop", self.UNIT]):
            if subprocess.run(["sudo"] + command).returncode:
                say("Could not stop the service.")
                return False
        return True

    def start(self):
        """Gives the lock back, and with it systemd starts what stop() has stopped."""
        if self.lock:
            self.lock.close()
            self.lock = None
        if not self.stopped:
            return
        for _ in range(20):
            if self.state() == "active":
                say("The service mel007-screen runs again.")
                return
            time.sleep(0.5)
        say("The service mel007-screen does not run yet, starting it:")
        subprocess.run(["sudo", "systemctl", "start", self.UNIT])


# ---- files ----

class Image:
    """A firmware file. It is read and checked before anything starts."""

    def __init__(self, path):
        with open(path, "rb") as f:
            self.data = f.read()
        self.path = path
        version = re.search(rb"MEL007-FW [ -~]+", self.data)
        try:
            mh.check_image(self.data)
        except ValueError:
            version = None
        if not version:
            raise ValueError("%s is not a firmware for this display" % path)
        self.version = version.group().decode()
        self.sha256 = hashlib.sha256(self.data).hexdigest()
        self.compared = self.compare()

    def compare(self):
        """Nothing in a firmware tells that a part of it is missing or damaged, and the
        display would no longer start. Releases come with a file SHA256SUMS. Returns
        whether this firmware is in the one next to it."""
        folder, name = os.path.split(self.path)
        try:
            with open(os.path.join(folder, "SHA256SUMS"), "rb") as f:
                text = f.read()
        except OSError:
            return False
        # PowerShell writes UTF-16 with ">", and other programs of Windows a mark before UTF-8.
        text = text.decode("utf-16" if text[:2] == b"\xff\xfe" else "utf-8-sig", "replace")
        lines = [line.split(maxsplit=1) for line in text.splitlines()]
        sums = {line[1].strip().lstrip("*"): line[0].lower() for line in lines if len(line) == 2}
        if self.sha256 in sums.values():        # the file may have another name now
            return True
        if name in sums:
            raise ValueError("%s is damaged, or you have built it yourself and SHA256SUMS is an "
                             "old file: the SHA256 is another one" % self.path)
        return False

    def about(self):
        return {"version": self.version, "bytes": len(self.data), "sha256": self.sha256,
                "compared": self.compared}


def load_speed(path):
    """The benchmark in a report of this program (the last one in it), or in a file
    from "mel007_screen.py bench --json"."""
    with open(path, encoding="utf-8") as f:
        try:
            steps = json.load(f).get("steps")
        except (ValueError, AttributeError):
            steps = None
    if steps is None:
        return bench.load(path)
    found = [step["numbers"] for step in steps
             if step["step"] == "speed" and "results" in step["numbers"]]
    if not found:
        raise ValueError("%s has no benchmark in it" % path)
    return found[-1]


# ---- pictures ----

ENCODERS = {mh.CMD_BLIT: lambda pixels: pixels.astype("<u2").tobytes(),
            mh.CMD_BLIT_RLE: ms.rle_encode, mh.CMD_BLIT_PAL: ms.pal_encode}
COMMANDS = "from left to right BLIT, BLIT_RLE, BLIT_PAL (if known), plain colours first with FILL"


def picture_commands(dev):
    return [cmd for cmd in ENCODERS if cmd != mh.CMD_BLIT_PAL or dev.pal]


def draw(dev, picture, x, y, w, h, cmd):
    """A part of the picture with this command. (The bridge takes the shortest.)"""
    pixels = ms.frame_pixels(dev) * 2 // 3 - 100    # up to 3 bytes each here, not 2
    for left, top, width, rows in ms.split_rect(x, y, w, h, pixels):
        part = picture[top:top + rows, left:left + width].reshape(-1)
        dev.request(cmd, struct.pack("<4H", left, top, width, rows) + ENCODERS[cmd](part))


def show(dev, picture, fill=None):
    """Each command of the firmware that draws gets a part of the picture from top to
    bottom, because each has a loop of its own. If one of them is wrong, its part
    looks different from the others."""
    commands = picture_commands(dev)
    width = W // (len(commands) + (fill is not None))
    x = 0
    if fill is not None:
        dev.fill(0, 0, width, H, fill)
        x = width
    for cmd in commands:
        draw(dev, picture, x, 0, width, H, cmd)
        x += width


def plain_colours(dev):
    for name, color in (("black", 0x0000), ("white", 0xFFFF), ("red", 0xF800),
                        ("green", 0x07E0), ("blue", 0x001F)):
        say("  " + name)
        show(dev, testpics.solid(color), fill=color)
        time.sleep(2)


def fine_lines(dev):
    rows = testpics.solid(0x0000)
    rows[1::2] = 0xFFFF
    for name, picture in (("standing lines", testpics.stripes()), ("lying lines", rows),
                          ("chessboard", testpics.checker())):
        say("  " + name)
        show(dev, picture)
        time.sleep(3)


def dots_picture():
    """Runs of blue of every length from 1 to some thousand pixels with white pixels
    between them. One pixel too many or too few moves everything after it."""
    gaps = np.cumsum(np.arange(18))             # 0, 1, 3, 6, 10 ... 153
    rows = np.concatenate((np.arange(H // 2), H // 2 + gaps))
    columns = np.concatenate([x + gaps for x in range(0, W, 160)])
    picture = testpics.solid(0x0010)
    picture[np.ix_(rows, columns)] = 0xFFFF
    return picture


def dots(dev):
    show(dev, dots_picture())


FRAME_COLOR, TITLE = 0xF800, "MEL007 TEST PATTERN"
SIDE_UP = "THIS SIDE UP"    # the check knows nothing about the rotation of the bridge


def framed_pattern():
    picture = ms.test_pattern()
    picture[[0, -1]] = picture[:, [0, -1]] = FRAME_COLOR
    return picture


def small_pieces(dev):
    """A picture in 320 windows in random order: one in a wrong place shows."""
    picture = framed_pattern()
    pieces = list(itertools.product(range(0, W, 24), range(0, H, 20)))
    random.Random(1).shuffle(pieces)
    dev.fill(0, 0, W, H, 0x0000)
    for (x, y), cmd in zip(pieces, itertools.cycle(picture_commands(dev))):
        draw(dev, picture, x, y, 24, 20, cmd)
    for rect in ((0, 0, W, 1), (0, H - 1, W, 1), (0, 0, 1, H), (W - 1, 0, 1, H)):
        dev.fill(*rect, FRAME_COLOR)
    dev.text(10, 10, TITLE, 3, 0xFFFF, 0x001F)


def page_changes(dev, count=30):
    """Like KlipperScreen: whole pages, and pages of which only a part changes."""
    source = ms.ArraySource(None)
    pages = [testpics.page(n) for n in range(4)]
    with contextlib.closing(ms.Bridge(dev, source)) as bridge:
        for n in range(count):
            page = pages[n // 2 % 4]
            source.picture = testpics.label_change(page, n) if n % 2 else page
            bridge.update()
    return source.picture


PICTURES = (
    ("plain colours", plain_colours,
     "The whole screen has one colour. Five colours, one after the other."),
    ("fine lines", fine_lines,
     "Very fine black and white lines, the same everywhere. From far away it looks grey."),
    ("dots", dots,
     "White on dark blue. At the top straight standing lines, below them rows of dots.\n"
     "  The dots are exactly below the lines."),
    ("test pattern", small_pieces,
     "Soft colours, a white grid, six boxes, a red frame around everything, and a title\n"
     "  that you can read."),
    ("page changes", page_changes,
     "30 quick changes. The last page stays: buttons, small pictures, and letters that\n"
     "  mean nothing."),
)


# ---- the link ----

def random_frame(rng, dev):
    """(command, payload) that every firmware accepts."""
    kind = rng.choice([mh.CMD_PING, mh.CMD_TOUCH, mh.CMD_FILL, mh.CMD_TEXT]
                      + 3 * picture_commands(dev))
    if kind in (mh.CMD_PING, mh.CMD_TOUCH):
        return kind, rng.randbytes(rng.randrange(65))       # nobody looks at it
    if kind == mh.CMD_TEXT:
        text = bytes(rng.choices(b"ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 ", k=rng.randint(1, 51)))
        return kind, struct.pack("<HHBHH", rng.randrange(W), rng.randrange(H - 8), 1,
                                 rng.randrange(0x10000), 0x0000) + text
    w, h = rng.randint(1, 64), rng.randint(1, 3)
    rect = struct.pack("<4H", rng.randrange(W - w), rng.randrange(H - h), w, h)
    colors = [rng.randrange(0x10000) for _ in range(rng.randint(1, 8))]
    if kind == mh.CMD_FILL:
        return kind, rect + struct.pack("<H", colors[0])
    return kind, rect + ENCODERS[kind](np.array(rng.choices(colors, k=w * h), np.uint16))


def random_frames(dev, count):
    """Always the same ones. Two thirds of them just fill their USB packets of 64 bytes, or
    are up to 3 bytes longer or shorter."""
    rng = random.Random(1)
    while count:
        cmd, payload = random_frame(rng, dev)
        if count % 3 == 0 or (len(payload) + 5 + 3) % 64 <= 6:
            yield cmd, payload
            count -= 1


def status_of(dev, cmd, payload=b"", crc_error=0):
    """The status with which the display refuses a frame."""
    body = struct.pack("<BH", cmd, len(payload)) + payload
    dev.ser.write(bytes([mh.SYNC_HOST]) + body + bytes([mh.crc8(body) ^ crc_error]))
    answer = dev.ser.read(6)
    if (len(answer) != 6 or answer[0] != mh.SYNC_DEV or answer[1] != cmd
            or answer[3:5] != b"\0\0" or answer[5] != mh.crc8(answer[1:5])):
        raise Failed("no proper answer to a wrong frame: %s" % (answer.hex() or "nothing"))
    return answer[2]


REFUSED = (
    ("a wrong CRC", 1, mh.CMD_PING, b"", 1),
    ("an unknown command", 2, 0x7E, b"", 0),
    ("a rectangle that is not on the screen", 3, mh.CMD_FILL,
     struct.pack("<5H", W - 10, 0, 20, 10, 0xF800), 0),
)
# firmware 0.5.0 and later, which is also the first with FLAG_TONE
REFUSED_NEW = (
    ("text below the screen", 3, mh.CMD_TEXT,
     struct.pack("<HHBHH", 10, 400, 1, 0xFFFF, 0) + b"A", 0),
    ("too many pixels", 3, mh.CMD_BLIT_RLE, struct.pack("<4HBH", 0, 0, 2, 2, 255, 0xF800), 0),
)


# ---- the check ----

class Check:
    """The steps of one run, the answers of the person, and the report."""

    def __init__(self, args, signals):
        self.args, self.signals = args, signals
        self.dev = None
        self.firmware = ""              # what the display says it is
        self.seen = 0                   # flags of all PINGs, see watch()
        self.before = args.compare      # benchmark to compare with
        self.wrong_pictures = set()     # versions with which somebody has seen a fault
        self.on_display = None          # the image that was written last
        self.wanted = ""                # the version that has to stay at the end, and
        self.file = None                # its image, if there is one
        self.record = None              # the step that runs
        self.report = dict(bench.about(), tool="mel007_check", started=self.now(), ended=None,
                           result="not finished", steps=[])

    @staticmethod
    def now():
        return time.strftime("%Y-%m-%d %H:%M")

    # ---- the person ----

    def read_line(self, prompt):
        # What was typed while nobody asked is no answer to the next question.
        try:
            if mh.termios:
                mh.termios.tcflush(sys.stdin, mh.termios.TCIFLUSH)
            else:
                import msvcrt
                while msvcrt.kbhit():
                    msvcrt.getwch()
        except mh.PORT_ERRORS + (ValueError,):      # it cannot do that
            pass
        while True:
            try:
                # "yes | mel007_check.py" is no person that answers
                answer = input(prompt) if sys.stdin.isatty() else None
            except EOFError:
                answer = None
            except UnicodeError:
                say("This program cannot read that. Please type it without special letters.")
                continue
            if answer is None:
                say("\nNobody can answer: this program needs a terminal (ssh -t).")
                raise KeyboardInterrupt
            # Python can hand over bytes that are no UTF-8 in a form that no file takes.
            return answer.encode("utf-8", "replace").decode().strip()

    def ask(self, question, name=None, again=None):
        """y or n, and only Enter is n. With again() the person can see or hear it once
        more. Under this name the answer goes into the report."""
        while True:
            answer = self.read_line("%s [y/N%s] " % (question, ", r = again" if again else ""))
            answer = answer.lower()
            if again and answer == "r":
                again()
            elif answer in ("", "n", "no", "y", "yes"):
                break
            else:
                say("Please type y for yes or n for no.")
        yes = answer.startswith("y")
        if name:
            self.record["answers"][name] = "y" if yes else "n"
        return yes

    def number(self, question, again):
        """A number, or None for just Enter. r plays it once more."""
        while True:
            answer = self.read_line("%s [number, r = again] " % question).lower()
            if not answer:
                return None
            if answer == "r":
                again()
                continue
            try:
                number = float(answer.replace("hz", "").replace(",", "."))
                if math.isfinite(number):
                    return number
            except ValueError:
                pass
            say("Please type a number, for example 440, or just Enter.")

    def ready(self, text):
        self.read_line(text + "\nPress Enter when you are ready. ")

    # ---- the display ----

    def close(self):
        if self.dev:
            self.dev.close()
        self.dev = None

    def patiently(self, open_port, seconds=15):
        """The port may be gone for a moment, and a display that hangs needs up to 13 s
        until its watchdog starts it again."""
        end = time.monotonic() + seconds
        while True:
            try:
                return open_port(self.args.port)
            except ms.PORT_ERRORS:
                if time.monotonic() > end:
                    raise
            time.sleep(0.5)

    def watch(self, dev):
        """Collects the flags of all PINGs. The one that says "has lost data" or "has hung"
        clears that, and it may be any one: in the benchmark, or between random frames."""
        request = dev.request

        def collecting(cmd, payload=b""):
            answer = request(cmd, payload)
            if cmd == mh.CMD_PING and answer and not answer[-1] & mh.FLAG_BOOTLOADER:
                self.seen |= answer[-1]
            return answer

        self.seen |= dev.flags
        dev.request = collecting
        return dev

    def connect(self, seconds=15):
        """Opens the display, and starts its firmware if it waits in the bootloader."""
        dev, self.firmware = self.patiently(ms.open_display, seconds)
        self.dev = self.watch(dev)
        if dev.tone:
            dev.beep(0)         # whatever has happened before: no tone goes on

    def hello(self):
        """Is there a display at all? It may also wait in the bootloader. Returns the
        version of its firmware, or "" then."""
        self.dev = self.watch(mh.Mel007(self.args.port))
        try:
            self.firmware, flags = self.dev.ping_raw()
        finally:
            self.close()
        say("Display: " + self.firmware)
        return "" if flags & mh.FLAG_BOOTLOADER else self.firmware

    def error(self, e):
        """Text of an error without the name of the port, which may be a path."""
        return ("%s: %s" % (type(e).__name__, e)).replace(self.args.port, "PORT")

    # ---- steps ----

    @contextlib.contextmanager
    def recorded(self, name, title):
        """Notes how a step ends. An error in it does not keep the others from running."""
        say("\n==== %s ====" % title)
        self.record = record = {"step": name, "title": title, "result": SKIPPED, "reason": "",
                                "firmware": "", "flags": "", "seconds": 0, "facts": [],
                                "numbers": {}, "answers": {},
                                # why a failure is no reason to go back to the old firmware
                                "excused": ""}
        self.report["steps"].append(record)
        start = time.monotonic()
        try:
            yield record
            record["result"] = PASSED
        except Skip as e:
            record["reason"] = str(e)
        except Failed as e:
            record["result"], record["reason"] = FAILED, str(e)
        except ERRORS as e:
            record["result"], record["reason"] = FAILED, self.error(e)
            time.sleep(SILENCE)
        except KeyboardInterrupt:
            record["reason"] = "stopped"
            raise
        finally:
            record["seconds"] = round(time.monotonic() - start, 1)
            say("-> %s" % ": ".join(filter(None, (record["result"], record["reason"]))))
            self.save()

    def fact(self, text):
        """A result for the terminal and for the report."""
        say("  " + text)
        self.record["facts"].append(text)

    def step(self, name, title=None):
        """Runs a step on a new connection. Returns its result."""
        with self.recorded(name, title or name) as record:
            try:
                self.connect()
                record["firmware"], record["flags"] = self.firmware, "0x%02x" % self.dev.flags
                for problem in self.problems():
                    self.fact(problem + " before this step")
                STEPS[name].run(self)
                self.dev.ping_raw()
                problems = self.problems()
                if problems:
                    raise Failed("; ".join(problems) + " in this step")
            finally:
                self.close()
        return record["result"]

    def problems(self):
        """What the flags since the last call say."""
        flags, self.seen = self.seen, 0
        return [text for flag, text in (
            (mh.FLAG_HANG, "the display has hung and started again"),
            (mh.FLAG_OVERFLOW, "the display has lost data (receive overflow)")) if flags & flag]

    def link(self):
        dev, name = self.dev, self.firmware
        if not dev.flags & mh.FLAG_XTAL:
            raise Failed("the crystal of the display does not run")
        times = []
        for n in range(200):
            start = time.monotonic()
            if n % 2:
                dev.touch()
            else:
                dev.ping_raw()
            times.append(1000 * (time.monotonic() - start))
        mean = sum(times) / len(times)
        self.fact("200 short questions: %.1f ms on average, at most %.1f ms" % (mean, max(times)))
        if mean > ANSWER_LIMIT:
            raise Failed("the answers are far too slow: %.0f ms on average" % mean)

        dev.fill(0, 0, W, H, 0x0000)
        for n, (cmd, payload) in enumerate(random_frames(dev, 300)):
            try:
                dev.request(cmd, payload)
            except mh.Mel007Error as e:
                raise Failed("frame %d (command 0x%02x, %d bytes): %s"
                             % (n, cmd, len(payload) + 5, e)) from e
        self.fact("300 random frames: all answered")

        for what, status, *frame in REFUSED + (REFUSED_NEW if dev.tone else ()):
            got = status_of(dev, *frame)
            if got != status:
                raise Failed("status %d instead of %d for %s" % (got, status, what))
        self.fact("wrong frames: refused with the right status")

        # like a bridge that ends in the middle of a picture
        payload = struct.pack("<4H", 0, 0, 100, 100) + bytes(20000)
        frame = struct.pack("<BBH", mh.SYNC_HOST, mh.CMD_BLIT, len(payload)) + payload
        for size in (1, 3, 63, 64, 65, 5000):
            self.dev.ser.write(frame[:size])
            self.close()
            time.sleep(SILENCE)
            # not connect(): the first try counts
            self.dev = self.watch(mh.Mel007(self.args.port))
            if self.dev.ping_raw()[0] != name:
                raise Failed("another answer after a frame that was broken off")
        self.fact("6 frames broken off after 1 to 5000 bytes: works again at once")

    def speed(self):
        say("Measuring. This takes up to a minute, and you have nothing to do.")
        flags = self.dev.flags
        results = bench.bench(self.dev)
        now = dict(bench.about(), firmware=self.firmware, flags=flags, results=results,
                   memory_mb=round(ms.memory_mb(), 1))
        self.record["numbers"] = now
        bench.print_results(now)
        if self.before:
            bench.print_comparison(self.before, now)
        slower = []
        for key in ("page", "noise", "ping"):
            old, new = (self.before or now)["results"].get(key), results[key]
            text = "%s: %.1f ms" % (bench.MEASUREMENTS[key], new["ms"])
            if new["kb_s"]:
                text += ", %.0f KB/s" % new["kb_s"]
            if self.before and old:
                text += " (before: %.1f ms)" % old["ms"]
                if key != "ping" and new["ms"] > SLOWER * old["ms"]:
                    slower.append(bench.MEASUREMENTS[key])
            self.fact(text)
        if results["page"]["ms"] > results["page_one_thread"]["ms"]:
            self.fact("--one-thread is faster on this computer: put it into MEL007_ARGS")
        # Firmware 0.5.0 is the first with FLAG_TONE, and with the faster USB and bus. The
        # noise is what depends least on the computer.
        old = self.before and self.before["results"].get("noise")
        if (old and self.dev.usb and self.dev.tone
                and not self.before.get("flags", 0) & mh.FLAG_TONE
                and results["noise"]["ms"] * FASTER > old["ms"]):
            self.fact("NOT MUCH FASTER than the old firmware, as 0.5.0 should be: please report this")
        if slower:
            raise Failed("slower than before: " + ", ".join(slower))
        if results["page"]["ms"] > PAGE_LIMIT:
            raise Failed("far too slow: more than %d ms for a page" % PAGE_LIMIT)

    def picture(self):
        self.dev.fill(0, 0, W, H, 0x0000)
        self.dev.text(96, 10, SIDE_UP, 4, 0xFFFF)
        self.ready("Now look at the display. There are %d groups of pictures. If it is mounted in\n"
                   "portrait, tilt your head until you can read %s. Left, right, top and\n"
                   "bottom are meant that way, also in your answers." % (len(PICTURES), SIDE_UP))
        self.record["numbers"]["commands"] = COMMANDS
        wrong = []
        for name, run, expected in PICTURES:
            say("\n%s: %s" % (name, expected))
            run(self.dev)
            if self.ask(QUESTION, name, again=lambda run=run: run(self.dev)):
                self.wrong_pictures.add(self.firmware)
                wrong.append(name)
                say("If you can, take a photo of it now.")
                note = self.read_line("What is wrong, and where (left, middle, right)? A few "
                                      "words, or just Enter: ")
                if note:
                    self.fact("%s: %s" % (name, note))
        if wrong:
            raise Failed("wrong picture: " + ", ".join(wrong))

    def sound(self):
        if not self.dev.tone:
            raise Skip("this firmware cannot play tones in the background, 0.5.0 and later can")
        dev, answer_times = self.dev, []
        source = ms.ArraySource(None)
        pages = [testpics.page(n) for n in range(2)]
        labels = [testpics.label_change(pages[0], n) for n in range(4)]

        def play(tones, pictures):
            """(asked ms, Hz, seconds until the next one), and the picture changes all
            the time, like during a print."""
            pictures = itertools.cycle(pictures)
            with contextlib.closing(ms.Bridge(dev, source)) as bridge:
                source.picture = next(pictures)
                bridge.update()
                for length, frequency, seconds in tones:
                    start = time.monotonic()
                    dev.beep(length, frequency)
                    answer_times.append(1000 * (time.monotonic() - start))
                    while time.monotonic() - start < seconds:
                        source.picture = next(pictures)
                        bridge.update()

        def tone():
            play([(2000, TUNE, 2.5)], pages)

        def replaced():
            play([(2000, 523, 0.5), (2000, 1047, 0.5), (0, 0, 1)], labels)

        def scale():
            play([(200, frequency, 0.25) for frequency in
                  (523, 587, 659, 698, 784, 880, 988, 1047)], labels)

        def too_long():
            play([(10000, 1000, 3)], labels)

        def beep():
            play([(200, 2700, 0.5)], labels)

        self.ready("Now listen to the display. The second tone is the note A, 440 Hz. A tuner app\n"
                   "on your phone can check it: open one now, if you can. Your ear cannot.")
        wrong = []
        for name, run, expected, question in (
                ("beep", beep, "One short tone.", "Did you hear a short tone?"),
                ("440 Hz", tone, "One long tone.", "Did you hear one steady tone for 2 seconds?"),
                ("scale", scale, "Eight short tones.",
                 "Did you hear eight tones, each one higher than the one before?"),
                ("change and stop", replaced, "Two short tones, half a second each.",
                 "Did you hear a low tone, then a high one, and both were short?"),
                ("silence", too_long, "One more tone. It has to stop by itself after 2 seconds.",
                 "Did it stop, and is it quiet now?")):
            say("\n%s: %s" % (name, expected))
            run()
            if not self.ask(question, name, again=run):
                wrong.append(name)
                if name == "beep":
                    # A buzzer that is on but not switched gets a direct current.
                    say("Then there are no long tones: they could heat the buzzer.")
                    break
            elif name == "440 Hz" and not self.in_tune(run):
                wrong.append("not 440 Hz")
        dev.beep(0)
        if "silence" in wrong and not self.ask("And now, is it quiet?", "quiet after a stop command"):
            self.ready("Pull the cable of the display out, or the buzzer gets hot. Put it in again.")
        self.fact("the display answers at most %.1f ms after the start of a tone"
                  % max(answer_times))
        if wrong:
            raise Failed("wrong sound: " + ", ".join(wrong))
        if max(answer_times) > 500:
            raise Failed("the display does nothing else while a tone plays")

    def in_tune(self, again):
        hz = self.number("Which number of Hz does the tuner app show? Just Enter: no tuner.", again)
        if hz is None:
            self.fact("THE PITCH WAS NOT CHECKED: no tuner")
            return True
        self.record["numbers"]["tuner_hz"] = hz
        self.fact("the tuner shows %g Hz" % hz)
        return abs(hz - TUNE) <= TUNE_LIMIT * TUNE

    def touch(self):
        cal, calibrated = ms.Calibration.load(self.args.calibration)
        self.fact("calibration: %s" % ("your own" if calibrated else "none, a guess is used"))
        self.ready("Now you have to touch the display. Hold it, or your head, so that you can read\n"
                   "the text on it. Tap the middle of each yellow cross with a pen or a fingernail.")
        dev, errors = self.dev, []
        for n, (x, y) in enumerate(TARGETS):
            for attempt in range(TOUCH_TRIES):
                if attempt:
                    say("  The same cross once more, please.")
                dev.fill(0, 0, W, H, 0x0000)
                dev.text(60, 140 if y != H // 2 else 200,
                         "TAP THE CROSS (%d/%d)" % (n + 1, len(TARGETS)), 2, 0xFFFF)
                ms._cross(dev, x, y, 0xFFE0)
                raw = ms.wait_tap(dev)
                if raw is None:
                    self.fact("cross at %d,%d: no touch within 30 s" % (x, y))
                    continue
                error = cal.errors([raw], [(x, y)])[0]
                self.fact("cross at %d,%d: touch at %d,%d, %.0f pixels away"
                          % ((x, y) + cal.apply(*raw) + (error,)))
                if error <= TOUCH_LIMIT:
                    break
            if raw is None:
                raise Failed("no touch at %d,%d" % (x, y))
            errors.append(error)
        dev.fill(0, 0, W, H, 0x0000)
        self.record["numbers"].update(errors_px=[round(e, 1) for e in errors],
                                      calibrated=calibrated)
        self.fact("%.0f pixels away on average, at most %.0f"
                  % (sum(errors) / len(errors), max(errors)))
        if max(errors) > TOUCH_LIMIT:
            say("Calibrating is recommended. After this check:\n"
                "  sudo systemctl stop mel007-screen        (only on the Pi)\n"
                "  python3 pi/mel007_screen.py calibrate --port %s\n"
                "  sudo systemctl start mel007-screen" % self.args.port)
            if max(errors) <= CALIBRATION_LIMIT:
                self.record["excused"] = "no fault of the firmware: the calibration is a file"
            raise Failed("more than %d pixels away: calibrate the touch" % TOUCH_LIMIT)
        say("Calibrating is not necessary.")

    # ---- watchdog ----

    def hang_command(self, how):
        """The answer as hex, or None if this image does not know it."""
        try:
            return self.dev.request(CMD_HANG, bytes([how])).hex()
        except mh.Mel007Error as e:
            if "bad arguments" not in str(e):
                raise
            return None

    def hang(self, how):
        """Lets the display hang and waits until it answers. Returns what was wrong."""
        if self.hang_command(how) is None:
            self.fact("hang %d: this image does not know it" % how)
            return None
        start, numbers = time.monotonic(), {}
        self.record["numbers"]["hang %d" % how] = numbers
        while True:
            # Over USB the port has to be free when it comes back, or it gets another
            # name. 1.5 s for an answer: the first PING may come during the start,
            # which takes 0.6 s, and only its answer tells of the hang.
            self.close()
            time.sleep(0.2)
            seconds = time.monotonic() - start
            if seconds > HANG_LIMIT:
                self.fact("hang %d (%s): no answer for %d s" % (how, HANGS[how], HANG_LIMIT))
                self.ready("The display does not come back by itself. Switch it off and on again\n"
                           "(over USB: pull the cable out and put it in).")
                self.connect(30)
                return "hang %d: %s" % (how, NO_RESTART)
            try:
                self.dev = mh.Mel007(self.args.port, timeout=1.5)
                self.dev.ping_raw()
                break
            except ms.PORT_ERRORS:
                pass
        seconds = time.monotonic() - start
        first, flags = self.dev.hang, self.dev.flags
        numbers["seconds"] = round(seconds, 1)
        if flags & mh.FLAG_BOOTLOADER:
            # With CONFIG0.CBS = 0 it runs first after a reset, and over J1 it stays if it
            # hears something in its first 300 ms: this program.
            self.close()
            self.connect()
            self.seen &= ~mh.FLAG_HANG      # that was the first PING of the firmware
            self.fact("hang %d (%s): in the bootloader after %.1f s" % (how, HANGS[how], seconds))
            return None if how == ONLY_RESET else "hang %d: %s" % (how, NOT_THE_NMI)
        self.dev.ping_raw()
        second = self.dev.hang
        cause = self.hang_command(0)    # who has restarted it, see docs/protocol.md
        self.close()
        self.connect()                  # with the normal timeout
        numbers.update(first_ping=first, second_ping=second, cause=cause)
        self.fact("hang %d (%s): back after %.1f s, cause %s" % (how, HANGS[how], seconds, cause))
        if not first or second:
            return "hang %d: the PINGs do not tell of it properly (%s, %s)" % (how, first, second)
        if cause and (cause[:2] == "01") != (how != ONLY_RESET):
            return "hang %d: %s" % (how, "the interrupt of the watchdog has helped, not its reset"
                                    if how == ONLY_RESET else NOT_THE_NMI)
        return None

    def watchdog(self):
        if not self.firmware.endswith(HANGTEST):
            raise Skip("needs the test image mel007_hangtest.bin on the display")
        say("The display hangs %d times now, and has to come back by itself each time.\n"
            "Do not touch it." % len(HANGS))
        hangs, wrong = list(filter(None, [self.hang(how) for how in HANGS])), []

        say("Now the bootloader has to wait for %d s: nothing may restart it." % BOOTLOADER_WAIT)
        self.dev.enter_bootloader()
        time.sleep(BOOTLOADER_WAIT)
        try:
            name, flags = self.dev.ping_raw()
        except ms.PORT_ERRORS as e:
            name, flags = self.error(e), 0
        if flags & mh.FLAG_BOOTLOADER:
            self.fact("bootloader: %s still waits after %d s" % (name, BOOTLOADER_WAIT))
        else:
            wrong.append("the bootloader did not wait for %d s (%s)" % (BOOTLOADER_WAIT, name))
        self.close()
        self.connect()                  # starts the firmware

        if self.firmware[:-len(HANGTEST)] in self.wrong_pictures:
            self.fact("nobody was asked about the picture after the restarts: this is the firmware "
                      "with the wrong picture")
        else:
            show(self.dev, framed_pattern())
            say("The display shows the test pattern: soft colours, a grid, six boxes, a red frame.")
            if self.ask(QUESTION, "test pattern after the restarts"):
                wrong.append("wrong picture after the restarts")
        if hangs and not wrong and not any(text.endswith(NO_RESTART) for text in hangs):
            # Only not in the way that was expected. Older firmware has no watchdog at all.
            self.record["excused"] = "no reason to go back: the display came back every time"
        if hangs + wrong:
            raise Failed("; ".join(hangs + wrong))

    # ---- writing a firmware ----

    def command(self, *options):
        """How to start this program again."""
        return " ".join(("python3 tools/mel007_check.py", self.args.port) + options)

    def flash(self, image):
        """Asks and writes it. Asks again if that failed. True if the display runs it."""
        about, failed = image.about(), []
        say("\n%(version)s, %(bytes)d bytes, SHA256 %(sha256)s" % about)
        say("That is the SHA256 in the file SHA256SUMS." if image.compared else
            "SHA256 NOT COMPARED: it is not in a file SHA256SUMS next to this one. Is it the same\n"
            "as on the computer that you have it from? A damaged firmware does not start.")
        while self.ask("Write %s (%s) to the display now?" % (image.path, image.version)):
            self.on_display = None
            with self.signals.held():
                with self.recorded("flash", "write " + image.version) as record:
                    record["numbers"] = about
                    self.write(image)
                    self.on_display = image
            if self.on_display:
                for old in failed:
                    old["excused"] = "solved: the next attempt worked"
                return True
            failed.append(record)
            say(self.after_failure())
        with self.recorded("flash", "write " + image.version) as record:
            record["numbers"] = about
            raise Skip("not wanted")
        return False

    def write(self, image):
        say("Do not switch the display off now. Ctrl-C waits until this is done.")
        self.dev = self.patiently(mh.Mel007)
        try:
            self.firmware = self.dev.flash_firmware(image.data, log=lambda text: say("  " + text))
        finally:
            self.close()
        self.record["firmware"] = self.firmware
        if self.firmware != image.version:
            raise Failed("the display says it is %s" % self.firmware)

    def after_failure(self):
        """What the display does after a write that has failed, and what helps."""
        try:
            running = self.patiently(lambda _port: self.hello(), 5)
        except ms.PORT_ERRORS:
            return ("The display does not answer. Wait 15 s and try again. If that does not work:\n"
                    + RESCUE)
        if running:
            return "The display runs this firmware now. You can try again."
        return ("The display waits in its bootloader now. Simply try again. If that does not work:\n"
                + RESCUE)

    # ---- everything in order ----

    def keep(self, image):
        """This one has to be on the display at the end, unless it is the test image."""
        if not image.version.endswith(HANGTEST):
            self.wanted, self.file = image.version, image

    def pictures(self):
        """The step "picture", and what to do if the person has seen something wrong."""
        self.step("picture")
        wrong, slow = self.record, self.args.slow
        if "y" not in wrong["answers"].values():
            return
        say("\nWhat does that mean? Most likely the display gets its pixels faster than its panel\n"
            "can take them. Nothing is broken. A firmware with a slower bus helps then.")
        if not slow:
            say("If you have such an image, write it and look at the pictures again:\n  "
                + self.command("--flash SLOW.bin", "--steps picture"))
            return
        if self.flash(slow):
            if self.step("picture", "picture with the slower bus") == PASSED:
                say("The slower bus helps: %s stays on the display." % slow.version)
                wrong["excused"] = "solved: the slower bus helps"
                self.keep(slow)
                return
            say("It is also wrong with the slower bus. So the speed is not the reason. Did the\n"
                "old firmware show it, too? Then look at the cable of the panel.")
        self.restore()

    def restore(self):
        """Brings back the image that has to stay on the display."""
        if self.file and self.on_display is not self.file:
            self.flash(self.file)

    def round(self):
        args = self.args
        if self.step("speed", "speed before") == PASSED:
            self.before = self.record["numbers"]
        first = len(self.report["steps"])
        # Nobody has to write a firmware again that is there already.
        if self.flash(args.round) or not self.failures(first) and self.runs(args.round):
            self.on_display = args.round
            self.keep(args.round)
            self.step("link")
            self.step("speed", "speed after")
            self.pictures()
            if self.file is not args.round:     # this one stays, so it is the one to measure
                self.step("link", "link with the slower bus")
                self.step("speed", "speed with the slower bus")
            self.step("sound")
            self.step("touch")
            if args.hangtest and self.flash(args.hangtest):
                self.step("watchdog")
        else:
            say("\nThe other steps need this firmware.")
        reasons = [step["title"] for step in self.failures(first) if not step["excused"]]
        if args.back and reasons:
            say("\nThis has failed: %s.\nIf you like, the old firmware comes back now."
                % ", ".join(reasons))
            if self.flash(args.back):
                self.keep(args.back)
        self.restore()

    def runs(self, image):
        try:
            return self.hello() == image.version
        except ms.PORT_ERRORS:
            return False

    def failures(self, first=0):
        """The steps that have failed, from this one on."""
        return [step for step in self.report["steps"][first:] if step["result"] == FAILED]

    def end(self):
        """The last step, whatever has happened: the right firmware has to run."""
        self.dev.fill(0, 0, W, H, 0x0000)
        self.dev.text(60, 150, "CHECK DONE", 4, 0x07E0)
        if self.firmware.endswith(HANGTEST):
            raise Failed("the test image must not stay on the display")
        if self.wanted and self.firmware != self.wanted:
            raise Failed("%s has to be on the display" % self.wanted)

    def run(self):
        """Returns the exit code."""
        try:
            self.wanted = self.hello()
        except ms.PORT_ERRORS as e:
            say("No answer from the display: %s\nIs the cable in? Is the port right? Does another "
                "program use it?" % e)
            return 1
        stopped = True
        try:
            if self.args.round:
                self.round()
            else:
                if self.args.flash and self.flash(self.args.flash):
                    self.keep(self.args.flash)
                for name in self.args.steps:
                    self.pictures() if name == "picture" else self.step(name)
            stopped = False
        except KeyboardInterrupt:
            say("\nStopped. Please wait until the display is ready again.")
        finally:
            self.signals.hold = True
            time.sleep(SILENCE)         # for a frame that was broken off
            right = self.step("end", "display at the end") == PASSED
            failed = self.failures()
            result = "stopped" if stopped else FAILED if failed else "nothing failed"
            self.report.update(result=result, ended=self.now())
            self.save()
            say("\n" + self.text())
            say("Report: %s and %s" % (self.args.report, text_path(self.args.report)))
        if not right:
            image = self.file or self.args.round
            say("\nTHE DISPLAY IS NOT READY: %s\nIs its cable in? Write its firmware with:\n  %s\n"
                "If it does not answer: %s" % (
                    self.record["reason"],
                    self.command("--flash", image.path if image else "mel007.bin"), RESCUE))
        return int(stopped or bool(failed))

    # ---- report ----

    def text(self):
        report = self.report
        lines = ["MEL007 display check, %s" % report["started"],
                 "%s, Python %s, numpy %s" % (report["model"] or report["machine"],
                                              report["python"], report["numpy"]), ""]
        for step in report["steps"]:
            lines.append("%-8s %-30s %-28s %6.0f s" % (
                step["result"], step["title"], step["firmware"], step["seconds"]))
            details = [step["reason"], step["excused"], *step["facts"]]
            if step["step"] == "flash":
                details.append("%(bytes)d bytes, SHA256 %(sha256)s" % step["numbers"]
                               + ("" if step["numbers"]["compared"] else ", not compared"))
            if step["answers"]:
                details.append("answers: " + ", ".join(
                    "%s %s" % item for item in step["answers"].items()))
            lines += ["         " + line for line in details if line]
        results = [step["result"] for step in report["steps"]]
        lines += ["", "Result: %s (%s)" % (report["result"], ", ".join(
            "%d %s" % (results.count(r), r) for r in (PASSED, FAILED, SKIPPED)))]
        return "\n".join(lines) + "\n"

    def save(self):
        """After each step: whatever happens next, this much is there. First into another
        file: a full disk or a power cut leaves the last good report."""
        path = self.args.report
        try:
            for name, text in ((path, json.dumps(self.report, indent=1) + "\n"),
                               (text_path(path), self.text())):
                with open(name + ".tmp", "w", encoding="utf-8", errors="replace") as f:
                    f.write(text)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(name + ".tmp", name)
        except OSError as e:
            say("Cannot write the report: %s" % e)


class Step:
    """What the list of steps says about one, and the method that does it."""

    def __init__(self, seconds, about, run=None):
        self.seconds, self.about, self.run = seconds, about, run


STEPS = {
    "link": Step(20, "does the display answer to everything?", Check.link),
    "speed": Step(60, "how fast is it?", Check.speed),
    "picture": Step(120, "are the pictures right? (you look)", Check.picture),
    "sound": Step(60, "do the tones work? (you listen)", Check.sound),
    "touch": Step(45, "is the touch exact? (you tap five crosses)", Check.touch),
    "watchdog": Step(90, "does it come back after a hang? (only with the test image)",
                     Check.watchdog),
    "end": Step(5, "does the right firmware run?", Check.end),      # always, not to choose
}
CHOICE = [name for name in STEPS if name != "end"]
FLASH = Step(15, "writes a firmware (asks you first)")


# ---- command line ----

def text_path(path):
    return os.path.splitext(path)[0] + ".txt"


def plan(args):
    """The list of the steps, as text."""
    if args.round:
        steps = [("speed", ""), ("flash", args.round.version)]
        steps += [(name, "") for name in ("link", "speed", "picture", "sound", "touch")]
        if args.hangtest:
            steps += [("flash", args.hangtest.version), ("watchdog", ""),
                      ("flash", args.round.version)]
    else:
        steps = [("flash", args.flash.version)] if args.flash else []
        steps += [(name, "") for name in args.steps]
    lines, total = ["This will happen:"], 0
    for n, (name, version) in enumerate(steps, 1):
        step = STEPS.get(name, FLASH)
        total += step.seconds
        lines.append("%3d. %-9s %3d s  %s%s" % (n, name, step.seconds, step.about,
                                                ": " + version if version else ""))
    lines.append("Together about %d minutes. Answer the questions with y (yes) or n (no) and\n"
                 "Enter. Ctrl-C stops the check at any time." % -(-total // 60))
    return "\n".join(lines)


def file_type(load):
    """load() for argparse, with its own message for a file that is no good."""
    def convert(path):
        try:
            return load(path)
        except (OSError, ValueError) as e:
            raise argparse.ArgumentTypeError(e) from e
    return convert


def step_names(text):
    names = [name.strip() for name in text.split(",")]
    for name in names:
        if name not in CHOICE:
            raise argparse.ArgumentTypeError("%r is not one of %s" % (name, ", ".join(CHOICE)))
    return names


def parse(argv=None):
    image = file_type(Image)
    p = argparse.ArgumentParser(description="Guided check of a MEL007 display")
    p.add_argument("port", help="serial port of the display: /dev/mel007, /dev/ttyACM0, COM5 ...")
    p.add_argument("--steps", type=step_names, metavar="LIST",
                   help="only these, for example link,touch. All are: %s" % ",".join(CHOICE))
    p.add_argument("--report", metavar="FILE.json",
                   help="where the report goes, with FILE.txt next to it "
                        "(default: ~/mel007-check/<date-time>.json)")
    p.add_argument("--compare", type=file_type(load_speed), metavar="FILE",
                   help="compare the speed with this earlier report")
    p.add_argument("--calibration", default=ms.DEFAULT_CALIBRATION, metavar="FILE",
                   help="calibration for the step touch (default: the one of the bridge)")
    f = p.add_argument_group("firmware (each of them is a question before it is written)")
    f.add_argument("--flash", type=image, metavar="FILE.bin",
                   help="write this firmware, then do the --steps, if there are any")
    f.add_argument("--slow", type=image, metavar="SLOW.bin",
                   help="firmware with a slower bus, for the case that the pictures are wrong")
    f.add_argument("--round", type=image, metavar="NEW.bin",
                   help="a whole test round: speed before, write NEW, all steps with it")
    f.add_argument("--hangtest", type=image, metavar="HANG.bin",
                   help="for --round: the image that hangs on command (watchdog)")
    f.add_argument("--back", type=image, metavar="OLD.bin",
                   help="for --round: the firmware to go back to if something fails")
    args = p.parse_args(argv)
    if args.round and (args.steps or args.flash or args.compare):
        p.error("--round does everything by itself, without --steps, --flash and --compare")
    if not args.round and (args.hangtest or args.back):
        p.error("--hangtest and --back are for --round")
    if args.hangtest and not args.hangtest.version.endswith(HANGTEST):
        p.error("--hangtest: %s is not the test image" % args.hangtest.version)
    for option in ("round", "slow", "back"):    # these can stay on the display
        image = getattr(args, option)
        if image and image.version.endswith(HANGTEST):
            p.error("--%s: %s is the test image" % (option, image.version))
    if args.steps is None:
        args.steps = [] if args.flash else CHOICE
    if args.report and args.report.lower().endswith(".txt"):
        p.error("--report: this is the name of the JSON file, the text goes into a .txt next to it")
    if not args.report:
        args.report = os.path.join(os.path.expanduser("~"), "mel007-check",
                                   time.strftime("%Y-%m-%d_%H-%M-%S.json"))
    try:
        os.makedirs(os.path.dirname(os.path.abspath(args.report)), exist_ok=True)
        bench.check_writable(args.report)
    except OSError as e:
        p.error("cannot write the report: %s" % e)
    return args


def main(argv=None):
    args = parse(argv)
    say(plan(args))
    with Signals() as signals:
        check, service = Check(args, signals), Service()
        try:
            if not service.take_lock():
                say("\nAnother check or a firmware update (mel007_flash.sh) is running. Try again "
                    "later.")
                return 1
            if service.running():
                say("\nThe service mel007-screen uses the display.")
                if not check.ask("Stop it for the check? It starts again at the end."):
                    say("Then nothing can be checked.")
                    return 1
                if not service.stop():
                    return 1
            return check.run()
        except KeyboardInterrupt:
            say("\nStopped.")
            return 1
        finally:
            signals.hold = True
            service.start()


if __name__ == "__main__":
    sys.exit(main())
