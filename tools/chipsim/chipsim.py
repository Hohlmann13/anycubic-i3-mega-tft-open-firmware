#!/usr/bin/env python3
"""Runs the real MEL007 firmware (mel007.bin) in the chip simulator.

    python tools/chipsim/chipsim.py bench [firmware.bin]    speed table

or from Python:

    result = chipsim.run("firmware/build/mel007.bin", [frame, frame])
    result.answers[0].status, result.answers[0].ms, result.picture

The simulator itself is the C# program next to this file. It is built on
first use, with the compiler that every Windows has or with the .NET SDK, and
again whenever its source changes. What it can and cannot tell: README.md.

This file may be distributed under the terms of the GNU GPLv3 license.
"""

import base64
import bisect
import collections
import concurrent.futures
import functools
import hashlib
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import zlib

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
IMAGE = os.path.join(ROOT, "firmware", "build", "mel007.bin")
BUILD = os.path.join(HERE, "build")
if os.name == "nt" and len(BUILD) > 180:    # csc.exe cannot write to paths over 260 characters
    BUILD = os.path.join(tempfile.gettempdir(), "mel007-chipsim")
CSC = os.path.join(os.environ.get("SystemRoot", "C:\\Windows"),
                   "Microsoft.NET", "Framework64", "v4.0.30319", "csc.exe")
MAX_PARALLEL = 4

# The computer at the other end. Times in microseconds: pause between two USB
# packets, delay until it repeats a packet after a NAK, delay until it fetches
# an answer. The Raspberry Pi 3 waits a whole USB frame each time.
MODELS = {
    "pc": {"gap": 2, "nak": 55, "fetch": 20},
    "pi": {"gap": 2, "nak": 1000, "fetch": 1000},
    "uart": {"uart": 1},
}

# Wait states of the chip, see "Timing" in README.md. "calibrated" fits what
# was measured on the display and is the default. The chip cannot be faster
# than "no waits": that is the one for lower limits like the length of a pulse.
TIMINGS = {
    "calibrated": {},
    "no waits": {"flash_wait": 0, "jump_wait": 0, "data_wait": 0,
                 "ram_wait": 0, "gpio_wait": 0, "apb_wait": 0},
    "pessimistic": {"flash_wait": 1, "jump_wait": 1, "data_wait": 2,
                    "ram_wait": 1, "gpio_wait": 1, "apb_wait": 1},
}


class CompilerMissing(RuntimeError):
    """Neither the C# compiler of Windows nor a .NET SDK is here."""


# ---- building the simulator ----

def find_compiler():
    """Path of csc.exe or dotnet, or None."""
    if os.path.exists(CSC):
        return CSC
    dotnet = shutil.which("dotnet")
    if dotnet:
        # the plain runtime has a "dotnet" too, but it cannot compile
        sdks = subprocess.run([dotnet, "--list-sdks"], capture_output=True, text=True)
        if sdks.stdout.strip():
            return dotnet
    return None


def sources():
    return sorted(name for name in os.listdir(HERE) if name.endswith((".cs", ".csproj")))


@functools.lru_cache(maxsize=None)
def program():
    """Command line of the simulator; builds it if its source has changed."""
    compiler = find_compiler()
    if not compiler:
        raise CompilerMissing("no C# compiler: neither %s nor a .NET SDK" % CSC)
    digest = hashlib.sha256(compiler.encode())
    for name in sources():
        with open(os.path.join(HERE, name), "rb") as f:
            digest.update(name.encode() + b"\0" + f.read())
    folder = os.path.join(BUILD, digest.hexdigest()[:16])
    if not os.path.isdir(folder):
        build(compiler, folder)
    if compiler == CSC:
        return [os.path.join(folder, "chipsim.exe")]
    return [compiler, os.path.join(folder, "chipsim.dll")]


