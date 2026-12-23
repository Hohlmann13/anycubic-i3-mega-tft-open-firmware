#!/usr/bin/env python3
# Screen bridge for the MEL007 display with its own firmware
# (docs/protocol.md): makes the old i3 Mega display the screen of a
# KlipperScreen that runs on the Pi.
#
# KlipperScreen runs in a virtual X server (Xvfb, 480x320 or 320x480) that
# keeps its framebuffer in a file (Xvfb -fbdir). This service compares that
# picture with what the display shows, sends only the changed areas
# (BLIT_PAL or BLIT_RLE, or BLIT where that is not longer) and turns touches
# into mouse clicks. If anything fails, it starts over until it works again.
# It also plays the tones that Klipper asks for (mel007_moonraker.py).
#
#   python3 mel007_screen.py run --port /dev/mel007
#   python3 mel007_screen.py calibrate --port /dev/mel007
#   python3 mel007_screen.py pattern --port /dev/mel007   (no X needed)
#   python3 mel007_screen.py bench --port /dev/mel007     (no X needed)
#
# Needs python3-numpy, python3-serial and python3-xlib (or xdotool).
#
# This file may be distributed under the terms of the GNU GPLv3 license.
import argparse
import collections
import concurrent.futures
import contextlib
import functools
import json
import mmap
import os
import signal
import struct
import subprocess
import sys
import time

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
for _d in (HERE, os.path.join(HERE, "..", "tools")):
    if os.path.exists(os.path.join(_d, "mel007_host.py")):
        sys.path.insert(0, _d)
        break
import mel007_host as mh  # noqa: E402
import mel007_moonraker as mm  # noqa: E402

# what a request to the display can raise
PORT_ERRORS = (mh.Mel007Error,) + mh.PORT_ERRORS

WIDTH, HEIGHT = mh.WIDTH, mh.HEIGHT
LATE = 0.3          # seconds for a touch reading: usually some ms, a start takes 0.5 s
DEFAULT_CALIBRATION = os.path.expanduser("~/.config/mel007/calibration.json")


def log(msg):
    # All at once: the thread for Moonraker writes lines, too
    print("%s %s\n" % (time.strftime("%H:%M:%S"), msg), end="", flush=True)


# ---- framebuffer of Xvfb (-fbdir): an XWD file, header big endian ----

XWD_HEADER = struct.Struct(">25I")


