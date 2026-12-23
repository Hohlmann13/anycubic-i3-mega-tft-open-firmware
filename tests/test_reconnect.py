# What happens when the display hangs, restarts or gets unplugged: offline
# tests with a simulated serial port and a simulated clock, so nothing here
# waits for real. No hardware, no X server.
#
#   python -m unittest discover -s tests -v
import contextlib
import importlib.util
import io
import itertools
import os
import random
import signal
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from unittest import mock

import numpy as np
import serial

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _d in ("tools", "pi", "tests"):
    sys.path.insert(0, os.path.join(ROOT, _d))

import mel007_host as mh        # noqa: E402
import mel007_record as record  # noqa: E402
import mel007_screen as ms      # noqa: E402
import test_mel007_screen as base  # noqa: E402
from mel007_sim import Mel007Sim  # noqa: E402

W, H = mh.WIDTH, mh.HEIGHT


class TermiosError(Exception):
    """termios.error: like the real one no OSError. Windows has none."""


class EventClock(base.FakeClock):
    """A clock on which things happen while the program waits."""

    def __init__(self):
        super().__init__()
        self.events = []
        self.order = itertools.count()
        self.wrong_by = 0               # wall clock, until the network sets it

    def time(self):
        return self.now + self.wrong_by

    def set_right(self):
        self.wrong_by = 1e8

    def after(self, seconds, what):
        self.events.append((self.now + seconds, next(self.order), what))
        self.events.sort()

    def sleep(self, seconds):
        end = self.now + seconds
        while self.events and self.events[0][0] <= end:
            when, _, what = self.events.pop(0)
            self.now = max(self.now, when)
            what()
        self.now = end


class UsbDisplay(Mel007Sim):
    """On USB the port goes away while the display restarts."""

    BEEP_MS = 65535                         # like firmware 0.4.0
    line = None
    restart_delay, restart_time = 0.01, 0.5
    more_flags = 0                      # for PING

    def _firmware(self, cmd, p):
        super()._firmware(cmd, p)
        if self.bootloader:             # command BOOTLOADER
            self._restart()
        if cmd == mh.CMD_BEEP and not self.more_flags & mh.FLAG_TONE:
            # does nothing else until the tone is over: 1000 ms last 3.35 s
            self.line.hang = True
            self.line.clock.after(self.beeps[-1][0] * 0.00335, self._tone_over)

    def _tone_over(self):
        self.line.hang = False

    def _reply(self, cmd, status, payload=b""):
        if cmd == mh.CMD_PING and self.more_flags:
            payload = payload[:-1] + bytes([payload[-1] | self.more_flags])
            self.more_flags &= ~mh.FLAG_HANG
        super()._reply(cmd, status, payload)

    def _boot(self, cmd, p):
        super()._boot(cmd, p)
        if not self.bootloader:         # command RUN
            self._restart()

    def _restart(self):
        """What runs now goes on for a moment after its answer."""
        self.bootloader, following = not self.bootloader, self.bootloader

        def restarted():
            self.bootloader = following
            self.power_on()
            self.line.plug()

        self.line.clock.after(self.restart_delay, self.line.unplug)
        self.line.clock.after(self.restart_delay + self.restart_time, restarted)

    def power_on(self):
        """The old picture and half a frame are gone."""
        self.fb[:] = 0
        self.inbuf.clear()
        self.outbuf.clear()


class Line:
    """The cable, the driver in the kernel and the display behind it."""

    RATE = 60000.0              # bytes per second, as measured over J1

    def __init__(self, clock, sim):
        self.clock, self.sim, sim.line = clock, sim, self
        self.ports = []                 # every serial.Serial() so far
        self.device = None              # a new object each time it is plugged in
        self.number = None              # N in /dev/ttyACMN
        self.hang = False               # takes no data, sends none
        self.mute = False               # takes data, but no answer arrives; on
                                        # J1 this is also what a hang looks like
        self.garbage = None             # iterator: arrives instead of the answers
        self.garbage_pause = 0.001      # seconds per byte
        self.plug()

    def serial(self):
        self.ports.append(FakeSerial(self))
        return self.ports[-1]

    def plug(self):
        """The display gets the lowest number that no open port holds."""
        held = {p.number for p in self.ports if p.is_open}
        self.number = min(set(range(9)) - held)
        self.device = object()

    def unplug(self):
        self.device = None

    def receive(self, n):
        if self.garbage:
            byte = next(self.garbage)
            self.clock.sleep(self.garbage_pause)
            return bytes([byte])
        if self.mute:
            self.sim.outbuf.clear()
        data = b"" if self.hang else self.sim.read(n)
        self.clock.sleep(len(data) / self.RATE)
        return data


class FakeSerial:
    """serial.Serial as pyserial 3.5 behaves on Linux, as far as Mel007
    uses it. Whatever waits moves the clock."""

    def __init__(self, line):
        self.line = line
        self.device = self.number = None    # what was there at open()
        self.port = self.baudrate = self.write_timeout = self.exclusive = None
        self.dtr = self.rts = True
        self.is_open = False
        self.unsent = 0
        self._timeout = None

    def _gone(self):
        return self.device is not self.line.device

    def _check(self, error):
        if not self.is_open:
            raise serial.PortNotOpenError()
        if self._gone():
            raise error

    @property
    def timeout(self):
        return self._timeout

    @timeout.setter
    def timeout(self, t):
        self._timeout = t
        if self.is_open and self._gone():
            raise serial.SerialException("Could not configure port: Input/output error")

    def open(self):
        if self.is_open:
            raise serial.SerialException("Port is already open.")
        if self.line.device is None or self.port not in (
                "/dev/mel007", "/dev/ttyACM%d" % self.line.number):
            raise serial.SerialException(2, "could not open port %s" % self.port)
        if self.exclusive and any(p.is_open and p.device is self.line.device
                                  for p in self.line.ports):
            raise serial.SerialException(11, "Could not exclusively lock port")
        self.device, self.number = self.line.device, self.line.number
        self.unsent, self.is_open = 0, True

    def close(self):
        if self.is_open:
            if self.unsent and not self._gone():
                self.line.clock.sleep(30)       # closing_wait of the tty
            self.is_open = False

    def reset_input_buffer(self):
        self._check(TermiosError(5, "Input/output error"))
        self.line.sim.reset_input_buffer()

    def reset_output_buffer(self):
        self._check(TermiosError(5, "Input/output error"))
        self.unsent = 0

    def write(self, data):
        """Ends when the display has taken everything: pyserial waits until
        the port is writable again, also after the last piece, and cdc_acm
        says so only while no packet is on its way."""
        gone = serial.SerialException("write failed: Input/output error")
        clock = self.line.clock
        end = clock.now + (self.write_timeout or 1e9)
        self._check(gone)
        for i in range(0, len(data), 1024):
            piece = data[i:i + 1024]
            self.unsent = len(piece)
            while self.line.hang:
                if self.write_timeout is None:
                    raise AssertionError("write() would wait for ever")
                if clock.now > end - 1e-6:
                    raise serial.SerialTimeoutException("Write timeout")
                clock.sleep(min(0.01, end - clock.now))
                self._check(gone)
            clock.sleep(len(piece) / self.line.RATE)
            self._check(gone)
            self.unsent = 0
            self.line.sim.write(piece)
            if clock.now > end:
                raise serial.SerialTimeoutException("Write timeout")
        return len(data)

    def read(self, size=1):
        if self._timeout is None:
            raise AssertionError("read() could wait for ever")
        clock, out = self.line.clock, b""
        end = clock.now + self._timeout
        while True:
            self._check(serial.SerialException(
                "device reports readiness to read but returned no data"))
            out += self.line.receive(size - len(out))
            if len(out) == size or clock.now > end - 1e-6:
                return out
            clock.sleep(min(0.01, end - clock.now))


