"""The simulated display at a serial port, for programs that talk to it.

    with live.Display("mel007.bin", "boot_usb.bin", cbs=0) as display:
        with mock.patch.object(mel007_host, "time", display):
            display.power(True)
            display.sleep(1)
            device = mel007_host.Mel007(None, ser=display.serial(open=True))
            print(device.ping())

The simulator runs as a child process and has its own time: it only moves on
while the program waits, sends or receives, so waiting for a minute costs a
moment. The display takes the place of the module time for that. What it can
and cannot tell: README.md.

This file may be distributed under the terms of the GNU GPLv3 license.
"""

import json
import subprocess
import time as real_time

import serial

import chipsim

J1_BAUD = 1000000


class SimulationError(Exception):
    """The simulation has ended: the chip would not do this, or the model does
    not know it. No error that a program for the real display would expect."""


class Display:
    """The display with its flash, its power supply and its cable. It is off at
    first. image (firmware) and bootloader are paths or the content itself,
    model, timing and options those of chipsim.run()."""

    def __init__(self, image, bootloader=b"", model="pc", timing="calibrated", **options):
        self.now = 0.0                  # seconds
        self.over_j1 = model == "uart"
        options = {"live": 1, "hard_fault": 1, **options}
        images = chipsim.packed_images(chipsim.content(image), chipsim.content(bootloader))
        self.process = subprocess.Popen(chipsim.command_line(model, timing, options),
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        try:
            self._send(images)
        except SimulationError:
            self.end()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.end()

    def end(self):
        """Ends the simulator, also one that has crashed."""
        try:
            self.process.stdin.close()
        except OSError:
            pass
        self.process.stdout.close()
        self.process.wait()

    def _send(self, data):
        """A broken pipe is no error of the port: programs would expect that one."""
        try:
            self.process.stdin.write(data)
            self.process.stdin.flush()
        except OSError:
            raise SimulationError("the simulator has crashed") from None

    def ask(self, *words):
        """Sends a command (see Live.cs) and returns the answer."""
        self._send(" ".join(map(str, words)).encode() + b"\n")
        line = self.process.stdout.readline()
        if not line.endswith(b"\n"):
            raise SimulationError("the simulator has crashed")
        answer = json.loads(line)
        if answer["error"]:
            raise SimulationError(answer["error"])
        if "ms" in answer:
            self.now = answer["ms"] / 1000
        return answer

    # ---- what a person does ----

    def power(self, on, after=0.0):
        """Now, or so many seconds later: that may be in the middle of what the
        program does next."""
        self.ask("power", int(on), 1000 * after)

    def touch(self, position=None):
        """Holds a finger there, as raw 12 bit readings of the two layers, or
        takes it off."""
        self.ask("touch", int(position is not None), *(position or (0, 0)))

    def set(self, **options):
        """Changes options of the class Options in ChipSim.cs. It works for those
        that are looked up all the time, not only at the beginning."""
        for item in options.items():
            self.ask("set", "%s=%s" % item)

    def state(self):
        """What happened so far and what the display shows, as a Result."""
        return chipsim.Result(self.ask("state"))

    # ---- instead of the module time ----

    def monotonic(self):
        return self.now

    def time(self):
        return 1.7e9 + self.now

    def sleep(self, seconds):
        self.ask("run", 1000 * seconds)

    process_time = staticmethod(real_time.process_time)
    strftime = staticmethod(real_time.strftime)

    # ---- instead of serial.Serial ----

    def serial(self, open=False):
        port = Serial(self)
        if open:
            port.open()
        return port


class Serial:
    """The port of the display as pyserial has it, as far as Mel007 uses it."""

    def __init__(self, display):
        self.display = display
        self.port = self.baudrate = self.exclusive = None
        self.write_timeout = 5.0        # not None as in pyserial, which waits for ever
        self.dtr = self.rts = True
        self.is_open = False
        self.lost = False               # the display behind it is gone
        self._timeout = 3.0

    def _ask(self, *words):
        if not self.is_open:
            raise serial.PortNotOpenError()
        answer = self.display.ask(*words)
        self.lost = answer["lost"]
        return answer

    def _check(self):
        """Something that fails if the display is gone. Takes no time."""
        if self._ask("run", 0)["lost"]:
            raise serial.SerialException("the display is gone")

    @property
    def timeout(self):
        return self._timeout

    @timeout.setter
    def timeout(self, seconds):
        self._timeout = seconds
        if self.is_open:
            self._check()

    def open(self):
        if self.is_open:
            raise serial.SerialException("Port is already open.")
        if self.display.over_j1 and self.baudrate not in (None, J1_BAUD):
            raise AssertionError("the display does not understand %s baud" % self.baudrate)
        if not self.display.ask("open")["ok"]:
            raise serial.SerialException(2, "could not open port %s" % self.port)
        self.is_open = True

    def close(self):
        if self.is_open:
            self.is_open = False
            self.display.ask("close")

    def write(self, data):
        """Ends when the display has taken everything."""
        if self.write_timeout is None:
            raise AssertionError("write() could wait for ever")
        answer = self._ask("write", 1000 * self.write_timeout, bytes(data).hex())
        if answer["lost"]:
            raise serial.SerialException("write failed: the display is gone")
        if not answer["ok"]:
            raise serial.SerialTimeoutException("Write timeout")
        return len(data)

    def read(self, size=1):
        if self._timeout is None:
            raise AssertionError("read() could wait for ever")
        answer = self._ask("read", 1000 * self._timeout, size)
        data = bytes.fromhex(answer["data"])
        if answer["lost"] and len(data) < size:
            raise serial.SerialException("read failed: the display is gone")
        return data

    @property
    def in_waiting(self):
        self._check()
        return self._ask("run", 0)["waiting"]

    def reset_input_buffer(self):
        self._check()
        self._ask("flush", 1, 0)

    def reset_output_buffer(self):
        self._check()
        self._ask("flush", 0, 1)
