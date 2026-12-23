#!/usr/bin/env python3
# Host side of the MEL007 display firmware protocol (firmware/main.c).
#
# Frames, host to display:  A5 cmd len_lo len_hi payload... crc8
# Frames, display to host:  5A cmd status len_lo len_hi payload... crc8
# crc8: polynomial 0x07, start 0, over everything after the sync byte.
#
#   python tools/mel007_host.py PORT ping
#   python tools/mel007_host.py PORT demo
#   python tools/mel007_host.py PORT touch
#   python tools/mel007_host.py PORT beep [HZ [MS]]
#   python tools/mel007_host.py PORT flash firmware/build/mel007.bin
#   python tools/mel007_host.py PORT rescue firmware/build/mel007.bin
#
# PORT is the display's own USB serial port (J5: COMx on Windows,
# /dev/ttyACM0 or /dev/mel007 on Linux) or a USB-serial adapter on J1.
#
# This file may be distributed under the terms of the GNU GPLv3 license.
import struct
import sys
import time

import serial

try:
    import termios
except ImportError:             # Windows
    termios = None

# What the port can raise, mostly because the display is gone. pyserial
# lets termios.error through (reset_*_buffer(), open()), which is neither a
# SerialException nor an OSError.
PORT_ERRORS = (serial.SerialException, OSError)
if termios:
    PORT_ERRORS += (termios.error,)

# A display that hangs takes no more data. The longest frame (64 KB) needs
# about 1.1 s over J1.
WRITE_TIMEOUT = 5.0

SYNC_HOST, SYNC_DEV = 0xA5, 0x5A
CMD_PING, CMD_FILL, CMD_BLIT, CMD_BLIT_RLE = 0x01, 0x02, 0x03, 0x04
CMD_TOUCH, CMD_RAW, CMD_BEEP, CMD_TEXT = 0x05, 0x06, 0x07, 0x08
CMD_BOOTLOADER, CMD_BLIT_PAL = 0x09, 0x0A
# bootloader only
CMD_ERASE, CMD_WRITE, CMD_READ, CMD_RUN = 0x20, 0x21, 0x22, 0x23
STATUS = {0: "ok", 1: "crc", 2: "unknown command", 3: "bad arguments",
          4: "overflow", 5: "timeout", 6: "flash error"}
WIDTH, HEIGHT = 480, 320
MAX_PAYLOAD = 0xFFFF
MAX_ANSWER = 256        # longest payload in an answer: a READ of the bootloader
APROM_SIZE, FLASH_PAGE, WRITE_CHUNK = 0x8000, 512, 256
# Answers longer than ~200 bytes arrive garbled through an Arduino Uno used
# as USB-serial bridge at 1 Mbaud (its receive buffer overruns), so the
# read-back uses smaller blocks than the bootloader allows (256).
READ_CHUNK = 128
# All the bootloader looks at before it starts a firmware: the first two
# vectors, stack pointer and start address.
VECTORS = 8
FLAG_XTAL, FLAG_OVERFLOW, FLAG_BOOTLOADER, FLAG_USB = 1, 2, 4, 8
FLAG_RESCUE = 0x10      # bootloader held by a finger on the screen at power-on
# Flags of the firmware; from the bootloader (FLAG_BOOTLOADER) they mean nothing.
FLAG_PAL = 0x20         # knows BLIT_PAL (0.3.3 and later)
FLAG_TONE = 0x40        # BEEP plays in the background and answers at once
FLAG_HANG = 0x80        # restarted by the watchdog; this PING clears it


def _crc_table():
    table = []
    for i in range(256):
        c = i
        for _ in range(8):
            c = ((c << 1) ^ 0x07) & 0xFF if c & 0x80 else (c << 1) & 0xFF
        table.append(c)
    return table


CRC_TABLE = _crc_table()
CRC_PERIOD = 127
# From here on _fold() is faster (from about 350 bytes on a PC). The frames of
# an update are shorter: it does not need numpy, not even a working one.
CRC_FOLD = 512


