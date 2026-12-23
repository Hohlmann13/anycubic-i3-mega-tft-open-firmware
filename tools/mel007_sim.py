#!/usr/bin/env python3
# A simulated MEL007 display for tests without hardware: behaves like the
# serial port of the display (write / read), speaks the protocol of
# firmware/main.c and firmware/boot.c and keeps the picture in memory.
#
#   sim = Mel007Sim()
#   dev = mel007_host.Mel007(None, ser=sim)
#   dev.fill(0, 0, 480, 320, 0xF800)
#   sim.fb[0, 0]  -> 0xF800
#
# This file may be distributed under the terms of the GNU GPLv3 license.
import struct

import numpy as np

import mel007_host as mh

ST_OK, ST_CRC, ST_UNKNOWN, ST_ARGS, ST_FLASH = 0, 1, 2, 3, 6


class Mel007Sim:
    """Fake serial port with a display behind it."""

    BEEP_MS = 2000                          # longest tone; 65535 up to firmware 0.4.0
    BEEP_HZ = (100, 5000)

    def __init__(self, fw_name="MEL007-FW 0.3", bl_name="MEL007-BL 0.1",
                 usb=False, touch_script=None, pal=False, tone=False, hang=False):
        self.fw_name, self.bl_name, self.usb = fw_name, bl_name, usb
        self.pal = pal                      # firmware knows BLIT_PAL
        self.tone = tone                    # firmware plays BEEP in the background
        self.hang = hang                    # the watchdog restarted it; the next PING says so
        self.fb = np.zeros((mh.HEIGHT, mh.WIDTH), np.uint16)
        self.aprom = bytearray(b"\xff" * mh.APROM_SIZE)
        self.bootloader = False
        self.rescue = False                 # bootloader held by a finger
        self.inbuf = bytearray()
        self.outbuf = bytearray()
        self.timeout = 1.0
        self.is_open = True
        self.touch_script = touch_script    # callable or iterable of samples
        self.texts = []                     # (x, y, text), without what is cut off
        self.beeps = []                     # (ms, Hz) of the tones, each up to the next BEEP
        self.frames = {}                    # command -> count
        self.rx_bytes = 0
        self.rle_pixel_errors = 0           # RLE streams with a wrong length

    # ---- serial port interface ----

    def open(self):
        self.is_open = True

    def close(self):
        self.is_open = False

    def reset_input_buffer(self):
        self.outbuf.clear()

    def write(self, data):
        self.rx_bytes += len(data)
        self.inbuf += data
        self._process()
        return len(data)

    def read(self, n):
        out = bytes(self.outbuf[:n])
        del self.outbuf[:n]
        return out

    # ---- protocol ----

    def _reply(self, cmd, status, payload=b""):
        body = bytes([cmd, status]) + struct.pack("<H", len(payload)) + payload
        self.outbuf += bytes([mh.SYNC_DEV]) + body + bytes([mh.crc8(body)])

    def _process(self):
        while True:
            start = self.inbuf.find(bytes([mh.SYNC_HOST]))
            if start < 0:
                self.inbuf.clear()
                return
            del self.inbuf[:start]
            if len(self.inbuf) < 4:
                return
            length = self.inbuf[2] | (self.inbuf[3] << 8)
            if len(self.inbuf) < 5 + length:
                return
            frame = bytes(self.inbuf[1:5 + length])
            del self.inbuf[:5 + length]
            cmd, payload, crc = frame[0], frame[3:-1], frame[-1]
            self.frames[cmd] = self.frames.get(cmd, 0) + 1
            if mh.crc8(frame[:-1]) != crc:
                if self._is_picture(cmd):   # it is drawn while it arrives
                    self._blit(cmd, payload)
                self._reply(cmd, ST_CRC)
                continue
            if self.bootloader:
                self._boot(cmd, payload)
            else:
                self._firmware(cmd, payload)

    @staticmethod
    def _rect_ok(x, y, w, h):
        return w and h and x + w <= mh.WIDTH and y + h <= mh.HEIGHT

    def _is_picture(self, cmd):
        return not self.bootloader and (cmd in (mh.CMD_BLIT, mh.CMD_BLIT_RLE)
                                        or cmd == mh.CMD_BLIT_PAL and self.pal)

    def _blit(self, cmd, p):
        """Returns the status. Like the display it draws the pixels before a
        fault, and never more than fit into the rectangle."""
        if len(p) < 8:
            return ST_ARGS
        x, y, w, h = struct.unpack_from("<4H", p)
        if not self._rect_ok(x, y, w, h):
            return ST_ARGS
        data = bytes(p[8:])
        whole = True
        if cmd == mh.CMD_BLIT:
            px = np.frombuffer(data[:len(data) // 2 * 2], "<u2")
            whole = len(data) % 2 == 0
        elif cmd == mh.CMD_BLIT_PAL:
            px = self._pal_decode(data)
            if px is None:
                px, whole = self._pal_decode(data, part=True), False
        else:
            runs = np.frombuffer(data[:len(data) // 3 * 3],
                                 np.dtype([("n", "u1"), ("c", "<u2")]))
            px = np.repeat(runs["c"], runs["n"].astype(np.int64) + 1)
            whole = len(data) % 3 == 0
            if len(px) != w * h:
                self.rle_pixel_errors += 1
        n = min(len(px), w * h)
        win = self.fb[y:y + h, x:x + w].reshape(-1).copy()
        win[:n] = px[:n]
        self.fb[y:y + h, x:x + w] = win.reshape(h, w)
        return ST_OK if whole and len(px) == w * h else ST_ARGS

    @staticmethod
    def _pal_decode(d, part=False):
        """Reference decoder for BLIT_PAL (see docs/protocol.md); None if
        the stream is malformed, or with part=True the pixels before that."""
        if not d or d[0] > 128 or len(d) < 1 + 2 * d[0]:
            return np.array([], np.uint16) if part else None
        n = d[0]
        pal = struct.unpack_from("<%dH" % n, d, 1)
        i, last, out = 1 + 2 * n, 0, []
        while i < len(d):
            b = d[i]
            if b < 0x80:
                if b >= n:
                    break
                last = pal[b]
                out.append(last)
                i += 1
            elif b < 0xC0:
                out += [last] * ((b & 0x3F) + 1)
                i += 1
            elif b < 0xE0 and i + 1 < len(d):
                out += [last] * ((((b & 0x1F) << 8) | d[i + 1]) + 1)
                i += 2
            elif b == 0xFF and i + 2 < len(d):
                last = d[i + 1] | d[i + 2] << 8
                out.append(last)
                i += 3
            else:
                break
        return np.array(out, np.uint16) if i == len(d) or part else None

    def _touch(self):
        s = self.touch_script
        if s is None:
            return (False, 0, 0)
        if callable(s):
            return s()
        try:
            return next(s)
        except StopIteration:
            self.touch_script = None
            return (False, 0, 0)

    def _firmware(self, cmd, p):
        if self._is_picture(cmd):
            self._reply(cmd, self._blit(cmd, p))
        elif cmd == mh.CMD_PING:
            flags = 1 | (8 if self.usb else 0) | (mh.FLAG_PAL if self.pal else 0) \
                | (mh.FLAG_TONE if self.tone else 0) | (mh.FLAG_HANG if self.hang else 0)
            self.hang = False
            self._reply(cmd, ST_OK, self.fw_name.encode() + b"\0" + bytes([flags]))
        elif cmd == mh.CMD_FILL:
            if len(p) != 10:
                return self._reply(cmd, ST_ARGS)
            x, y, w, h, c = struct.unpack("<5H", p)
            if not self._rect_ok(x, y, w, h):
                return self._reply(cmd, ST_ARGS)
            self.fb[y:y + h, x:x + w] = c
            self._reply(cmd, ST_OK)
        elif cmd == mh.CMD_TOUCH:
            pressed, a, b = self._touch()
            self._reply(cmd, ST_OK, struct.pack("<BHH", int(pressed), a, b))
        elif cmd == mh.CMD_BEEP:
            if len(p) != 4:
                return self._reply(cmd, ST_ARGS)
            ms, hz = struct.unpack("<2H", p)
            if ms:
                low, high = self.BEEP_HZ
                self.beeps.append((min(ms, self.BEEP_MS), min(max(hz or 2700, low), high)))
            self._reply(cmd, ST_OK)
        elif cmd == mh.CMD_TEXT:
            if not 10 <= len(p) <= 60:
                return self._reply(cmd, ST_ARGS)
            x, y, scale = struct.unpack_from("<HHB", p)
            if not self._rect_ok(x, y, 1, 8 * scale):
                return self._reply(cmd, ST_ARGS)
            s = p[9:].split(b"\0")[0].decode("ascii", "replace").replace("\ufffd", "?")
            s = s[:(mh.WIDTH - x) // (6 * scale)]       # what fits into the line
            self.texts.append((x, y, s))
            self._reply(cmd, ST_OK, struct.pack("<H", x + 6 * scale * len(s)))
        elif cmd == mh.CMD_RAW:
            self._reply(cmd, ST_OK if 1 <= len(p) <= 64 else ST_ARGS)
        elif cmd == mh.CMD_BOOTLOADER:
            if len(p) > 64:
                return self._reply(cmd, ST_ARGS)
            self._reply(cmd, ST_OK)
            self.bootloader = True
            self.hang = False               # the next start is an ordinary one
        else:
            self._reply(cmd, ST_UNKNOWN)

    def _app_valid(self):
        sp, pc = struct.unpack_from("<II", self.aprom)
        return 0x20000000 < sp <= 0x20001000 and pc & 1 and pc < mh.APROM_SIZE

    def _boot(self, cmd, p):
        addr = struct.unpack_from("<I", p)[0] if len(p) >= 4 else 0
        size = mh.APROM_SIZE
        if cmd == mh.CMD_PING:
            flags = 4 | 1 | (mh.FLAG_RESCUE if self.rescue else 0)
            self._reply(cmd, ST_OK, self.bl_name.encode() + b"\0" + bytes([flags]))
        elif cmd == mh.CMD_BOOTLOADER:
            self._reply(cmd, ST_OK)
        elif cmd == mh.CMD_ERASE:
            n = struct.unpack_from("<I", p, 4)[0] if len(p) == 8 else 0
            if not n or addr % mh.FLASH_PAGE or addr >= size or n > size - addr:
                return self._reply(cmd, ST_ARGS)
            end = addr + -(-n // mh.FLASH_PAGE) * mh.FLASH_PAGE
            self.aprom[addr:end] = b"\xff" * (end - addr)
            self._reply(cmd, ST_OK)
        elif cmd == mh.CMD_WRITE:
            n = len(p) - 4
            if len(p) < 8 or n % 4 or addr % 4 or addr >= size or n > size - addr:
                return self._reply(cmd, ST_ARGS)
            for i in range(n):          # flash can only clear bits
                self.aprom[addr + i] &= p[4 + i]
            self._reply(cmd, ST_OK)
        elif cmd == mh.CMD_READ:
            n = struct.unpack_from("<H", p, 4)[0] if len(p) == 6 else 0
            if not n or n > 256 or n % 4 or addr % 4 or addr >= size or n > size - addr:
                return self._reply(cmd, ST_ARGS)
            self._reply(cmd, ST_OK, bytes(self.aprom[addr:addr + n]))
        elif cmd == mh.CMD_RUN:
            if not self._app_valid():
                return self._reply(cmd, ST_ARGS)
            self._reply(cmd, ST_OK)
            self.bootloader = self.rescue = False
        else:
            self._reply(cmd, ST_UNKNOWN)