def build(compiler, folder):
    """Builds in a private folder and moves the result to its place in one
    step: several processes may get here at the same time."""
    os.makedirs(BUILD, exist_ok=True)
    work = tempfile.mkdtemp(prefix="tmp-", dir=BUILD)
    try:
        for name in sources():
            shutil.copy(os.path.join(HERE, name), work)
        out = os.path.join(work, "out")
        os.mkdir(out)
        if compiler == CSC:
            command = [CSC, "/nologo", "/optimize+", "/warn:4", "/warnaserror+",
                       "/out:" + os.path.join(out, "chipsim.exe"), os.path.join(work, "*.cs")]
        else:
            # no helper processes that stay behind and keep our pipes open
            command = [compiler, "build", os.path.join(work, "chipsim.csproj"), "--nologo",
                       "--configuration", "Release", "--output", out,
                       "-nodeReuse:false", "-p:UseSharedCompilation=false"]
        done = subprocess.run(command, capture_output=True, text=True, errors="replace", cwd=work,
                              env=dict(os.environ, DOTNET_CLI_TELEMETRY_OPTOUT="1"))
        if done.returncode:
            raise RuntimeError("the simulator does not compile:\n" + done.stdout + done.stderr)
        move(out, folder)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def move(source, target):
    for _ in range(50):
        try:
            os.rename(source, target)
            return
        except OSError:
            if os.path.isdir(target):       # another process was faster
                return
            time.sleep(0.1)                 # Windows: a virus scanner still looks at it
    raise RuntimeError("cannot move the simulator to " + target)


# ---- what goes in ----

class Request:
    """One transmission of the host. touch = (a, b) holds a finger on the screen
    meanwhile, as raw 12 bit readings of the two layers. The timeout counts
    from the last byte in either direction. Without data it is a pause."""

    def __init__(self, data=b"", touch=None, timeout_ms=400):
        self.data = bytes(data)
        self.touch = touch
        self.timeout_ms = timeout_ms

    def packed(self):
        a, b = self.touch or (0, 0)
        return struct.pack("<iiiid", len(self.data), self.touch is not None, a, b,
                           self.timeout_ms) + self.data


def picture_crc(picture):
    """What Answer.picture_crc has to be when the panel shows this picture."""
    return zlib.crc32(picture.astype("<u2").tobytes())


def bridge_frames(pictures, encoding="pal"):
    """The frames that show the pictures one after the other, made by the
    project's own host code. "pal" and "rle" are what the bridge
    (pi/mel007_screen.py) sends to a firmware with and without BLIT_PAL, which
    is raw pixels where they are shorter; "raw" are whole pictures as BLIT.
    Returns a list for each picture; its items are (frame, picture_crc of
    what the display has to show after it)."""
    if encoding not in ("pal", "rle", "raw"):
        raise ValueError("unknown encoding %r" % encoding)
    for folder in ("tools", "pi"):
        if os.path.join(ROOT, folder) not in sys.path:
            sys.path.insert(0, os.path.join(ROOT, folder))
    import mel007_host
    import mel007_screen
    import mel007_sim

    class Recorder(mel007_sim.Mel007Sim):
        """The Python model of the display answers the bridge."""

        def write(self, data):
            written = super().write(data)
            sent[-1].append((bytes(data), picture_crc(self.fb)))
            return written

    sent = []
    device = mel007_host.Mel007(None, ser=Recorder(pal=True))
    device.pal = encoding == "pal"
    source = mel007_screen.ArraySource(None)
    bridge = mel007_screen.Bridge(device, source)
    for picture in pictures:
        sent.append([])
        if encoding == "raw":
            device.blit(0, 0, mel007_host.WIDTH, mel007_host.HEIGHT,
                        picture.astype("<u2").tobytes())
        else:
            source.picture = picture
            bridge.update()
    return sent


# ---- what comes out ----

class BusTiming:
    """Shortest times on the panel bus in CPU cycles (None: never happened)."""
    FIELDS = ("low", "high", "period", "setup", "hold", "select_setup", "select_hold")
    NEVER = (None,) * len(FIELDS)

    def __init__(self, values=NEVER):
        (self.low, self.high, self.period, self.setup, self.hold,
         self.select_setup, self.select_hold) = values

    def __add__(self, other):
        def shortest(field):
            values = [getattr(self, field), getattr(other, field)]
            return min((v for v in values if v is not None), default=None)
        return BusTiming([shortest(field) for field in self.FIELDS])

    def __repr__(self):
        return "BusTiming(%s)" % ", ".join("%s=%s" % (f, getattr(self, f)) for f in self.FIELDS)