class FakeX:
    """An X server and as much of python-xlib as the bridge uses, whether
    the real package is installed or not."""

    class ConnectionClosedError(Exception):
        """Like the errors in Xlib.error: nothing but an Exception."""

    def __init__(self):
        self.running = self.has_xtest = True
        self.connections = []
        self.pressed = False
        self.clicks = []                # ("down" or "up", x, y)

    def stop(self):
        self.running = self.pressed = False
        self.connections.clear()

    def start(self):
        self.running = True

    def fake_input(self, display, kind, detail=0, x=0, y=0):
        display.queue.append((kind, x, y))

    def modules(self):
        """What "from Xlib import ..." finds, for sys.modules."""
        m = {name: types.ModuleType(name) for name in (
            "Xlib", "Xlib.X", "Xlib.display", "Xlib.ext", "Xlib.ext.xtest")}
        m["Xlib"].X, m["Xlib"].display = m["Xlib.X"], m["Xlib.display"]
        m["Xlib"].ext, m["Xlib.ext"].xtest = m["Xlib.ext"], m["Xlib.ext.xtest"]
        m["Xlib.X"].MotionNotify = "move"
        m["Xlib.X"].ButtonPress, m["Xlib.X"].ButtonRelease = "down", "up"
        m["Xlib.display"].Display = lambda name: FakeConnection(self, name)
        m["Xlib.ext.xtest"].fake_input = self.fake_input
        return m


class FakeConnection:
    """Xlib.display.Display: requests wait until sync() sends them, and only
    then a lost connection shows up."""

    def __init__(self, x, name):
        if not x.running:
            raise x.ConnectionClosedError("Can't connect to display %s" % name)
        self.x, self.queue, self.pos = x, [], (0, 0)
        x.connections.append(self)

    def sync(self):
        if self not in self.x.connections:
            raise self.x.ConnectionClosedError("Display connection closed by server")
        for kind, x, y in self.queue:
            if kind == "move":
                self.pos = x, y
            else:
                self.x.pressed = kind == "down"
                self.x.clicks.append((kind,) + self.pos)
        self.queue.clear()

    def has_extension(self, name):
        self.sync()
        return name == "XTEST" and self.x.has_xtest

    def close(self):
        self.sync()
        self.x.connections.remove(self)


class PointerTest(unittest.TestCase):
    def setUp(self):
        self.x = FakeX()
        patch = mock.patch.dict(sys.modules, self.x.modules())
        patch.start()
        self.addCleanup(patch.stop)

    def test_clicks(self):
        ptr = ms.make_pointer("auto", ":99")
        self.assertIsInstance(ptr, ms.XTestPointer)
        ptr.event("down", 10, 20)
        self.assertTrue(self.x.pressed)
        ptr.event("move", 11, 21)
        ptr.event("up", 12, 22)
        self.assertEqual(self.x.clicks, [("down", 10, 20), ("up", 12, 22)])
        ptr.close()
        self.assertEqual(self.x.connections, [])

    def test_x_server_goes_away(self):
        ptr = ms.XTestPointer(":99")
        self.x.stop()
        with self.assertRaisesRegex(RuntimeError, "X server: Display connection closed"):
            ptr.event("down", 1, 2)
        ptr.close()                     # does not raise
        with self.assertRaisesRegex(RuntimeError, "X server :99: Can't connect"):
            ms.make_pointer("auto", ":99")

    def test_x_server_without_xtest(self):
        self.x.has_xtest = False
        with self.assertRaisesRegex(RuntimeError, "XTEST"):
            ms.XTestPointer(":99")
        self.assertEqual(self.x.connections, [])

    def test_without_python_xlib(self):
        with mock.patch.dict(sys.modules, Xlib=None):
            self.assertIsInstance(ms.make_pointer("auto", ":99"), ms.XdotoolPointer)
            with self.assertRaises(ImportError):
                ms.make_pointer("xtest", ":99")

    def test_xdotool(self):
        ptr = ms.XdotoolPointer(":99")
        with mock.patch.object(ms.subprocess, "run") as run:
            ptr.event("down", 10, 20)
        self.assertEqual(run.call_args.args[0],
                         ["xdotool", "mousemove", "10", "20", "mousedown", "1"])
        self.assertEqual(run.call_args.kwargs["env"]["DISPLAY"], ":99")
        self.assertTrue(run.call_args.kwargs["check"])
        for error in (FileNotFoundError(2, "No such file or directory"),
                      subprocess.TimeoutExpired("xdotool", run.call_args.kwargs["timeout"]),
                      subprocess.CalledProcessError(1, "xdotool")):
            with mock.patch.object(ms.subprocess, "run", side_effect=error):
                with self.assertRaisesRegex(RuntimeError, "xdotool"):
                    ptr.event("up", 10, 20)
        ptr.close()

    def test_uinput(self):
        evdev = mock.MagicMock()
        with mock.patch.dict(sys.modules, evdev=evdev):
            ptr = ms.UinputTouch()
            ptr.event("down", 1, 2)
            ptr.close()
            evdev.UInput.return_value.close.assert_called_once_with()
            evdev.UInput.side_effect = Exception('"/dev/uinput" cannot be opened')
            with self.assertRaisesRegex(RuntimeError, "uinput"):
                ms.UinputTouch()