def _fold(data, crc):
    """127 bytes with the same CRC, from the start value 0, as the longer data
    from the start value crc.

    x has the order 127 modulo the polynomial x^8 + x^2 + x + 1. So a byte
    changes the CRC in the same way as one 127 places further, and bytes
    with this distance can be XORed. Zeros in front change nothing, and
    the start value acts like an XOR with the first byte."""
    import numpy as np
    data = np.frombuffer(data, np.uint8)
    rest = len(data) % CRC_PERIOD       # in front of the full rows
    folded = np.bitwise_xor.reduce(data[rest:].reshape(-1, CRC_PERIOD), axis=0)
    folded[CRC_PERIOD - rest:] ^= data[:rest]
    folded[-rest % CRC_PERIOD] ^= crc
    return folded.tobytes()


def crc8(data, crc=0):
    data = bytes(data)                  # also of an array with larger items
    if len(data) >= CRC_FOLD:
        try:
            data, crc = _fold(data, crc), 0
        except ImportError:             # no numpy: the same, only slower
            pass
    for b in data:
        crc = CRC_TABLE[crc ^ b]
    return crc


def rgb565(r, g, b):
    return ((r & 0xF8) << 8) | ((g & 0xFC) << 3) | (b >> 3)


def check_image(image):
    """Raises ValueError if these bytes cannot be a firmware for the APROM."""
    if not 8 <= len(image) <= APROM_SIZE:
        raise ValueError("image size %d out of range" % len(image))
    sp, pc = struct.unpack("<II", image[:8])
    if not (0x20000000 < sp <= 0x20001000 and pc & 1
            and VECTORS < pc < len(image)):
        raise ValueError("this does not look like a MEL007 firmware image")


class Mel007Error(Exception):
    pass