class Answer:
    """What came back for one request."""

    def __init__(self, fields):
        self.ok = fields["ok"]                      # a whole answer frame arrived
        self.start_ms = fields["start"] / 1000      # since power-on
        self.sent_ms = (fields["sent"] - fields["start"]) / 1000    # last byte sent
        self.ms = (fields["done"] - fields["start"]) / 1000         # last byte received
        self.raw = bytes.fromhex(fields["data"])    # everything that arrived
        self.picture_crc = fields["picture"]        # of the panel after the answer
        self.bad_windows = fields["bad_windows"]    # how many, see Result
        self.commands = BusTiming(fields["bus"]["commands"])
        self.pixels = BusTiming(fields["bus"]["pixels"])
        # 5A command status length (2) payload crc
        frame = self.raw[self.raw.index(b"\x5a"):] if self.ok else b""
        self.command = frame[1] if frame else None
        self.status = frame[2] if frame else None
        self.payload = frame[5:5 + (frame[3] | frame[4] << 8)] if frame else b""


# When it starts (ms since power-on), its length, its frequency, and the part of
# the time in which the pin is high
Tone = collections.namedtuple("Tone", "start_ms ms hz duty")


def tones_in(edges):
    """The tones in the edges on the buzzer pin (ms). The first edge switches the
    buzzer off, then each tone is a row of pulses that take about half of the
    time. It ends with a pulse that is cut short, or where the next one comes
    much later or earlier or is much longer: at a pause, or because another
    tone replaces it. In that case one pulse may be counted to the wrong one of
    the two, and if they are less than a fifth apart, they are taken for one."""
    rows, high = [], 0                  # high: length of the first pulse of the row, 0: it is over
    for up, down in zip(edges[1::2], edges[2::2]):
        if high and 1 / 1.5 < (up - rows[-1][-1][0]) / (2 * high) < 1.5 and down - up < 1.5 * high:
            rows[-1].append((up, down))
            if down - up < high / 1.5:
                high = 0
        else:
            rows.append([(up, down)])
            high = down - up
    return [tone_of(row) for row in rows]


def tone_of(row):
    start, last = row[0][0], row[-1]
    if len(row) > 1:                    # the last pulse may be cut short
        period = (last[0] - start) / (len(row) - 1)
        high = sum(down - up for up, down in row[:-1]) / (len(row) - 1)
    else:
        high = last[1] - start
        period = 2 * high
    # the low part of one period is before the first pulse or after the last one
    return Tone(start, last[1] - start + period - high, 1000 / period, high / period)


# The registers of a port: GPIOx_PMD, _OFFD, _DOUT, _DMASK and GPx_MFP
Port = collections.namedtuple("Port", "mode input_off output mask function")


# The chip started again: when (ms since the beginning), because of whom ("firmware"
# or "watchdog", in live.py also "power"), from where ("APROM", or "LDROM", which
# ends the run if there is no bootloader), and whether the watchdog was still
# counting at that moment
Reset = collections.namedtuple("Reset", "ms by to watchdog_on")


# The bootloader has erased a page ("erase") or written a word ("write"): when it
# began (ms since the beginning), and where
FlashChange = collections.namedtuple("FlashChange", "ms what address")