@unittest.skipUnless(importlib.util.find_spec("Xlib"), "python-xlib is not installed")
class RealXlibTest(unittest.TestCase):
    def test_no_x_server(self):
        with self.assertRaisesRegex(RuntimeError, "X server :987: "):
            ms.make_pointer("auto", ":987")


class LineTest(unittest.TestCase):
    """Runs the real Mel007 on a simulated line."""

    def setUp(self):
        self.clock = EventClock()
        self.sim = UsbDisplay(usb=True, pal=True)
        self.line = Line(self.clock, self.sim)
        for patch in (mock.patch.object(mh, "time", self.clock),
                      mock.patch.object(ms, "time", self.clock),
                      mock.patch.object(serial, "Serial", self.line.serial),
                      mock.patch.object(mh, "PORT_ERRORS",
                                        mh.PORT_ERRORS + (TermiosError,)),
                      mock.patch.object(ms, "PORT_ERRORS",
                                        ms.PORT_ERRORS + (TermiosError,))):
            patch.start()
            self.addCleanup(patch.stop)


class PortTest(LineTest):
    def test_termios_error_is_a_port_error(self):
        """The two modules as they are loaded on Linux."""
        def load(module, **others):
            spec = importlib.util.spec_from_file_location("on_linux", module.__file__)
            loaded = importlib.util.module_from_spec(spec)
            with mock.patch.dict(sys.modules, others):
                spec.loader.exec_module(loaded)
            return loaded

        termios = types.ModuleType("termios")
        termios.error = type("error", (Exception,), {})
        host = load(mh, termios=termios)
        self.assertIn(termios.error, host.PORT_ERRORS)
        self.assertIn(termios.error, load(ms, mel007_host=host).PORT_ERRORS)

    def test_write_to_a_hanging_display_ends(self):
        dev = mh.Mel007("/dev/mel007")
        self.line.hang = True
        start = self.clock.now
        with self.assertRaises(serial.SerialTimeoutException):
            dev.blit(0, 0, W, H, bytes(2 * W * H))
        dev.close()
        self.assertFalse(self.line.ports[0].is_open)
        self.assertAlmostEqual(self.clock.now - start, mh.WRITE_TIMEOUT, places=1)

    def test_longest_frames_have_time_enough(self):
        dev = mh.Mel007("/dev/mel007")
        dev.blit(0, 0, W, H, b"\x34\x12" * (W * H))
        self.assertTrue((self.sim.fb == 0x1234).all())

    def test_close_does_not_wait_for_unsent_data(self):
        dev = mh.Mel007("/dev/mel007")
        self.line.hang = True
        with self.assertRaises(serial.SerialTimeoutException):
            dev.ping_raw()              # the kernel takes it, the display does not
        self.assertGreater(self.line.ports[0].unsent, 0)
        start = self.clock.now
        dev.close()
        self.assertFalse(self.line.ports[0].is_open)
        self.assertEqual(self.clock.now, start)

    def test_close_never_raises(self):
        dev = mh.Mel007("/dev/mel007")
        self.line.unplug()
        dev.close()
        self.assertFalse(self.line.ports[0].is_open)
        dev.close()                     # and once more
        dev = mh.Mel007(None, ser=mock.Mock(**{
            "reset_output_buffer.side_effect": TermiosError(5, "Input/output error"),
            "close.side_effect": OSError(5, "Input/output error")}))
        dev.close()
        dev.ser.close.assert_called_once_with()

    def test_port_that_vanishes_while_it_is_opened(self):
        with mock.patch.object(FakeSerial, "reset_input_buffer",
                               side_effect=TermiosError(5, "Input/output error")):
            with self.assertRaises(TermiosError):
                mh.Mel007("/dev/mel007")
        self.assertFalse(self.line.ports[0].is_open)

    def test_one_program_at_a_time(self):
        bridge = mh.Mel007("/dev/mel007")
        with self.assertRaisesRegex(serial.SerialException, "lock"):
            mh.Mel007("/dev/mel007")
        self.assertEqual(bridge.ping_raw()[0], self.sim.fw_name)
        bridge.close()
        mh.Mel007("/dev/mel007").close()

    def timed(self, f, *args):
        """(error text, simulated seconds) of a request that has to fail."""
        start = self.clock.now
        with self.assertRaises(mh.Mel007Error) as e:
            f(*args)
        return str(e.exception), self.clock.now - start

    def test_garbage_without_end(self):
        dev = mh.Mel007("/dev/mel007")
        rng = random.Random(1)
        for pause in (0.001, 0.1, 2.9):     # also slower than the read timeout allows
            self.line.garbage_pause = pause
            self.line.garbage = itertools.repeat(0x00)
            error, seconds = self.timed(dev.ping_raw)
            self.assertIn("garbage", error)
            self.assertLess(seconds, 6.1)
            self.line.garbage = iter(lambda: rng.randrange(256), None)
            for _ in range(20):
                self.assertLess(self.timed(dev.ping_raw)[1], 20)
        self.line.garbage = None
        self.sim.outbuf += b"\x00\xff\xa5"    # the rest of something older
        self.assertEqual(dev.ping_raw()[0], self.sim.fw_name)

    def test_absurd_length_is_refused_at_once(self):
        dev = mh.Mel007("/dev/mel007")
        self.line.garbage = iter(bytes([mh.SYNC_DEV, mh.CMD_PING, 0, 0x01, 0x01]))
        error, seconds = self.timed(dev.ping_raw)
        self.assertIn("length", error)
        self.assertLess(seconds, 0.1)

    def test_wrong_answers(self):
        """The answer to another command, and every possible wrong bit."""
        dev = mh.Mel007("/dev/mel007")
        reply = self.sim._reply
        self.sim._reply = lambda cmd, *more: reply(mh.CMD_FILL, *more)
        self.assertIn("answer to 0x02, expected 0x05", self.timed(dev.touch)[0])
        self.sim._reply = reply
        for bit in range(8 * 11):
            with self.subTest(byte=bit // 8, bit=bit % 8):
                def wrong_bit(*answer, bit=bit):
                    reply(*answer)
                    self.sim.outbuf[bit // 8] ^= 1 << bit % 8

                self.sim._reply = wrong_bit
                self.timed(dev.touch)
                dev.ser.reset_input_buffer()

    def test_odd_answers(self):
        """A right frame with a payload that makes no sense."""
        dev = mh.Mel007("/dev/mel007")
        for call, cmd, payloads in (
                (dev.ping_raw, mh.CMD_PING, (b"", b"\0", b"MEL007", b"MEL007\0")),
                (dev.touch, mh.CMD_TOUCH, (b"", b"\1\2\3\4", bytes(6))),
                (lambda: dev.text(0, 0, "X"), mh.CMD_TEXT, (b"", b"\1", bytes(3)))):
            for payload in payloads:
                with self.subTest(cmd=cmd, payload=payload):
                    self.sim._firmware = lambda c, p, answer=payload: \
                        self.sim._reply(c, 0, answer)
                    self.assertIn("bad answer", self.timed(call)[0])

    def test_flags(self):
        dev = mh.Mel007("/dev/mel007")
        self.assertEqual((dev.flags, dev.pal, dev.tone, dev.hang), (0, False, False, False))
        for pal in (False, True):
            for flags in (0, mh.FLAG_TONE, mh.FLAG_HANG, mh.FLAG_TONE | mh.FLAG_HANG):
                self.sim.pal, self.sim.more_flags = pal, flags
                self.assertEqual(dev.ping_raw()[1], dev.flags)
                self.assertEqual(dev.flags & 0xE0, flags | (mh.FLAG_PAL if pal else 0))
                self.assertEqual((dev.pal, dev.tone, dev.hang),
                                 (pal, bool(flags & mh.FLAG_TONE), bool(flags & mh.FLAG_HANG)))
        self.sim.bootloader = True      # there these bits say nothing
        self.sim.more_flags = 0xE0
        dev.ping_raw()
        self.assertEqual((dev.flags & 0xE0, dev.pal, dev.tone, dev.hang),
                         (0xE0, False, False, False))

    def test_ping_command(self):
        def ping():
            out = io.StringIO()
            with mock.patch.object(sys, "argv", ["mel007_host.py", "/dev/mel007", "ping"]):
                with contextlib.redirect_stdout(out):
                    self.assertEqual(mh.main(), 0)
            return out.getvalue()

        plain = "MEL007-FW 0.3, crystal ok, rx overflow False, usb host True"
        self.assertEqual(ping(), plain + "\n")
        self.sim.more_flags = mh.FLAG_TONE | mh.FLAG_HANG
        self.assertEqual(ping(), plain + ", tones in the background, "
                         "RESTARTED BY ITSELF AFTER A HANG (watchdog)\n")
        self.assertEqual(ping(), plain + ", tones in the background\n")

    def test_beep_command(self):
        for more, tone in (((), (200, 2700)), (("440",), (200, 440)),
                           (("440", "500"), (500, 440))):
            with mock.patch.object(sys, "argv", ["mel007_host.py", "/dev/mel007", "beep", *more]):
                self.assertEqual(mh.main(), 0)
            self.assertEqual(self.sim.beeps.pop(), tone)

    def test_beep(self):
        """Up to firmware 0.4.0 the answer comes when the tone is over."""
        dev = mh.Mel007("/dev/mel007")
        for ms_, tone, seconds in ((60, False, 0.2), (3000, False, 10.05),
                                   (65535, False, 219.5), (3000, True, 0)):
            with self.subTest(ms=ms_, tone=tone):
                self.sim.more_flags = mh.FLAG_TONE if tone else 0
                dev.ping_raw()
                start = self.clock.now
                dev.beep(ms_, 440)
                self.assertEqual(self.sim.beeps[-1], (ms_, 440))
                self.assertAlmostEqual(self.clock.now - start, seconds, delta=0.1)
                self.assertEqual(dev.ser.timeout, 3.0)
        self.line.mute = True           # and a missing answer is still noticed
        self.assertAlmostEqual(self.timed(dev.beep)[1], 3, places=1)
        self.assertEqual(dev.ser.timeout, 3.0)

    def test_update_whenever_the_port_vanishes(self):
        """The display restarts a moment after it answered: the port can go
        away at any point of the next PING (0.43 ms), also just before the
        input buffer is cleared."""
        image = base.UpdateTest.image(3000)
        dev = mh.Mel007("/dev/mel007")
        for step in range(32):
            with self.subTest(step=step):
                self.sim.aprom[:len(image)] = bytes(len(image))
                self.sim.restart_delay = 0.4 + step * 15e-6
                self.assertEqual(dev.flash_firmware(image, log=lambda s: None),
                                 self.sim.fw_name)
                self.assertEqual(self.sim.aprom[:len(image)], image)
                self.assertEqual(dev.ser.timeout, 3.0)

    def test_update_keeps_the_port_number(self):
        """/dev/ttyACM0 must not become /dev/ttyACM1 during an update, no
        matter how fast the display is back."""
        image = base.UpdateTest.image(3000)
        for delay, away in ((0.01, 0.2), (0.01, 2.0), (0.4, 0.2), (0.7, 0.1)):
            with self.subTest(delay=delay, away=away):
                self.sim.restart_delay, self.sim.restart_time = delay, away
                dev = mh.Mel007("/dev/ttyACM0")
                dev.flash_firmware(image, log=lambda s: None)
                dev.close()
                self.assertEqual(self.line.number, 0)

    def switch_on(self, busy):
        """The bootloader has heard the start of a ping on J1 and stays. It
        is busy at first (USB, or its screen). 16 bytes wait in the UART
        meanwhile, the rest is lost, so that they can end with half a ping.
        It gives that up when nothing comes for 100 ms."""
        write, fifo = self.sim.write, bytearray(4)

        def ready():
            self.sim.write = write
            write(bytes(fifo))
            self.clock.after(0.1, self.sim.inbuf.clear)

        self.line.mute = False
        self.sim.bootloader = True
        self.sim.power_on()
        self.sim.write = lambda data: fifo.extend(data[:16 - len(fifo)])
        self.clock.after(busy, ready)

    def test_rescue(self):
        """The first answer is not the only one, see switch_on()."""
        image = base.UpdateTest.image(3000)
        dev = mh.Mel007("/dev/mel007")
        for busy in (0.1, 0.35):                # boot_usb.bin and boot.bin
            for phase in range(5):
                with self.subTest(busy=busy, phase=phase):
                    self.sim.aprom[:3000] = bytes(3000)
                    self.line.mute = True       # the firmware hangs
                    self.clock.after(8 + phase / 100, lambda busy=busy: self.switch_on(busy))
                    self.assertEqual(dev.rescue(), self.sim.bl_name)
                    self.assertEqual(dev.ser.timeout, 3.0)
                    dev.flash_firmware(image, log=lambda s: None)
                    self.assertEqual(self.sim.aprom[:3000], image)

    def test_rescue_without_bootloader(self):
        dev = mh.Mel007("/dev/mel007")
        for mute in (True, False):              # nothing answers, or the firmware
            with self.subTest(mute=mute):
                self.line.mute = mute
                self.clock.wrong_by = 0
                self.clock.after(0.5, self.clock.set_right)
                error, seconds = self.timed(dev.rescue, 2)
                self.assertIn("no bootloader within 2 s", error)
                self.assertAlmostEqual(seconds, 2, delta=0.1)
                self.assertEqual(dev.ser.timeout, 3.0)

    def test_clock_is_set_while_waiting(self):
        """A Pi starts with a wrong clock and sets it when the network is up."""
        dev = mh.Mel007("/dev/mel007")
        self.clock.after(0.31, self.clock.set_right)
        self.assertEqual(dev.enter_bootloader(), self.sim.bl_name)
        self.clock.wrong_by = 0
        self.clock.after(0.6, self.clock.set_right)
        self.sim.aprom[:3000] = base.UpdateTest.image(3000)
        self.assertEqual(dev.run_firmware(), self.sim.fw_name)
        self.clock.wrong_by = 0
        self.sim.touch_script = iter([(False, 0, 0)] * 100 + [(True, 1000, 2000)] * 10)
        self.clock.after(1, self.clock.set_right)
        self.assertEqual(ms.wait_tap(dev), (1000, 2000))
        self.assertEqual(self.clock.wrong_by, 1e8)


class ServiceTest(LineTest):
    """The whole service, cmd_run(), with a simulated X server."""

    BREAK, REPAIR = 3, 18

    def setUp(self):
        super().setUp()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.fbdir = folder.name
        self.fb_path = os.path.join(self.fbdir, "Xvfb_screen0")
        self.framebuffers = []
        self.logs = []
        self.finger = None              # raw touch reading while it is down
        self.sim.touch_script = lambda: \
            (True,) + self.finger if self.finger else (False, 0, 0)
        self.x = FakeX()
        open_framebuffer = ms.XwdFramebuffer

        def recorded(path):
            self.framebuffers.append(open_framebuffer(path))
            return self.framebuffers[-1]

        for patch in (mock.patch.dict(sys.modules, self.x.modules()),
                      mock.patch.object(ms, "XwdFramebuffer", recorded),
                      mock.patch.object(ms, "log", self.logs.append)):
            patch.start()
            self.addCleanup(patch.stop)
        self.start_x(ms.test_pattern())

    # ---- the X server ----

    def let_go(self):
        """Windows does not replace a file that is still mapped."""
        if os.name == "nt":
            for fb in self.framebuffers:
                fb.close()

    def start_x(self, picture):
        """Xvfb starts with a new file."""
        self.picture = picture
        base.write_xwd(self.fb_path + "~", picture, 16, (0xF800, 0x07E0, 0x001F))
        self.let_go()
        os.replace(self.fb_path + "~", self.fb_path)
        self.x.stop()
        self.x.start()

    def stop_x(self):
        self.let_go()
        os.remove(self.fb_path)
        self.x.stop()

    def draw(self, picture):
        """Something on the X screen changes."""
        self.picture = picture
        with open(self.fb_path, "r+b") as f:
            f.seek(-picture.nbytes, os.SEEK_END)
            f.write(picture.astype("<u2").tobytes())

    @staticmethod
    def page(seed):
        """A picture that is quick to send."""
        small = np.random.default_rng(seed).integers(0, 65536, (8, 12), np.uint16)
        return np.kron(small, np.ones((40, 40), np.uint16)).astype(np.uint16)

    @staticmethod
    def noise(seed):
        """A picture that takes 5 s over J1."""
        return np.random.default_rng(seed).integers(0, 65536, (H, W), np.uint16)

    # ---- running the bridge ----

    def options(self, *more):
        return ["run", "--port", "/dev/mel007", "--fbdir", self.fbdir, "--fps", "5",
                "--calibration", os.path.join(self.fbdir, "none.json"),
                "--moonraker=", *more]      # or it would look for a real one

    def run_bridge(self, seconds, *options):
        args = ms.make_parser().parse_args(self.options(*options))
        end = self.clock.now + seconds
        ms.cmd_run(args, should_stop=lambda: self.clock.now >= end)
        self.assert_cleaned_up()

    def run_until_sigterm(self, seconds, *options):
        """Returns how long the program goes on after "systemctl stop"."""
        self.addCleanup(signal.signal, signal.SIGTERM, signal.getsignal(signal.SIGTERM))
        end = self.clock.now + seconds
        self.clock.after(seconds, lambda: signal.raise_signal(signal.SIGTERM))
        self.assertEqual(ms.main(self.options(*options)), 0)
        self.assert_cleaned_up()
        return self.clock.now - end

    def assert_cleaned_up(self):
        """Nothing stays open or pressed."""
        self.assertFalse(any(p.is_open for p in self.line.ports))
        self.assertTrue(all(fb.f.closed for fb in self.framebuffers))
        self.assertFalse([t for t in threading.enumerate()
                          if "mel007" in t.name or t.name == "moonraker"])
        self.assertEqual(self.x.connections, [])
        self.assertFalse(self.x.pressed)

    def assert_shown(self):
        np.testing.assert_array_equal(self.sim.fb, self.picture)

    def assert_recovers(self, *errors, within=3.0):
        """The display shows the right picture before anything breaks and
        again within some seconds after the repair."""
        self.clock.after(self.BREAK - 0.1, self.assert_shown)
        self.run_bridge(self.REPAIR + within)
        self.assert_shown()
        self.assert_logged(errors, connections=2)

    def assert_logged(self, errors, connections):
        """Each error is logged when it starts, not at every attempt."""
        found = [line for line in self.logs if "retrying" in line]
        self.assertEqual(len(found), len(set(found)), found)
        for error in errors:
            self.assertTrue(any(error in line for line in found), (error, found))
        for line in found:
            self.assertTrue(any(error in line for error in errors), line)
        self.assertEqual(sum(line.startswith("display: ") for line in self.logs),
                         connections)

    def unplug(self):
        self.line.unplug()

    def plug(self):
        self.line.hang = False
        self.sim.power_on()
        self.line.plug()

    def tap(self, when, seconds=0.2):
        self.clock.after(when, lambda: setattr(self, "finger", (2000, 2000)))
        self.clock.after(when + seconds, lambda: setattr(self, "finger", None))

    def assert_clicks(self, n):
        pos = ms.Calibration().apply(2000, 2000)
        self.assertEqual(self.x.clicks, [("down",) + pos, ("up",) + pos] * n)

    def statistics(self):
        """The values of each "stats" line."""
        lines = [line for line in self.logs if line.startswith("stats ")]
        for line in lines:
            self.assertIsNone(record.BRIDGE_ERROR.search(line))
        return [{name: float(value) for name, value in
                 (item.split("=") for item in line.split()[1:])} for line in lines]


class ReconnectTest(ServiceTest):
    """In most tests something breaks after 3 s and works again after 18 s."""

    HANG = "the display restarted by itself after a hang (watchdog)"

    def test_broken_calibration_file(self):
        with open(os.path.join(self.fbdir, "none.json"), "w") as f:
            f.write("[]")
        self.tap(1)
        self.run_bridge(2)
        self.assert_shown()
        self.assert_clicks(1)
        self.assertIn("ignoring calibration file", self.logs[0])
        self.assertIn("using a guess", self.logs[1])

    def test_plugged_in_later(self):
        self.line.unplug()
        self.clock.after(7, self.plug)
        self.run_bridge(10)
        self.assert_shown()
        self.assert_logged(["could not open port"], connections=1)

    def test_unplugged_while_idle(self):
        self.clock.after(self.BREAK, self.unplug)
        self.clock.after(self.REPAIR, self.plug)
        self.assert_recovers("write failed", "could not open port")

    def test_unplugged_for_a_moment(self):
        """Without the udev rule the display must come back as /dev/ttyACM0:
        nothing may hold the old port open meanwhile."""
        self.clock.after(self.BREAK, self.unplug)
        self.clock.after(self.BREAK + 0.5, self.plug)
        self.run_bridge(self.BREAK + 3, "--port", "/dev/ttyACM0")
        self.assert_shown()
        self.assert_logged(["write failed"], connections=2)

    def test_unplugged_during_an_update(self):
        self.clock.after(self.BREAK, lambda: self.draw(self.noise(1)))
        self.clock.after(self.BREAK + 2.5, self.unplug)
        self.clock.after(self.BREAK + 5, lambda: self.draw(self.page(2)))
        self.clock.after(self.REPAIR, self.plug)
        self.assert_recovers("write failed", "could not open port")

    def test_display_hangs(self):
        """It takes no more data until its watchdog restarts it."""
        self.clock.after(self.BREAK, lambda: self.draw(self.noise(1)))
        self.clock.after(self.BREAK + 0.3, lambda: setattr(self.line, "hang", True))
        self.clock.after(self.BREAK + 5, lambda: self.draw(self.page(2)))
        self.clock.after(self.REPAIR, self.unplug)
        self.clock.after(self.REPAIR + 0.5, self.plug)
        self.clock.after(self.REPAIR + 0.5, lambda: setattr(
            self.sim, "more_flags", mh.FLAG_HANG))
        self.assert_recovers("Write timeout", "write failed")
        self.assertEqual(self.logs.count(self.HANG), 1)

    def test_hang_is_logged_once(self):
        """Also if the first attempts after it end with other errors."""
        self.stop_x()
        self.sim.more_flags = mh.FLAG_HANG
        self.clock.after(9, lambda: self.start_x(self.page(2)))
        self.clock.after(15, lambda: self.start_x(self.page(3)))
        self.run_bridge(20)
        self.assert_shown()
        self.assertEqual(self.logs.count(self.HANG), 1)

    def test_answers_stop(self):
        self.clock.after(self.BREAK, lambda: setattr(self.line, "mute", True))
        self.clock.after(self.BREAK + 5, lambda: self.draw(self.page(2)))
        self.clock.after(self.REPAIR, lambda: setattr(self.line, "mute", False))
        self.assert_recovers("no answer", within=6)

    def answer_late(self):
        """The next answer comes 0.48 s later than usual."""
        read = self.sim.read

        def late(n):
            self.sim.read = read
            self.clock.sleep(0.48)
            return read(n)

        self.sim.read = late

    def test_power_dip_over_j1(self):
        """After some ms without power the firmware starts again and then answers the
        request that has waited in its UART: no error, but the picture is gone."""
        self.sim.usb = False

        def dip():
            self.sim.fb[:] = 0
            self.answer_late()

        self.clock.after(self.BREAK, dip)
        self.run_bridge(self.BREAK + 4)
        self.assert_shown()
        self.assert_logged(["late answer over J1"], connections=2)

    def test_late_answer_over_usb(self):
        """There the port would be gone after a restart. It is just a busy Pi."""
        self.clock.after(self.BREAK, self.answer_late)
        self.run_bridge(self.BREAK + 4)
        self.assert_logged([], connections=1)

    def test_garbage_instead_of_answers(self):
        rng = random.Random(2)
        garbage = iter(lambda: rng.randrange(256), None)
        self.clock.after(self.BREAK, lambda: setattr(self.line, "garbage", garbage))
        self.clock.after(self.BREAK + 5, lambda: self.draw(self.page(2)))
        self.clock.after(self.REPAIR, lambda: setattr(self.line, "garbage", None))
        self.assert_recovers("Mel007Error")

    def test_no_picture_arrives(self):
        """PING works, but every picture fails, for two reasons in turn."""
        blit, status = self.sim._blit, itertools.cycle((3, 4))
        repaired = self.clock.now + self.REPAIR
        self.sim._blit = lambda *args: \
            blit(*args) if self.clock.now > repaired else next(status)
        self.run_bridge(self.REPAIR + 3)
        self.assert_shown()
        self.assert_logged(["bad arguments", "overflow"], connections=1)

    def test_each_outage_is_logged(self):
        """Once it works again, the same error is news again."""
        for when in (3, 13):
            self.clock.after(when, self.unplug)
            self.clock.after(when + 5, self.plug)
        self.run_bridge(21)
        self.assert_shown()
        self.assertEqual(sum("could not open port" in line for line in self.logs), 2)

    def test_display_comes_back_in_the_bootloader(self):
        """The bridge starts the firmware; the port goes away once more."""
        def plug():
            self.sim.bootloader = True
            self.plug()

        self.sim.aprom[:3000] = base.UpdateTest.image(3000)
        self.clock.after(self.BREAK, self.unplug)
        self.clock.after(self.REPAIR, plug)
        self.assert_recovers("write failed", "could not open port")
        self.assertEqual(sum("waiting in the bootloader" in line for line in self.logs), 1)

    def test_x_server_gone(self):
        self.clock.after(self.BREAK, self.stop_x)
        self.clock.after(self.REPAIR, lambda: self.start_x(self.page(2)))
        self.assert_recovers("No such file")

    def test_xvfb_restarts(self):
        """Its file is replaced; there is not even an error to wait after."""
        self.clock.after(self.BREAK, lambda: self.start_x(self.page(2)))
        self.clock.after(self.BREAK + 1, self.assert_shown)
        self.assert_recovers()
        self.assertIn("Xvfb restarted, reopening", self.logs)

    def test_xvfb_restarts_in_portrait(self):
        """Only then its size fits the rotation."""
        def portrait():
            self.start_x(np.rot90(self.page(2)).copy())
            self.picture = self.page(2)

        self.clock.after(self.BREAK, portrait)
        self.run_bridge(self.BREAK + 3, "--rotate", "90")
        self.assert_shown()
        self.assertEqual(sum("warning: rotation 90" in line for line in self.logs), 1)

    def test_xvfb_starts_over_in_the_same_file(self):
        """A crash leaves the file. With another size in it the old
        connection would only show a jumble."""
        def portrait():
            picture = np.rot90(self.page(2)).copy()
            base.write_xwd(self.fb_path + "~", picture, 16, (0xF800, 0x07E0, 0x001F))
            with open(self.fb_path + "~", "rb") as new, open(self.fb_path, "r+b") as f:
                f.write(new.read())
            self.x.stop()
            self.x.start()
            self.picture = ms.fit(picture)

        self.clock.after(self.BREAK, portrait)
        self.clock.after(self.BREAK + 1, self.assert_shown)
        self.assert_recovers()

    def test_xvfb_starts_slowly(self):
        """Its file is there before the contents."""
        def unfinished():
            self.stop_x()
            with open(self.fb_path, "wb") as f:
                f.write(bytes(50))

        self.clock.after(self.BREAK, unfinished)
        self.clock.after(self.REPAIR, lambda: self.start_x(self.page(2)))
        self.assert_recovers("shorter than a header")

    def test_x_server_killed(self):
        """kill -9 leaves the file, only the connection for the clicks is
        lost. The next touch notices that."""
        self.clock.after(self.BREAK, self.x.stop)
        self.tap(self.BREAK + 1)
        self.clock.after(self.REPAIR, self.x.start)
        self.clock.after(self.REPAIR, lambda: self.draw(self.page(2)))
        self.tap(self.REPAIR + 3)
        self.assert_recovers("X server: ", "X server :99: ", within=4)
        self.assert_clicks(1)

    def test_unplugged_while_touched(self):
        """The mouse button must not stay pressed for ever."""
        self.tap(self.BREAK - 1, seconds=2)
        self.clock.after(self.BREAK - 0.5, lambda: self.assertTrue(self.x.pressed))
        self.clock.after(self.BREAK, self.unplug)
        self.clock.after(self.BREAK + 0.1, lambda: self.assert_clicks(1))
        self.clock.after(self.REPAIR, self.plug)
        self.assert_recovers("write failed", "could not open port")
        self.assert_clicks(1)

    def test_finger_stays_while_the_bridge_starts_over(self):
        """One touch is one click, also with a break in the middle."""
        self.tap(self.BREAK - 1, seconds=self.REPAIR)
        self.clock.after(self.BREAK, self.unplug)
        self.clock.after(self.REPAIR, self.plug)
        self.clock.after(self.REPAIR + 3, lambda: self.assert_clicks(1))
        self.tap(self.REPAIR + 4)
        self.assert_recovers("write failed", "could not open port", within=5)
        self.assert_clicks(2)

    def test_stopped_while_touched(self):
        self.tap(1, seconds=5)
        self.assertLess(self.run_until_sigterm(2), 0.3)
        self.assert_clicks(1)

    def test_stopped_during_a_large_picture(self):
        """Ends after the piece on its way: 64 KB, or 26 KB over J1."""
        for self.sim.usb, seconds in (True, 1.2), (False, 0.6):
            self.clock.after(1, lambda: self.draw(self.noise(1)))
            self.assertLess(self.run_until_sigterm(1.3), seconds)
            self.assertRegex(self.logs[-1], "^stats .* updates=1 ")
            self.start_x(self.noise(2))         # and during the first one
            self.assertLess(self.run_until_sigterm(0.3), seconds)
            self.start_x(self.page(3))
        self.assertNotIn("retrying", " ".join(self.logs))

    def test_touched_during_a_large_picture(self):
        """Two readings between its pieces are enough for a click."""
        self.clock.after(1, lambda: self.draw(self.noise(1)))
        self.tap(1.5, seconds=4)
        self.clock.after(4.5, lambda: self.assertTrue(self.x.pressed))
        self.clock.after(4.5, lambda: self.assertFalse(
            np.array_equal(self.sim.fb, self.picture)))
        self.run_bridge(7)
        self.assert_shown()
        self.assert_clicks(1)

    def test_stopped_while_the_firmware_does_not_start(self):
        self.sim.aprom[:3000] = base.UpdateTest.image(3000)
        self.sim.bootloader, self.sim.restart_time = True, 1000
        self.assertLess(self.run_until_sigterm(1), 10)

    def test_stopped_while_the_display_is_missing(self):
        self.line.unplug()
        self.assertLess(self.run_until_sigterm(3.5), 0.2)

    def test_stopped_while_the_display_hangs(self):
        self.clock.after(1, lambda: self.draw(self.noise(1)))
        self.clock.after(1.3, lambda: setattr(self.line, "hang", True))
        self.assertLess(self.run_until_sigterm(1.5), mh.WRITE_TIMEOUT)

    def test_xdotool_instead_of_xlib(self):
        """Said once, not at every attempt."""
        self.stop_x()
        self.clock.after(9, lambda: self.start_x(self.page(2)))
        with mock.patch.dict(sys.modules, Xlib=None):
            self.run_bridge(12)
        self.assert_shown()
        self.assertEqual(self.logs.count("python3-xlib missing, using xdotool"), 1)

    def test_one_thread(self):
        """A second one encodes the picture, but not with --one-thread."""
        threads, encode = set(), ms.encode_block

        def recorded(*args, **options):
            threads.add(threading.current_thread().name)
            return encode(*args, **options)

        with mock.patch.object(ms, "encode_block", recorded):
            self.run_bridge(3)
            self.assertEqual(threads, {"mel007-encoder_0"})
            threads.clear()
            self.run_bridge(3, "--one-thread")
            self.assertEqual(threads, {threading.current_thread().name})
        self.assert_shown()

    # ---- statistics and debugging ----

    def test_statistics(self):
        """A line every 6 s if anything happened, and one at the end."""
        self.clock.after(1, lambda: self.draw(self.page(1)))
        self.tap(7)
        self.clock.after(20, lambda: self.draw(self.page(2)))
        self.run_bridge(22, "--stats", "0.1")
        first, second, last = self.statistics()
        self.assertEqual(list(first), [
            "minutes", "updates", "kb", "update_ms", "update_max_ms", "polls", "poll_ms",
            "taps", "errors", "reconnects", "cpu", "rss_mb"])
        self.assertEqual([s["updates"] for s in (first, second, last)], [2, 0, 1])
        self.assertEqual([s["taps"] for s in (first, second, last)], [0, 1, 0])
        self.assertEqual({s["errors"] + s["reconnects"] for s in (first, second, last)}, {0})
        self.assertAlmostEqual(first["minutes"], 0.1, delta=0.01)
        # nothing happened from 12 to 18 s: no line, and this time does not count
        self.assertAlmostEqual(last["minutes"], 4 / 60, delta=0.02)
        self.assertAlmostEqual(first["cpu"], 10, delta=0.1)
        self.assertGreater(first["update_max_ms"], first["update_ms"])
        self.assertEqual((second["update_ms"], second["update_max_ms"]), (0, 0))
        self.assertAlmostEqual(last["update_ms"], 1000 * last["kb"] / 60, delta=5)
        self.assertGreater(second["polls"], 200)
        self.assertAlmostEqual(second["poll_ms"], 0.3, delta=0.1)

    def test_statistics_of_a_broken_connection(self):
        """Its line comes at its end, not with every attempt after it. Each
        error counts once, like in the log."""
        self.clock.after(self.BREAK, self.unplug)
        self.clock.after(self.REPAIR, self.plug)
        self.run_bridge(self.REPAIR + 3)
        first, second = self.statistics()
        self.assertEqual((first["errors"], first["reconnects"]), (1, 0))
        self.assertAlmostEqual(first["minutes"], self.BREAK / 60, delta=0.02)
        self.assertEqual((second["errors"], second["reconnects"]), (1, 1))
        self.assertAlmostEqual(second["minutes"], self.REPAIR / 60, delta=0.02)
        self.assertEqual((first["updates"], second["updates"]), (1, 1))

    def test_no_statistics(self):
        self.run_bridge(10, "--stats", "0")
        self.assertEqual(self.statistics(), [])
        self.logs.clear()
        self.sim._blit = lambda *args: 3            # no picture ever arrives
        self.run_bridge(10, "--stats", "0.05")
        self.assertEqual(self.statistics(), [])

    def test_debug(self):
        def lines():
            return [line for line in self.logs if line.startswith(("update ", "touch "))]

        def draw():
            self.draw(self.page(1))
            changed = self.picture.copy()
            changed[10:20, 30:70] ^= 1
            changed[200:230, 300:400] ^= 1
            self.clock.after(1, lambda: self.draw(changed))

        self.clock.after(1, draw)
        self.tap(3)
        self.run_bridge(4)
        self.assertEqual(lines(), [])
        self.start_x(ms.test_pattern())
        self.clock.after(1, draw)
        self.tap(3)
        self.run_bridge(4, "--debug")
        x, y = ms.Calibration().apply(2000, 2000)
        found = lines()
        self.assertEqual(len(found), 5)
        self.assertRegex(found[0], r"^update 480x320\+0\+0: \d+ bytes in \d+ ms$")
        self.assertRegex(found[2], r"^update 40x10\+30\+10 100x30\+300\+200: \d+ bytes in")
        self.assertEqual(found[3:], ["touch down %d,%d" % (x, y), "touch up %d,%d" % (x, y)])

    def test_anything_at_any_time(self):
        """Faults on top of each other. No matter what happened: once all is
        repaired, the bridge finds back."""
        self.random_faults(seed=1, rounds=5)

    def random_faults(self, seed, rounds):
        rng = random.Random(seed)

        def garbage(on):
            self.line.garbage = iter(lambda: rng.randrange(256), None) if on else None

        def stop_x():
            if os.path.exists(self.fb_path):
                self.stop_x()

        def draw():
            if os.path.exists(self.fb_path):
                self.draw(rng.choice((self.page, self.noise))(rng.randrange(1000)))

        events = [self.unplug, self.plug, self.x.stop, self.x.start, stop_x, draw, draw,
                  lambda: self.start_x(self.page(rng.randrange(1000))),
                  lambda: setattr(self.line, "hang", True),
                  lambda: setattr(self.line, "mute", rng.random() < 0.5),
                  lambda: garbage(rng.random() < 0.5),
                  lambda: setattr(self, "finger", (2000, rng.randrange(1000, 3000))),
                  lambda: setattr(self, "finger", None)]
        for _ in range(rounds):
            for _ in range(20):
                self.clock.after(rng.uniform(0, 30), rng.choice(events))
            for repair in (lambda: setattr(self.line, "mute", False), lambda: garbage(False),
                           self.plug, lambda: self.start_x(self.page(0))):
                self.clock.after(30, repair)
            self.run_bridge(30 + 10)
            self.assert_shown()


if __name__ == "__main__":
    unittest.main()