def _channel(px, mask):
    """Extracts one colour channel under mask and scales it to 0..255."""
    shift = (mask & -mask).bit_length() - 1
    bits = bin(mask).count("1")
    v = (px & mask) >> shift
    if bits == 8:
        return v
    top = (1 << bits) - 1
    return (v * 255 + top // 2) // top


def to_rgb565(r, g, b):
    return (((r >> 3) << 11) | ((g >> 2) << 5) | (b >> 3)).astype(np.uint16)


class XwdFramebuffer:
    """Live picture of an Xvfb screen started with -fbdir DIR."""

    def __init__(self, path):
        self.path = path
        self.f, self.mm = open(path, "rb"), None
        try:
            self.mm = mmap.mmap(self.f.fileno(), 0, access=mmap.ACCESS_READ)
            self._read_header()
        except BaseException:
            self.close()
            raise

    def _layout(self):
        """What the header says about the picture. The rest of it can change
        while Xvfb runs (when a program installs its colormap)."""
        h = XWD_HEADER.unpack_from(self.mm, 0)
        header_size, version, fmt, _depth, width, height = h[:6]
        byte_order, bpp, stride = h[7], h[11], h[12]
        masks, ncolors = h[14:17], h[19]
        return header_size, version, fmt, width, height, byte_order, bpp, stride, masks, ncolors

    def _read_header(self):
        path = self.path
        if len(self.mm) < XWD_HEADER.size:
            raise ValueError("%s is shorter than a header" % path)
        self.layout = self._layout()
        (header_size, version, fmt, width, height, byte_order, bpp, stride,
         (rmask, gmask, bmask), ncolors) = self.layout
        if version != 7 or fmt != 2:
            raise ValueError("%s is not an XWD ZPixmap file" % path)
        if bpp not in (16, 32):
            raise ValueError("%d bits per pixel not supported" % bpp)
        self.width, self.height, self.bpp, self.stride = width, height, bpp, stride
        self.offset = header_size + 12 * ncolors
        if self.offset + stride * height > len(self.mm):
            raise ValueError("%s is shorter than its header says" % path)
        self.little = byte_order == 0
        if not (rmask and gmask and bmask):
            rmask, gmask, bmask = ((0xF800, 0x07E0, 0x001F) if bpp == 16
                                   else (0xFF0000, 0x00FF00, 0x0000FF))
        self.masks = (rmask, gmask, bmask)
        self.inode = os.fstat(self.f.fileno()).st_ino

    def close(self):
        """Never raises."""
        try:
            if self.mm is not None:
                self.mm.close()
        except BufferError:     # an exception on its way still holds a view
            pass
        self.f.close()

    def replaced(self):
        """True if Xvfb was restarted and wrote a new file, or (after a
        crash) another kind of picture into the old one."""
        try:
            return (os.stat(self.path).st_ino != self.inode
                    or self._layout() != self.layout)
        except OSError:
            return True

    def frame(self):
        """The current picture as RGB565, uint16 array (height, width)."""
        raw = np.frombuffer(self.mm, np.uint8, self.stride * self.height,
                            self.offset).reshape(self.height, self.stride)
        size = 2 if self.bpp == 16 else 4
        order = "<" if self.little else ">"
        px = raw[:, :self.width * size].copy().view(order + ("u2" if size == 2 else "u4"))
        if size == 2 and self.masks == (0xF800, 0x07E0, 0x001F):
            return px.astype(np.uint16)
        px = px.astype(np.uint32)
        r, g, b = (_channel(px, m) for m in self.masks)
        return to_rgb565(r, g, b)


ROTATIONS = (0, 90, 180, 270)


def rotate_frame(frame, rotate):
    """The X picture as the panel shows it: turned by rotate degrees
    clockwise. With 90 or 270 the X screen is portrait (320x480)."""
    return np.rot90(frame, -(rotate // 90)) if rotate else frame


def rotate_point(rotate, x, y):
    """A panel position (480x320) as position on the X screen, the inverse
    of rotate_frame()."""
    if rotate == 90:
        return y, WIDTH - 1 - x
    if rotate == 180:
        return WIDTH - 1 - x, HEIGHT - 1 - y
    if rotate == 270:
        return HEIGHT - 1 - y, x
    return x, y


def x_size(rotate):
    """(width, height) the X screen needs for a rotation."""
    return (HEIGHT, WIDTH) if rotate in (90, 270) else (WIDTH, HEIGHT)


def fit(frame):
    """Crops or pads a picture to 480x320."""
    if frame.shape == (HEIGHT, WIDTH):
        return frame
    out = np.zeros((HEIGHT, WIDTH), np.uint16)
    h, w = min(HEIGHT, frame.shape[0]), min(WIDTH, frame.shape[1])
    out[:h, :w] = frame[:h, :w]
    return out


# ---- what to send ----

def dirty_rects(shown, cur, band=16):
    """Rectangles (x, y, w, h) that cover every pixel where cur differs from
    shown. Works in horizontal bands and merges neighbours that stay
    compact."""
    if shown is None or shown.shape != cur.shape:
        return [(0, 0, cur.shape[1], cur.shape[0])]
    diff = shown != cur
    changed_rows = diff.any(axis=1)
    rects = []
    for y0 in range(0, cur.shape[0], band):
        if not changed_rows[y0:y0 + band].any():
            continue
        sub = diff[y0:y0 + band]
        cols = np.flatnonzero(sub.any(axis=0))
        rows = np.flatnonzero(sub.any(axis=1))
        rects.append((int(cols[0]), y0 + int(rows[0]),
                      int(cols[-1] - cols[0] + 1), int(rows[-1] - rows[0] + 1)))
    merged = []
    for r in rects:
        if merged:
            x, y, w, h = merged[-1]
            if r[1] - (y + h) <= band:
                x0, x1 = min(x, r[0]), max(x + w, r[0] + r[2])
                y1 = r[1] + r[3]
                area = (x1 - x0) * (y1 - y)
                if area <= 1.25 * (w * h + r[2] * r[3]) + 4096:
                    merged[-1] = (x0, y, x1 - x0, y1 - y)
                    continue
        merged.append(r)
    return merged


def split_runs(pixels, longest):
    """Colours and lengths of the runs of equal pixels in a 1-D array, which
    must not be empty. Runs that are longer than longest are divided."""
    starts = np.concatenate(([0], np.flatnonzero(pixels[1:] != pixels[:-1]) + 1))
    lengths = np.diff(starts, append=len(pixels))
    colors = pixels[starts]
    if lengths.max() > longest:
        pieces = (lengths + longest - 1) // longest
        colors = np.repeat(colors, pieces)
        divided = np.full(len(colors), longest, np.int64)
        divided[np.cumsum(pieces) - 1] = lengths - longest * (pieces - 1)
        lengths = divided
    return colors, lengths


RUN = np.dtype([("n", "u1"), ("c", "<u2")])        # packed, 3 bytes


def rle_encode(pixels):
    """Runs (count - 1, colour) with count 1..256 for a 1-D uint16 array."""
    if len(pixels) == 0:
        return b""
    colors, lengths = split_runs(pixels, 256)
    out = np.empty(len(colors), RUN)
    out["n"] = lengths - 1
    out["c"] = colors
    return out.tobytes()


PAL_SIZE = 128            # palette entries in BLIT_PAL
PAL_MAX_REPEAT = 8192     # longest repeat code
# Up to this many runs (a page has about 2500 in 64 KB) it is faster to sort
# them than to go through tables with an entry for each of the 65536 colours.
PAL_SORT = 4000


def palette(colors):
    """The PAL_SIZE most frequent colours, the smaller one first where two are
    equally frequent, and for each item of colors its index there or -1."""
    if len(colors) <= PAL_SORT:
        used, place, counts = np.unique(colors, return_inverse=True, return_counts=True)
    else:
        counts = np.bincount(colors)
        used = np.flatnonzero(counts)
        counts = counts[used]
        table = np.empty(0x10000, np.int32)
        table[used] = np.arange(len(used))
        place = table[colors]
    first = np.argsort(-counts, kind="stable")[:PAL_SIZE]
    index = np.full(len(used), -1, np.int16)
    index[first] = np.arange(len(first))
    return used[first], index[place]


def pal_encode(pixels):
    """BLIT_PAL payload after the rectangle for a 1-D uint16 array: the
    PAL_SIZE colours that start the most runs as palette, each run as its
    first pixel (1 byte from the palette, else 3 bytes) plus a repeat code
    for the rest (1 byte up to 64, else 2 bytes)."""
    if len(pixels) == 0:
        return b"\x00"
    colors, lengths = split_runs(pixels, 1 + PAL_MAX_REPEAT)
    pal, index = palette(colors)
    repeat = lengths - 1
    # all bytes a run can need, a row for each run, and which of them it needs
    data = np.empty((len(colors), 5), np.uint8)
    needed = np.empty(data.shape, bool)
    data[:, 0] = index & 0xFF           # 0xFF (from -1): the colour follows
    data[:, 1] = colors & 0xFF
    data[:, 2] = colors >> 8
    data[:, 3] = np.where(repeat <= 64, 0x80 | (repeat - 1) & 0x3F, 0xC0 | (repeat - 1) >> 8)
    data[:, 4] = (repeat - 1) & 0xFF
    needed[:, 0] = True
    needed[:, 1] = needed[:, 2] = index < 0
    needed[:, 3] = repeat > 0
    needed[:, 4] = repeat > 64
    return (bytes([len(pal)]) + pal.astype("<u2").tobytes()
            + data[needed].tobytes())


# The most pixels in one protocol frame: as BLIT each of them takes two bytes.
FRAME_PIXELS = (mh.MAX_PAYLOAD - 8) // 2
# Over J1 nothing stops the bridge while the display draws, and the receive
# buffer there holds 1 KB. A large area of one colour takes a few bytes, but so
# much time that the buffer overflows. The rest of the frame is lost then, and
# again whenever it is repeated. In the chip simulator frames of 14,000 pixels
# always get through, whatever is in them and even with pessimistic timing.
J1_PIXELS = 13000
# Without its crystal the display is slower than the line. Then the whole frame
# has to fit into the buffer.
J1_PIXELS_NO_CRYSTAL = 480


def frame_pixels(dev):
    """The most pixels that one frame may have for this display."""
    if getattr(dev, "usb", True):
        return FRAME_PIXELS
    return J1_PIXELS if dev.flags & mh.FLAG_XTAL else J1_PIXELS_NO_CRYSTAL


def split_rect(x, y, w, h, pixels=FRAME_PIXELS):
    """The rectangle as blocks of rows that have at most so many pixels."""
    rows = max(1, pixels // w)
    return [(x, y0, w, min(rows, y + h - y0)) for y0 in range(y, y + h, rows)]


def encode_block(frame, block, use_pal):
    """Command and payload that show a block of the frame, in the shortest
    encoding the display knows (BLIT_PAL needs firmware 0.3.3)."""
    x, y, w, h = block
    flat = np.ascontiguousarray(frame[y:y + h, x:x + w]).reshape(-1)
    # BLIT_PAL beats BLIT_RLE on all but contrived pictures
    cmd, data = ((mh.CMD_BLIT_PAL, pal_encode(flat)) if use_pal
                 else (mh.CMD_BLIT_RLE, rle_encode(flat)))
    if len(data) >= 2 * flat.size:
        cmd, data = mh.CMD_BLIT, flat.astype("<u2").tobytes()
    return cmd, struct.pack("<4H", *block) + data


def send_rect(dev, frame, x, y, w, h):
    return send_rects(dev, frame, [(x, y, w, h)])


def send_rects(dev, frame, rects, between=None, worker=None):
    """Sends rectangles of frame block by block, calls between() after each
    block and returns the bytes sent. A worker (an executor with one thread)
    encodes the next blocks while one is on its way. An error in it comes
    out here, when it is the turn of its block."""
    encode = functools.partial(encode_block, frame, use_pal=getattr(dev, "pal", False))
    pixels = frame_pixels(dev)
    blocks = [block for rect in rects for block in split_rect(*rect, pixels)]
    # for a single block the way to the other thread and back is a waste
    encoded = worker.map(encode, blocks) if worker and len(blocks) > 1 else map(encode, blocks)
    sent = 0
    for cmd, payload in encoded:
        dev.request(cmd, payload)
        sent += len(payload)
        if between:
            between()
    return sent


# ---- touch ----

class Calibration:
    """Maps raw touch readings (a, b) to screen pixels with an affine
    transform: [x, y] = M @ [a, b, 1]. Covers swapped and mirrored axes."""

    def __init__(self, matrix=None):
        if matrix is None:      # measured on one MEL007 board:
            # layer A gives x, layer B gives y mirrored; good to ~10 px
            matrix = [[0.1543, 0.0, -48.4],
                      [0.0, -0.1172, 377.3]]
        self.m = np.array(matrix, dtype=float)

    def apply(self, a, b):
        x, y = self.m @ np.array([a, b, 1.0])
        return (int(round(min(max(x, 0), WIDTH - 1))),
                int(round(min(max(y, 0), HEIGHT - 1))))

    @classmethod
    def solve(cls, raw, screen):
        """Least squares fit from at least 3 point pairs."""
        a = np.array([[ra, rb, 1.0] for ra, rb in raw])
        s = np.array(screen, dtype=float)
        mx = np.linalg.lstsq(a, s[:, 0], rcond=None)[0]
        my = np.linalg.lstsq(a, s[:, 1], rcond=None)[0]
        return cls([mx.tolist(), my.tolist()])

    def errors(self, raw, screen):
        return [float(np.hypot(*(np.array(self.apply(*r)) - np.array(s))))
                for r, s in zip(raw, screen)]

    @classmethod
    def load(cls, path):
        """Returns (calibration, True), or (guess, False) if there is no
        usable file."""
        try:
            with open(path) as f:
                m = np.array(json.load(f)["matrix"], dtype=float)
            if m.shape != (2, 3) or not np.isfinite(m).all():
                raise ValueError("the matrix is not 2 x 3 numbers")
            return cls(m), True
        except FileNotFoundError:
            pass
        except Exception as e:          # it can contain anything
            log("ignoring calibration file %s: %s: %s" % (path, type(e).__name__, e))
        return cls(), False

    def save(self, path, **extra):
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        data = {"matrix": self.m.tolist()}
        data.update(extra)
        # first into another file: an error or a power cut leaves the old one
        with open(path + ".tmp", "w") as f:
            json.dump(data, f, indent=1)
            f.flush()
            os.fsync(f.fileno())
        os.replace(path + ".tmp", path)


class TouchFilter:
    """Turns raw TOUCH samples into down / move / up events. A press counts
    after press_samples readings in a row, a release after release_samples;
    positions are the median of the last few readings. With wait_release a
    finger that is on the screen from the start does nothing."""

    def __init__(self, calibration, press_samples=2, release_samples=2,
                 smooth=3, move_px=2, wait_release=False):
        self.cal = calibration
        self.press_samples, self.release_samples = press_samples, release_samples
        self.move_px = move_px
        self.raw = collections.deque(maxlen=smooth)
        self.hits = self.misses = 0
        self.waiting = wait_release
        self.down = False
        self.pos = (0, 0)

    def feed(self, pressed, a, b):
        events = []
        if self.waiting:
            self.misses = 0 if pressed else self.misses + 1
            self.waiting = self.misses < self.release_samples
        elif pressed:
            self.hits += 1
            self.misses = 0
            self.raw.append((a, b))
            ma = float(np.median([r[0] for r in self.raw]))
            mb = float(np.median([r[1] for r in self.raw]))
            pos = self.cal.apply(ma, mb)
            if not self.down:
                if self.hits >= self.press_samples:
                    self.down = True
                    self.pos = pos
                    events.append(("down",) + pos)
            elif max(abs(pos[0] - self.pos[0]), abs(pos[1] - self.pos[1])) >= self.move_px:
                self.pos = pos
                events.append(("move",) + pos)
        else:
            self.misses += 1
            self.hits = 0
            if self.down and self.misses >= self.release_samples:
                self.down = False
                self.raw.clear()
                events.append(("up",) + self.pos)
            elif not self.down:
                self.raw.clear()
        return events


@contextlib.contextmanager
def pointer_errors(what):
    """Makes every error a RuntimeError, which the bridge answers with a new
    start. The errors of python-xlib and evdev are plain Exceptions without
    a common class."""
    try:
        yield
    except Exception as e:
        raise RuntimeError("%s: %s" % (what, e)) from e


class Pointer:
    """Where the touches go. event() raises RuntimeError if they do not
    arrive, close() never raises."""

    def close(self):
        pass


class XTestPointer(Pointer):
    """Mouse clicks into the X server through the XTEST extension."""

    def __init__(self, display):
        # outside of pointer_errors(): make_pointer() waits for ImportError
        from Xlib import X
        from Xlib import display as xdisplay
        from Xlib.ext import xtest
        self.X, self.xtest = X, xtest
        with pointer_errors("X server %s" % display):
            self.d = xdisplay.Display(display)
            if not self.d.has_extension("XTEST"):
                self.close()
                raise RuntimeError("no XTEST extension")

    def event(self, kind, x, y):
        with pointer_errors("X server"):
            self.xtest.fake_input(self.d, self.X.MotionNotify, x=x, y=y)
            if kind == "down":
                self.xtest.fake_input(self.d, self.X.ButtonPress, 1)
            elif kind == "up":
                self.xtest.fake_input(self.d, self.X.ButtonRelease, 1)
            self.d.sync()

    def close(self):
        try:
            self.d.close()
        except Exception:               # most likely the server is gone
            pass


class XdotoolPointer(Pointer):
    """Fallback without python3-xlib: one xdotool call per event."""

    TIMEOUT = 2.0                       # it waits for a hanging X for ever

    def __init__(self, display):
        self.env = dict(os.environ, DISPLAY=display)

    def event(self, kind, x, y):
        cmd = ["xdotool", "mousemove", str(x), str(y)]
        if kind == "down":
            cmd += ["mousedown", "1"]
        elif kind == "up":
            cmd += ["mouseup", "1"]
        with pointer_errors("xdotool"):
            subprocess.run(cmd, env=self.env, check=True, timeout=self.TIMEOUT)


class UinputTouch(Pointer):
    """A Linux touchscreen device (python3-evdev), for an X server with
    libinput (Xorg) instead of Xvfb. Untested."""

    def __init__(self, _display=None):
        from evdev import AbsInfo, UInput, ecodes as e
        self.e = e
        caps = {
            e.EV_KEY: [e.BTN_TOUCH],
            e.EV_ABS: [(e.ABS_X, AbsInfo(0, 0, WIDTH - 1, 0, 0, 0)),
                       (e.ABS_Y, AbsInfo(0, 0, HEIGHT - 1, 0, 0, 0))],
        }
        with pointer_errors("uinput"):
            self.ui = UInput(caps, name="MEL007 Touch", input_props=[e.INPUT_PROP_DIRECT])

    def event(self, kind, x, y):
        e = self.e
        with pointer_errors("uinput"):
            self.ui.write(e.EV_ABS, e.ABS_X, x)
            self.ui.write(e.EV_ABS, e.ABS_Y, y)
            if kind in ("down", "up"):
                self.ui.write(e.EV_KEY, e.BTN_TOUCH, 1 if kind == "down" else 0)
            self.ui.syn()

    def close(self):
        try:
            self.ui.close()             # else the device stays until the end
        except Exception:
            pass


class NoPointer(Pointer):
    def __init__(self, _display=None):
        self.events = []

    def event(self, kind, x, y):
        self.events.append((kind, x, y))


POINTERS = {"xtest": XTestPointer, "xdotool": XdotoolPointer,
            "uinput": UinputTouch, "none": NoPointer}


def make_pointer(kind, display):
    if kind != "auto":
        return POINTERS[kind](display)
    try:
        return XTestPointer(display)
    except ImportError:
        return XdotoolPointer(display)


# ---- the bridge ----

class Stats:
    """What the bridge did in this interval. At its end that goes into the log
    as one line, or is forgotten if nothing happened. An object lives longer
    than a connection to the display. docs/klipperscreen.md describes the
    line; programs read it, so its names stay as they are."""

    def __init__(self, minutes=0):
        self.interval = 60 * minutes    # 0: no lines
        self.connections = 0            # since the start
        self.connected = False
        self.reset()

    def reset(self):
        self.updates = self.bytes = self.polls = 0
        self.update_time = self.update_max = self.poll_time = 0.0       # seconds
        self.taps = self.errors = self.reconnects = 0
        self.start, self.cpu_start = time.monotonic(), time.process_time()

    def add_update(self, size, seconds):
        self.updates += 1
        self.bytes += size
        self.update_time += seconds
        self.update_max = max(self.update_max, seconds)

    def begin(self):
        """The display shows a picture."""
        self.reconnects += self.connections > 0
        self.connections += 1
        self.connected = True

    def end(self):
        """The connection has ended, or there was none this time."""
        if self.connected:
            self.report()
        self.connected = False

    def tick(self, now):
        if now - self.start >= self.interval > 0:
            self.report()

    def report(self):
        """Being asked for touches all the time does not count as an event."""
        if self.interval > 0 and (self.updates or self.taps or self.errors or self.reconnects):
            log(self.line())
        self.reset()

    def line(self):
        seconds = max(time.monotonic() - self.start, 1e-3)
        return ("stats minutes=%.2f updates=%d kb=%.1f update_ms=%.1f update_max_ms=%.1f "
                "polls=%d poll_ms=%.2f taps=%d errors=%d reconnects=%d cpu=%.1f rss_mb=%.1f" % (
                    seconds / 60, self.updates, self.bytes / 1000,
                    1000 * self.update_time / max(self.updates, 1), 1000 * self.update_max,
                    self.polls, 1000 * self.poll_time / max(self.polls, 1),
                    self.taps, self.errors, self.reconnects,
                    100 * (time.process_time() - self.cpu_start) / seconds, memory_mb()))


class Stopped(Exception):
    """should_stop() said so in the middle of a picture."""


class Bridge:
    def __init__(self, dev, source, touch_filter=None, pointer=None,
                 max_fps=20.0, band=16, touch_interval=0.02, rotate=0,
                 should_stop=lambda: False, ahead=True, stats=None, debug=False,
                 tones=None):
        self.dev, self.source = dev, source
        self.rotate = rotate
        self.should_stop = should_stop
        self.touch_filter, self.pointer = touch_filter, pointer
        self.period = 1.0 / max_fps
        self.band = band
        self.touch_interval = touch_interval
        # Only this thread talks to the display and to X. The other one encodes
        # pictures that nobody changes any more; it starts when it is needed.
        self.worker = (concurrent.futures.ThreadPoolExecutor(1, "mel007-encoder")
                       if ahead else None)
        self.shown = None
        self.held = None                # where the mouse button is down
        self.last_touch = 0.0
        self.stats = stats or Stats()
        self.debug = debug              # log every touch and every update
        self.tones = tones or mm.Tones()        # these are silent

    def update(self):
        """Sends what changed since the last call; returns the rectangles."""
        start = time.monotonic()
        cur = fit(rotate_frame(self.source.frame(), self.rotate))
        rects = dirty_rects(self.shown, cur, self.band)
        if rects:
            self.shown = None           # unknown until all of it has arrived
            sent = send_rects(self.dev, cur, rects, self.between_pieces, self.worker)
            self.shown = cur
            seconds = time.monotonic() - start
            self.stats.add_update(sent, seconds)
            if self.debug:
                log("update %s: %d bytes in %.0f ms" % (
                    " ".join("%dx%d+%d+%d" % (w, h, x, y) for x, y, w, h in rects),
                    sent, 1000 * seconds))
        return rects

    def between_pieces(self):
        """A large picture takes up to 5 s over J1. Touches and tones do not
        wait for its end, and neither does the end of the service."""
        if self.should_stop():
            raise Stopped
        self.poll_touch()
        self.play()

    def play(self):
        """Starts the next tone if its time has come. The display plays it
        in the background and answers at once."""
        tone = self.tones.next()
        if tone:
            self.dev.beep(*tone)

    def poll_touch(self, force=False):
        if self.touch_filter is None:
            return
        now = time.monotonic()
        if not force and now - self.last_touch < self.touch_interval:
            return
        self.last_touch = now
        pressed, a, b = self.dev.touch()
        seconds = time.monotonic() - now
        self.stats.polls += 1
        self.stats.poll_time += seconds
        if seconds > LATE and not self.dev.usb:
            # After a power dip of some ms the request waited in the UART until the
            # firmware had started. Nothing else tells that the picture is gone.
            raise mh.Mel007Error("late answer over J1, the display has probably restarted")
        for kind, x, y in self.touch_filter.feed(pressed, a, b):
            self.stats.taps += kind == "down"
            pos = rotate_point(self.rotate, x, y)
            if self.debug:
                log("touch %s %d,%d" % ((kind,) + pos))
            if self.pointer is not None:
                self.held = pos         # also if the event fails half-way
                self.pointer.event(kind, *pos)
                if kind == "up":
                    self.held = None
            if kind == "down":
                self.tones.click()

    def release(self):
        """Lets go of the mouse button if a touch is still going on. The
        next bridge knows nothing about it, and the button would stay down
        for ever."""
        if self.held:
            pos, self.held = self.held, None
            try:
                self.pointer.event("up", *pos)
            except RuntimeError:        # X is gone, and the button with it
                pass

    def close(self):
        """For the end, also after an error: no button stays down, no thread
        stays behind. The display and X stay open."""
        self.release()
        if self.worker:
            self.worker.shutdown(cancel_futures=True)

    def loop(self, ended=lambda: False):
        while not (self.should_stop() or ended()):
            t = time.monotonic()
            self.stats.tick(t)
            self.update()
            self.poll_touch(force=True)
            self.play()
            while time.monotonic() - t < self.period:
                self.poll_touch()
                self.play()
                time.sleep(0.005)


# ---- commands ----

def open_display(port):
    """Opens the display and makes sure its firmware runs. A bootloader that
    was left waiting (a stray byte on J1 at power-on, an aborted update
    with the firmware still valid) is told to start the firmware; in
    rescue mode (finger on the screen at power-on) it is left alone for
    mel007_flash.sh."""
    dev = mh.Mel007(port)
    try:
        name, flags = dev.ping_raw()
        if flags & mh.FLAG_BOOTLOADER:
            if flags & mh.FLAG_RESCUE:
                raise mh.Mel007Error("%s: rescue mode, waiting for a firmware "
                                     "update (pi/mel007_flash.sh)" % name)
            try:
                name = dev.run_firmware()
            except mh.Mel007Error as e:
                raise mh.Mel007Error("%s: no valid firmware (%s), flash one with "
                                     "pi/mel007_flash.sh" % (name, e)) from e
            log("display was waiting in the bootloader, started %s" % name)
        if dev.hang:                    # only the first PING says so
            log("the display restarted by itself after a hang (watchdog)")
    except BaseException:
        dev.close()
        raise
    return dev, name


def memory_mb():
    """Resident memory of this process, 0 if the system has no /proc."""
    try:
        with open("/proc/self/statm") as f:
            pages = int(f.read().split()[1])
    except OSError:
        return 0.0
    return pages * os.sysconf("SC_PAGE_SIZE") / 2 ** 20


def show_screen(args, cal, connected, should_stop, stats, tones):
    """Opens the display, the Xvfb file and the pointer and shows the X
    screen until something fails, Xvfb has a new file or should_stop() says
    so. Calls connected() when the display shows the first whole picture."""
    fb_path = os.path.join(args.fbdir, "Xvfb_screen0")
    dev = fb = pointer = bridge = None
    try:
        dev, name = open_display(args.port)
        tones.reset(dev.tone)
        fb = XwdFramebuffer(fb_path)
        pointer = make_pointer(args.pointer, args.display)
        # wait_release: a finger that stays on the screen while the bridge
        # starts over must not click a second time
        bridge = Bridge(dev, fb, TouchFilter(cal, wait_release=True), pointer,
                        max_fps=args.fps, rotate=args.rotate, should_stop=should_stop,
                        ahead=not args.one_thread, stats=stats, debug=args.debug,
                        tones=tones)
        bridge.update()
        connected()
        log("display: %s on %s%s" % (name, args.port, "" if dev.pal else
                                     " (no BLIT_PAL: update to 0.3.3+ for faster pages)"))
        log("framebuffer: %s, %dx%d, %d bpp, rotation %d" % (
            fb_path, fb.width, fb.height, fb.bpp, args.rotate))
        if (fb.width, fb.height) != x_size(args.rotate):
            log("warning: rotation %d needs an X screen of %dx%d "
                "(MEL007_SIZE in /etc/default/mel007)" % ((args.rotate,) + x_size(args.rotate)))
        if not dev.tone and (args.moonraker or args.beep_touch):
            log("no sounds: they need firmware 0.5.0 or later on the display")
        if args.pointer == "auto" and isinstance(pointer, XdotoolPointer):
            log("python3-xlib missing, using xdotool")
        bridge.loop(ended=fb.replaced)
        if not should_stop():
            log("Xvfb restarted, reopening")
    finally:
        tones.reset(False)      # nobody can hear them until the next connection
        for obj in (bridge, pointer, fb, dev):
            if obj is not None:
                obj.close()


def cmd_run(args, should_stop=lambda: False):
    """Whatever happens to the display, its cable or the X server, this
    starts over until everything works again. It ends when should_stop()
    says so, after what is under way: about 0.6 s for a piece of a picture,
    5 s if the display takes no data, 10 s if its firmware does not start."""
    cal, calibrated = Calibration.load(args.calibration)
    if not calibrated:
        log("no calibration in %s, using a guess (run 'calibrate')" % args.calibration)
    known = set()               # errors since the last time it worked
    stats = Stats(args.stats)
    tones = mm.Tones(clicks=args.beep_touch, tunes=args.beep_print, log=log)
    moonraker = mm.MoonrakerClient(args.moonraker, tones.event, log=log)

    def connected():
        known.clear()
        stats.begin()

    def show():
        try:
            show_screen(args, cal, connected, should_stop, stats, tones)
            stats.end()
        except Stopped:
            stats.end()
        except PORT_ERRORS + (ValueError, RuntimeError) as e:
            msg = "%s: %s" % (type(e).__name__, e)
            if msg not in known:            # do not fill the journal
                log(msg + "; retrying every 2 s")
                known.add(msg)
                stats.errors += 1
            stats.end()
            # the port is closed by now: a display that was unplugged can
            # come back under its old name
            for _ in range(20):
                if not should_stop():
                    time.sleep(0.1)

    moonraker.start()           # one connection, whatever the display does
    try:
        while not should_stop():
            show()
    finally:
        moonraker.stop()


def run_service(args):
    """cmd_run() until "systemctl stop". Without a handler SIGTERM would end
    the program on the spot: the mouse button could stay pressed, and Linux
    would wait up to 30 s for data that a hanging display does not take
    (kernels before 6.6 do so over USB in any case, see Mel007.close()).
    The handler only leaves a note, because an exception in the middle of an
    X request makes python-xlib wait for ever at the next one."""
    stop = []
    signal.signal(signal.SIGTERM, lambda signum, frame: stop.append(signum))
    cmd_run(args, should_stop=lambda: bool(stop))


class ArraySource:
    """A fixed picture as frame source (pattern command, tests). Like every
    source it hands out a fresh array: the bridge keeps the last one as
    "what the display shows"."""

    def __init__(self, frame):
        self.picture = frame

    def frame(self):
        return self.picture.copy()


def test_pattern():
    y, x = np.mgrid[0:HEIGHT, 0:WIDTH]
    r = (x * 255 // (WIDTH - 1)).astype(np.uint32)
    g = (y * 255 // (HEIGHT - 1)).astype(np.uint32)
    b = np.full_like(r, 96)
    img = to_rgb565(r, g, b)
    img[0:40, :] = 0x001F                                   # title bar
    for i, c in enumerate((0xF800, 0x07E0, 0x001F, 0xFFFF, 0x0000, 0xFFE0)):
        img[260:310, 20 + i * 75:85 + i * 75] = c           # colour boxes
    img[::40, :] = 0xFFFF                                   # grid
    img[:, ::40] = 0xFFFF
    return img


def cmd_pattern(args):
    dev, name = open_display(args.port)
    try:
        log("display: %s" % name)
        img = test_pattern()
        t = time.time()
        n = send_rect(dev, img, 0, 0, WIDTH, HEIGHT)
        dt = time.time() - t
        log("full picture: %d bytes in %.2f s (%.0f kB/s)" % (n, dt, n / dt / 1000))
        noise = np.random.default_rng(1).integers(0, 65536, (HEIGHT, WIDTH),
                                                  dtype=np.uint16)
        t = time.time()
        n = send_rect(dev, noise, 0, 0, WIDTH, HEIGHT)
        dt = time.time() - t
        log("noise (worst case, raw): %d bytes in %.2f s (%.0f kB/s)"
            % (n, dt, n / dt / 1000))
        send_rect(dev, img, 0, 0, WIDTH, HEIGHT)
        dev.text(10, 10, "MEL007 TEST PATTERN", 3, 0xFFFF, 0x001F)
    finally:
        dev.close()


CAL_POINTS = [(40, 40), (440, 40), (440, 280), (40, 280), (240, 160)]


def _cross(dev, x, y, color):
    dev.fill(x - 10, y, 21, 1, color)
    dev.fill(x, y - 10, 1, 21, color)


def wait_tap(dev, timeout=30.0, poll=0.02):
    """Waits for a press, returns the median raw reading while pressed,
    then waits for the release."""
    end = time.monotonic() + timeout
    samples, run = [], 0
    while time.monotonic() < end:
        pressed, a, b = dev.touch()
        if pressed:
            run += 1
            if run >= 3:                # skip the first, still settling
                samples.append((a, b))
        elif len(samples) >= 2:
            break
        else:                           # nothing yet, or too short to count
            samples, run = [], 0
        time.sleep(poll)
    if len(samples) < 2:
        return None
    misses = 0
    while misses < 5 and time.monotonic() < end + 5:
        misses = misses + 1 if not dev.touch()[0] else 0
        time.sleep(poll)
    return (float(np.median([s[0] for s in samples])),
            float(np.median([s[1] for s in samples])))


def calibrate(dev, path, timeout=30.0, poll=0.02):
    raw = []
    for i, (x, y) in enumerate(CAL_POINTS):
        dev.fill(0, 0, WIDTH, HEIGHT, 0x0000)
        dev.text(60, 140 if y != 160 else 200,
                 "TAP THE CROSS (%d/%d)" % (i + 1, len(CAL_POINTS)), 2, 0xFFFF)
        _cross(dev, x, y, 0xFFE0)
        r = wait_tap(dev, timeout, poll)
        if r is None:
            raise mh.Mel007Error("no touch at point %d" % (i + 1))
        log("point %d (%d, %d): raw a=%.0f b=%.0f" % (i + 1, x, y, r[0], r[1]))
        raw.append(r)
    cal = Calibration.solve(raw, CAL_POINTS)
    err = cal.errors(raw, CAL_POINTS)
    log("fit error: max %.1f px, mean %.1f px" % (max(err), sum(err) / len(err)))
    cal.save(path, raw=raw, screen=CAL_POINTS, max_error_px=max(err))
    log("saved %s" % path)
    return cal, err


def cmd_calibrate(args):
    dev, name = open_display(args.port)
    try:
        log("display: %s" % name)
        cal, err = calibrate(dev, args.calibration)
        dev.fill(0, 0, WIDTH, HEIGHT, 0x0000)
        dev.text(20, 10, "MAX ERROR %.0f PX. DRAW FOR 15 S" % max(err), 2, 0x07E0)
        f = TouchFilter(cal)
        end = time.monotonic() + 15
        while time.monotonic() < end:
            for kind, x, y in f.feed(*dev.touch()):
                if kind != "up":        # the dot has to stay on the screen
                    dev.fill(min(max(x - 1, 0), WIDTH - 3),
                             min(max(y - 1, 0), HEIGHT - 3), 3, 3, 0xF800)
            time.sleep(0.02)
    finally:
        dev.close()


def cmd_bench(args):
    import mel007_bench         # the service does not need it
    return mel007_bench.main(args)


def make_parser():
    p = argparse.ArgumentParser(description="MEL007 display as KlipperScreen screen")
    p.add_argument("command", choices=("run", "calibrate", "pattern", "bench"))
    p.add_argument("--port", default="/dev/mel007",
                   help="serial port of the display (USB: /dev/ttyACM0)")
    p.add_argument("--fbdir", default="/run/mel007", help="Xvfb -fbdir directory")
    p.add_argument("--display", default=":99", help="X display of Xvfb")
    p.add_argument("--calibration", default=DEFAULT_CALIBRATION)
    p.add_argument("--pointer", default="auto",
                   choices=("auto",) + tuple(POINTERS), help="how touches reach X")
    p.add_argument("--fps", type=float, default=20.0, help="most updates per second")
    p.add_argument("--rotate", type=int, choices=ROTATIONS, default=0,
                   help="turn the picture clockwise by this many degrees; 90 "
                        "and 270 need a portrait X screen (320x480)")
    p.add_argument("--one-thread", action="store_true",
                   help="do not encode the next part of a picture while one is sent")
    p.add_argument("--stats", type=float, default=60.0, metavar="MINUTES",
                   help="time between two lines with statistics in the log; there is none "
                        "if nothing happened (default 60, 0 = never)")
    p.add_argument("--debug", action="store_true",
                   help="log every touch and the areas of every update")
    sound = p.add_argument_group("sounds (firmware 0.5.0 or later)")
    sound.add_argument("--moonraker", metavar="PATH", default=mm.DEFAULT_SOCKET,
                       help="Unix socket of Moonraker, for M300 and --beep-print "
                            "(default %(default)s; --moonraker= turns it off)")
    sound.add_argument("--beep-touch", action="store_true", help="a short click on each touch")
    sound.add_argument("--beep-print", action="store_true",
                       help="a tune when a print is finished, and another one if it failed")
    bench = p.add_argument_group("only for bench")
    bench.add_argument("--quick", action="store_true",
                       help="fewer repetitions: about 15 s instead of up to a minute")
    bench.add_argument("--json", metavar="FILE", help="write the results into this file")
    bench.add_argument("--compare", metavar="FILE",
                       help="show the results next to those in this file (from --json)")
    return p


def main(argv=None):
    args = make_parser().parse_args(argv)
    return {"run": run_service, "calibrate": cmd_calibrate, "pattern": cmd_pattern,
            "bench": cmd_bench}[args.command](args) or 0


if __name__ == "__main__":
    sys.exit(main())