class Result:
    def __init__(self, fields):
        self.error = fields["error"]                # why the run ended early, or None
        self.resets = [Reset(reset[0] / 1000, *reset[1:]) for reset in fields["resets"]]
        self.faults = fields["faults"]              # HardFaults, with the option hard_fault=1
        self.watchdog_on = fields["watchdog_on"]    # at the end
        self.ms = fields["time"] / 1000             # simulated time
        self.pc = fields["pc"]
        self.stack_low = fields["stack_low"]        # lowest stack pointer
        # Longest time without interrupts, in CPU cycles: in a handler or
        # because the main program has turned them off.
        self.blocked = fields["blocked"]
        self.answers = [Answer(a) for a in fields["answers"]]
        self.start_commands = BusTiming(fields["start_bus"]["commands"])
        self.start_pixels = BusTiming(fields["start_bus"]["pixels"])
        self.violations = fields["violations"]      # what the panel bus must not do: the
        self.violation_count = fields["violation_count"]    # first ones as text, and all
        self.bad_windows = fields["bad_windows"]    # windows that do not lie on the panel:
        self.bad_window_count = fields["bad_window_count"]  # the first ones as text, and all
        self.ignored_writes = fields["ignored_writes"]      # to write-protected registers
        self.risky_writes = fields["risky_writes"]  # the same if an interrupt had come
        # how the pins are set up at the end: {"A": Port, ... "E": Port}
        self.ports = {name: Port(*registers) for name, registers in zip("ABCDE", fields["ports"])}
        self.panel_on = fields["panel_on"]
        self.panel_format = fields["panel_format"]
        self.panel_madctl = fields["panel_madctl"]
        self.pixels = fields["pixels"]
        self.pixels_outside = fields["pixels_outside"]      # beyond 480x320
        self.buzzer_start = fields["buzzer_start"]  # level of PA12 before the first edge
        self.buzzer_edges = np.array(fields["buzzer_edges"]) / 1000     # ms
        self.buzzer_on = self.buzzer_start == (len(self.buzzer_edges) % 2 == 0)     # at the end
        edges = self.buzzer_edges.tolist()      # without power the pin was low at first
        self.tones = tones_in(edges if self.buzzer_start else [0.0] + edges)    # their sound
        self.packets = fields["packets"]
        self.naks = fields["naks"]
        self.uart_overruns = fields["uart_overruns"]
        # USB control transfers in hex: (request, reply or "STALL") in the order
        # they came, and the last reply to each request
        self.transfers = [tuple(line.split(" ", 1)) for line in fields["control"]]
        self.control = dict(self.transfers)
        self.profile = fields.get("profile")
        self.flash_changes = [FlashChange(change[0] / 1000, *change[1:])
                              for change in fields["flash_changes"]]
        self.aprom = base64.b64decode(fields["aprom"])      # the firmware's flash, 32 KB
        self.sram = base64.b64decode(fields["sram"])
        self.picture = np.frombuffer(base64.b64decode(fields["picture"]),
                                     dtype="<u2").reshape(320, 480)

    @property
    def reset_to(self):
        """Where the last reset led, None without one."""
        return self.resets[-1].to if self.resets else None

    @property
    def total_ms(self):
        """From the start of the first request to the last answer."""
        last = self.answers[-1]
        return last.start_ms + last.ms - self.answers[0].start_ms


def content(image):
    """The image itself from its path, or as it is."""
    if isinstance(image, (bytes, bytearray)):
        return image
    with open(image, "rb") as f:
        return f.read()


def command_line(model, timing, options):
    settings = {**MODELS[model], **TIMINGS[timing], **options}
    return program() + ["%s=%s" % item for item in settings.items()]


def packed_images(*images):
    return b"".join(struct.pack("<i", len(image)) + image for image in images)


def run(image, requests, model="pc", timing="calibrated", bootloader=b"", **options):
    """Starts the display, sends the requests (frames as bytes, or Request
    objects) and returns a Result. image, the firmware, and bootloader are
    paths or the content itself; options are those of the class Options in
    ChipSim.cs."""
    path = None if isinstance(image, (bytes, bytearray)) else os.fspath(image)
    requests = [r if isinstance(r, Request) else Request(r) for r in requests]
    data = [packed_images(content(image), content(bootloader)), struct.pack("<i", len(requests))]
    data += [r.packed() for r in requests]
    done = subprocess.run(command_line(model, timing, options),
                          input=b"".join(data), capture_output=True)
    if done.returncode or not done.stdout:
        raise RuntimeError("the simulator failed with exit code %d: %s"
                           % (done.returncode, done.stderr.decode(errors="replace")))
    result = Result(json.loads(done.stdout))
    if result.error and path:
        elf = os.path.splitext(path)[0] + ".elf"
        if os.path.exists(elf):
            result.error += " in " + Elf(elf).function_at(result.pc)
    return result


def run_all(jobs):
    """Runs several simulations next to each other: {name: (arguments, options)}
    for run() -> {name: Result}."""
    program()                               # build once, before the threads start
    with concurrent.futures.ThreadPoolExecutor(MAX_PARALLEL) as pool:
        futures = {name: pool.submit(run, *arguments, **options)
                   for name, (arguments, options) in jobs.items()}
        return {name: future.result() for name, future in futures.items()}


# ---- the ELF file next to an image ----

