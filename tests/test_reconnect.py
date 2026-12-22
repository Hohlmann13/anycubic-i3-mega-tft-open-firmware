# What happens when the display hangs, restarts or gets unplugged: offline
# tests with a simulated serial port and a simulated clock, so nothing here
# waits for real. No hardware, no X server.
#
#   python -m unittest discover -s tests -v
import importlib.util
import itertools
import os
import random
import subprocess
import sys
import types
import unittest
from unittest import mock

import serial

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _d in ("tools", "pi", "tests"):
    sys.path.insert(0, os.path.join(ROOT, _d))

import mel007_host as mh        # noqa: E402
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
        self.wrong_by = 0               # wall clock, until the network sets it

    def time(self):
        return self.now + self.wrong_by

    def set_right(self):
        self.wrong_by = 1e8

    def after(self, seconds, what):
        self.events.append((self.now + seconds, len(self.events), what))
        self.events.sort(key=lambda e: e[:2])

    def sleep(self, seconds):
        end = self.now + seconds
        while self.events and self.events[0][0] <= end:
            when, _, what = self.events.pop(0)
            self.now = max(self.now, when)
            what()
        self.now = end


class UsbDisplay(Mel007Sim):
    """On USB the port goes away while the display restarts."""

    line = None
    restart_delay, restart_time = 0.01, 0.5

    def _firmware(self, cmd, p):
        super()._firmware(cmd, p)
        if self.bootloader:             # command BOOTLOADER
            self._restart()

    def _boot(self, cmd, p):
        super()._boot(cmd, p)
        if not self.bootloader:         # command RUN
            self._restart()

    def _restart(self):
        """What runs now goes on for a moment after its answer."""
        self.bootloader, following = not self.bootloader, self.bootloader

        def restarted():
            self.bootloader = following
            self.inbuf.clear()
            self.line.plug()

        self.line.clock.after(self.restart_delay, self.line.unplug)
        self.line.clock.after(self.restart_delay + self.restart_time, restarted)


class Line:
    """The cable, the driver in the kernel and the display behind it."""

    RATE = 60000.0              # bytes per second, as measured over J1

    def __init__(self, clock, sim):
        self.clock, self.sim, sim.line = clock, sim, self
        self.ports = []                 # every serial.Serial() so far
        self.device = None              # a new object each time it is plugged in
        self.number = None              # N in /dev/ttyACMN
        self.hang = False               # takes no data, sends none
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
            self.clock.sleep(self.garbage_pause)
            return bytes([next(self.garbage)])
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
            with mock.patch.object(ms, "log"):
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


if __name__ == "__main__":
    unittest.main()