class Mel007:
    def __init__(self, port, baud=1000000, timeout=3.0, ser=None):
        self.flags = 0                  # of the last PING
        self.pal = self.tone = self.hang = False    # FLAG_PAL, FLAG_TONE, FLAG_HANG
        # FLAG_USB. False means J1, where nothing stops the host while the
        # receive buffer of the display is full.
        self.usb = True
        if ser is not None:             # an open port or a simulator
            self.ser = ser
            return
        self.ser = serial.Serial()
        self.ser.port = port
        self.ser.baudrate = baud
        self.ser.timeout = timeout
        self.ser.write_timeout = WRITE_TIMEOUT
        # Linux lets two programs open a port, and they would steal each
        # other's answers (an update while the bridge runs, for example).
        self.ser.exclusive = True
        # Keep DTR/RTS low: an Arduino used as USB-serial bridge would
        # otherwise reset and drive the shared TX line.
        self.ser.dtr = False
        self.ser.rts = False
        self._open()

    def _open(self):
        self.ser.open()
        try:
            self.ser.reset_input_buffer()
        except PORT_ERRORS:
            self.close()
            raise

    def close(self):
        """Never raises. What the display did not take is thrown away first:
        Linux would wait for it, up to 30 s. (Over USB kernels before 6.6
        cannot throw it away and still wait.)"""
        try:
            self.ser.reset_output_buffer()
        except PORT_ERRORS + (AttributeError,):     # simulators have none
            pass
        try:
            self.ser.close()
        except PORT_ERRORS:
            pass

    def _read(self, n):
        data = self.ser.read(n)
        if len(data) != n:
            raise Mel007Error("no answer from the display (timeout)")
        return data

    def request(self, cmd, payload=b""):
        if len(payload) > MAX_PAYLOAD:
            raise ValueError("payload too long")
        body = bytes([cmd]) + struct.pack("<H", len(payload)) + payload
        self.ser.write(bytes([SYNC_HOST]) + body + bytes([crc8(body)]))
        # skip what is left of something older, but do not follow a port
        # that sends garbage without end
        end = time.monotonic() + (self.ser.timeout or 3.0)
        while self._read(1)[0] != SYNC_DEV:
            if time.monotonic() > end:
                raise Mel007Error("no answer from the display, only garbage")
        hdr = self._read(4)
        rcmd, status, length = hdr[0], hdr[1], hdr[2] | (hdr[3] << 8)
        if length > MAX_ANSWER:
            raise Mel007Error("bad length in answer")
        data = self._read(length)
        crc = self._read(1)[0]
        if crc != crc8(hdr + data):
            raise Mel007Error("bad CRC in answer")
        if rcmd != cmd:
            raise Mel007Error("answer to 0x%02x, expected 0x%02x" % (rcmd, cmd))
        if status:
            raise Mel007Error("display says: %s" % STATUS.get(status, status))
        return data

    def ping_raw(self):
        """Returns (version text, flags); works with firmware and bootloader."""
        data = self.request(CMD_PING)
        name, _, rest = data.partition(b"\0")
        if not rest:
            raise Mel007Error("bad answer to PING")
        self.flags = flags = data[-1]
        self.usb = bool(flags & FLAG_USB)
        known = 0 if flags & FLAG_BOOTLOADER else flags
        self.pal = bool(known & FLAG_PAL)
        self.tone = bool(known & FLAG_TONE)
        self.hang = bool(known & FLAG_HANG)
        return name.decode("ascii", "replace"), flags

    def ping(self):
        name, flags = self.ping_raw()
        return name, bool(flags & FLAG_XTAL), bool(flags & FLAG_OVERFLOW)

    # ---- firmware update through the LDROM bootloader ----

    def _set_timeout(self, t):
        """Changing the timeout reconfigures an open port, which fails while
        a USB port is gone; then close it and only store the value, the
        next open applies it."""
        try:
            self.ser.timeout = t
        except PORT_ERRORS:
            self.close()
            self.ser.timeout = t

    def _restart(self, cmd, pause):
        """Sends a command that restarts the display and lets go of the port
        at once. Over USB the port goes away then and comes back, and as
        long as somebody holds the old one, Linux gives the new one another
        number: /dev/ttyACM0 would be gone for good."""
        self.request(cmd)
        self.close()
        time.sleep(pause)

    def _wait_for(self, bootloader, timeout=10.0):
        """After the display restarts, opens the port again and pings until
        the firmware (or the bootloader) answers."""
        end = time.monotonic() + timeout
        saved = self.ser.timeout
        self._set_timeout(0.5)
        try:
            while time.monotonic() < end:
                try:
                    if not self.ser.is_open:
                        self._open()
                    self.ser.reset_input_buffer()
                    name, flags = self.ping_raw()
                    if bool(flags & FLAG_BOOTLOADER) == bootloader:
                        return name
                except (Mel007Error,) + PORT_ERRORS:
                    self.close()            # at once, see _restart()
                    time.sleep(0.3)
        finally:
            self._set_timeout(saved)
        raise Mel007Error("%s does not answer"
                          % ("bootloader" if bootloader else "firmware"))

    def rescue(self, timeout=60.0):
        """For a firmware that no longer answers. Needs CONFIG0.CBS = 0
        (tools/nuc120_config_cbs.tcl): after power-on the bootloader listens
        300 ms on J1 and stays if a byte arrives. Pings without pause; switch
        the display off and on meanwhile. Only over J1: USB is not up yet
        in those 300 ms."""
        end = time.monotonic() + timeout
        saved = self.ser.timeout
        self._set_timeout(0.05)
        try:
            while time.monotonic() < end:
                self.ser.reset_input_buffer()
                try:
                    name, flags = self.ping_raw()
                except Mel007Error:
                    continue
                if flags & FLAG_BOOTLOADER:
                    # It was busy while it started. Now it answers all the
                    # pings that had to wait and takes what comes next for
                    # the rest of one that was cut off, until it hears
                    # nothing for 100 ms.
                    time.sleep(0.5)
                    self.ser.reset_input_buffer()
                    return name
        finally:
            self._set_timeout(saved)
        raise Mel007Error("no bootloader within %.0f s" % timeout)

    def run_firmware(self):
        """In the bootloader: start the firmware and wait until it answers.
        Raises Mel007Error if the APROM holds no valid firmware."""
        self._restart(CMD_RUN, 0.5)
        return self._wait_for(False)

    def enter_bootloader(self):
        name, flags = self.ping_raw()
        if flags & FLAG_BOOTLOADER:
            return name
        self._restart(CMD_BOOTLOADER, 0.3)
        return self._wait_for(True)

    def _write_flash(self, addr, data):
        for i in range(0, len(data), WRITE_CHUNK):
            self.request(CMD_WRITE, struct.pack("<I", addr + i)
                         + data[i:i + WRITE_CHUNK])

    def _verify_flash(self, addr, data):
        for i in range(0, len(data), READ_CHUNK):
            part = data[i:i + READ_CHUNK]
            if self.request(CMD_READ, struct.pack("<IH", addr + i, len(part))) != part:
                raise Mel007Error("verify failed at 0x%05x" % (addr + i))

    def flash_firmware(self, image, log=print):
        """Writes a firmware image (bytes, from address 0) into the APROM."""
        check_image(image)
        image = image + b"\xff" * (-len(image) % 4)
        log("bootloader: %s" % self.enter_bootloader())
        erase = -(-len(image) // FLASH_PAGE) * FLASH_PAGE
        self.request(CMD_ERASE, struct.pack("<II", 0, erase))
        log("erased %d bytes" % erase)
        # The vectors come last, after all the rest was read back: an update
        # that fails or stops anywhere leaves a display that waits in the
        # bootloader for the next attempt, never a bad firmware that starts.
        self._write_flash(VECTORS, image[VECTORS:])
        log("written %d bytes" % len(image))
        self._verify_flash(VECTORS, image[VECTORS:])
        try:
            self._write_flash(0, image[:VECTORS])
            self._verify_flash(0, image[:VECTORS])
        except Mel007Error:
            # wrong vectors can still look right: remove them again
            self.request(CMD_ERASE, struct.pack("<II", 0, FLASH_PAGE))
            raise
        log("verified")
        name = self.run_firmware()
        log("running: %s" % name)
        return name

    def fill(self, x, y, w, h, color):
        self.request(CMD_FILL, struct.pack("<5H", x, y, w, h, color))

    def blit(self, x, y, w, h, pixels):
        """pixels: bytes, RGB565 little endian, row by row."""
        rows = max(1, (MAX_PAYLOAD - 8) // (2 * w))
        for row in range(0, h, rows):
            n = min(rows, h - row)
            part = pixels[row * w * 2:(row + n) * w * 2]
            self.request(CMD_BLIT, struct.pack("<4H", x, y + row, w, n) + part)

    def blit_rle(self, x, y, w, h, runs):
        """runs: list of (count, color), count 1..256, covering w*h."""
        out = bytearray()
        for count, color in runs:
            out += struct.pack("<BH", count - 1, color)
        self.request(CMD_BLIT_RLE, struct.pack("<4H", x, y, w, h) + out)

    def touch(self):
        data = self.request(CMD_TOUCH)
        if len(data) != 5:
            raise Mel007Error("bad answer to TOUCH")
        pressed, a, b = struct.unpack("<BHH", data)
        return bool(pressed), a, b

    def raw(self, cmd, data=b""):
        self.request(CMD_RAW, bytes([cmd]) + bytes(data))

    def beep(self, ms=100, freq=2700):
        """Without FLAG_TONE the answer comes when the tone is over, and
        tones of that firmware last up to 3.5 times longer than asked."""
        saved = self.ser.timeout
        if not self.tone:
            self._set_timeout((saved or 3.0) + 4 * ms / 1000)
        try:
            self.request(CMD_BEEP, struct.pack("<2H", ms, freq))
        finally:
            self._set_timeout(saved)

    def text(self, x, y, s, scale=2, fg=0xFFFF, bg=0x0000):
        data = self.request(CMD_TEXT, struct.pack("<HHBHH", x, y, scale, fg, bg)
                            + s.encode("ascii"))
        if len(data) != 2:
            raise Mel007Error("bad answer to TEXT")
        return struct.unpack("<H", data)[0]


def gradient(w, h):
    out = bytearray()
    for y in range(h):
        for x in range(w):
            out += struct.pack("<H", rgb565(x * 255 // (w - 1),
                                            y * 255 // (h - 1), 128))
    return bytes(out)


def demo(d):
    t = time.time()
    d.fill(0, 0, WIDTH, HEIGHT, 0x0000)
    t_fill = time.time() - t
    d.fill(0, 0, WIDTH, 40, rgb565(0, 0, 160))
    d.text(10, 8, "MEL007 HOST TEST", 3, 0xFFFF, rgb565(0, 0, 160))
    w, h = 240, 120
    pix = gradient(w, h)
    crc8(pix)                               # loads numpy, which takes a while
    t = time.time()
    d.blit(10, 60, w, h, pix)
    t_blit = time.time() - t
    runs = []
    for i in range(8):
        runs += [(256, rgb565(255, i * 32, 0))] * 3 + [(192, rgb565(0, 0, 0))]
    t = time.time()
    d.blit_rle(260, 60, 192, 40, runs)      # 8 * 960 = 192 * 40 pixels
    t_rle = time.time() - t
    kbps = len(pix) / t_blit / 1000
    d.text(10, 200, "BLIT %d X %d: %.0f MS (%.0f KB/S)"
           % (w, h, t_blit * 1000, kbps), 2, 0x07E0)
    d.text(10, 230, "FILL 480 X 320: %.0f MS" % (t_fill * 1000), 2, 0x07E0)
    d.text(10, 260, "RLE: %.0f MS" % (t_rle * 1000), 2, 0x07E0)
    print("fill %.1f ms, blit %.1f ms (%.0f kB/s), rle %.1f ms"
          % (t_fill * 1000, t_blit * 1000, kbps, t_rle * 1000))


def main():
    if len(sys.argv) < 3:
        print(__doc__ or "usage: mel007_host.py PORT ping|demo|touch|beep")
        return 2
    d = Mel007(sys.argv[1])
    try:
        cmd = sys.argv[2]
        if cmd == "ping":
            name, flags = d.ping_raw()
            print("%s, crystal %s, rx overflow %s, usb host %s%s%s%s"
                  % (name, "ok" if flags & FLAG_XTAL else "MISSING",
                     bool(flags & FLAG_OVERFLOW), bool(flags & FLAG_USB),
                     ", RESCUE MODE (finger at power-on)"
                     if flags & FLAG_RESCUE else "",
                     ", tones in the background" if d.tone else "",
                     ", RESTARTED BY ITSELF AFTER A HANG (watchdog)"
                     if d.hang else ""))
        elif cmd == "demo":
            demo(d)
        elif cmd == "touch":
            end = time.monotonic() + float(sys.argv[3] if len(sys.argv) > 3 else 10)
            while time.monotonic() < end:
                pressed, a, b = d.touch()
                if pressed:
                    print("pressed a=%4d b=%4d" % (a, b))
                time.sleep(0.05)
        elif cmd == "beep":
            hz = int(sys.argv[3]) if len(sys.argv) > 3 else 2700
            d.beep(int(sys.argv[4]) if len(sys.argv) > 4 else 200, hz)
        elif cmd == "bootloader":
            print(d.enter_bootloader())
        elif cmd == "run":
            print(d.run_firmware())
        elif cmd in ("flash", "rescue"):
            with open(sys.argv[3], "rb") as f:
                image = f.read()
            if cmd == "rescue":
                print("switch the display off and on now ...")
                print("caught: %s" % d.rescue())
            t = time.time()
            d.flash_firmware(image)
            print("done in %.1f s" % (time.time() - t))
        else:
            print("unknown command", cmd)
            return 2
    finally:
        d.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