class Elf:
    """Just enough of a 32 bit little endian ELF file: symbols and sections."""

    def __init__(self, path):
        with open(path, "rb") as f:
            self.data = f.read()
        if self.data[:6] != b"\x7fELF\x01\x01":
            raise ValueError("%s is not a 32 bit little endian ELF file" % path)
        offset, = struct.unpack_from("<I", self.data, 0x20)
        size, count, names = struct.unpack_from("<3H", self.data, 0x2E)
        headers = [struct.unpack_from("<10I", self.data, offset + i * size) for i in range(count)]
        self.sections = {self._string(headers[names], h[0]): h for h in headers}
        self.symbols = {}               # name -> address
        self.functions = []             # (address, name), sorted
        start, length = self.sections[".symtab"][4:6]
        for at in range(start, start + length, 16):
            name, value, _, info, _, _ = struct.unpack_from("<IIIBBH", self.data, at)
            name = self._string(self.sections[".strtab"], name)
            self.symbols[name] = value
            if info & 15 == 2:
                self.functions.append((value & ~1, name))
        self.functions.sort()

    def _string(self, table, offset):
        start = table[4] + offset
        return self.data[start:self.data.index(b"\0", start)].decode()

    def section(self, name):
        """Content of a section, empty if there is none of this name."""
        if name not in self.sections:
            return b""
        start, length = self.sections[name][4:6]
        return self.data[start:start + length]

    def function_at(self, address):
        index = bisect.bisect_right(self.functions, (address, "\uffff")) - 1
        return self.functions[index][1] if index >= 0 else "?"


def profile(result, elf, top=15):
    """Cycles per function of a run with the option profile=1, largest first."""
    cycles = {}
    for index, count in enumerate(result.profile):
        if count:
            name = elf.function_at(2 * index)
            cycles[name] = cycles.get(name, 0) + count
    return sorted(cycles.items(), key=lambda item: -item[1])[:top]


# ---- benchmark ----

def knows_blit_pal(image):
    """Asks the firmware, as the bridge does; it came with 0.3.3."""
    import mel007_host

    body = bytes([mel007_host.CMD_PING, 0, 0])
    result = run(image, [bytes([mel007_host.SYNC_HOST]) + body + bytes([mel007_host.crc8(body)])])
    if result.error or result.answers[0].status != 0:
        raise SystemExit("PING: %s" % (result.error or "no answer"))
    return bool(result.answers[0].payload[-1] & mel007_host.FLAG_PAL)


def bench(image):
    """Prints how long some pictures take, as a Markdown table."""
    sys.path.insert(0, os.path.join(ROOT, "tools"))
    import mel007_testpics as testpics

    page = testpics.page(0)
    best = "pal" if knows_blit_pal(image) else "rle"
    rows = [
        ("noise, raw", bridge_frames([testpics.noise(1)], "raw")[0]),
        ("page, BLIT_PAL", bridge_frames([page])[0] if best == "pal" else []),
        ("page, BLIT_RLE", bridge_frames([page], "rle")[0]),
        ("label 100x30", bridge_frames([page, testpics.label_change(page)], best)[1]),
    ]
    results = run_all({(title, model): ((image, [frame for frame, _ in frames], model), {})
                       for title, frames in rows if frames for model in MODELS})

    print("Simulated with tools/chipsim, not measured on a display.\n")
    print("| Picture | Bytes | USB, PC | USB, Pi 3 | UART |")
    print("|---|---:|---:|---:|---:|")
    for title, frames in rows:
        if not frames:
            print("| %s | the firmware does not know it | | | |" % title)
            continue
        size = sum(len(frame) for frame, _ in frames)
        cells = []
        for model in MODELS:
            result = results[title, model]
            if result.error or any(a.status != 0 for a in result.answers):
                raise SystemExit("%s, %s: %s" % (title, model, result.error or "not accepted"))
            cells.append("%.1f ms, %.0f KB/s" % (result.total_ms, size / result.total_ms))
        print("| %s | %d | %s |" % (title, size, " | ".join(cells)))


def main():
    if len(sys.argv) not in (2, 3) or sys.argv[1] != "bench":
        raise SystemExit(__doc__.strip())
    try:
        bench(sys.argv[2] if len(sys.argv) == 3 else IMAGE)
    except (CompilerMissing, FileNotFoundError) as error:
        raise SystemExit("chipsim: %s" % error) from None


if __name__ == "__main__":
    main()
