# Sounds for the MEL007 display: beeps that Klipper macros ask for and a tune
# at the end of a print. Made for the bridge, mel007_screen.py.
#
# Moonraker offers its API on a Unix socket: JSON-RPC 2.0 in UTF-8, every
# message ends with the byte 0x03. The standard library is enough for that.
#
# This file may be distributed under the terms of the GNU GPLv3 license.
"""What the bridge has to do:

    tones = Tones(clicks=True, tunes=True, log=log)
    moonraker = MoonrakerClient(DEFAULT_SOCKET, tones.event, log=log)
    moonraker.start()               # once: it connects again by itself

    tones.reset(dev.tone)           # after each connection to the display
    tones.click()                   # when a finger touches the screen
    tone = tones.next()             # on each turn of the loop
    if tone:
        dev.beep(*tone)             # (ms, Hz); the display answers at once
    tones.reset(False)              # when the connection to the display ends

    moonraker.stop()                # at the end
"""
import collections
import json
import os
import socket
import threading
import time

DEFAULT_SOCKET = "~/printer_data/comms/moonraker.sock"
AGENT = "mel007"                # our name in Moonraker's list of agents
METHOD = "mel007_beep"          # the remote method that Klipper macros call
URL = "https://github.com/Hohlmann13/anycubic-i3-mega-tft-open-firmware"
ETX = b"\x03"
MAX_MESSAGE = 65536             # bytes; everything that matters here is short
ANSWER_TIMEOUT = 30             # s; Moonraker itself gives Klipper up to 20 s
# s between two attempts to connect. A Moonraker that stops cuts all connections
# but may take new ones for another 2 s. Such a new one would live on, and with
# Python 3.12.1 or newer Moonraker would wait for its end: a restart that hangs.
RETRY_MIN, RETRY_MAX = 5, 30
CANCEL_TIME = 30                # s from an error to the end of CANCEL_PRINT
NEVER = float("-inf")           # a time that is not close to any other

MAX_TONES = 64                  # that wait to be played
MAX_MS = 2000                   # limits of the display, see docs/protocol.md
MIN_HZ, MAX_HZ = 100, 5000
GAP = 0.01                      # s of silence between two tones
CLICK = (10, 2700)              # (ms, Hz)
TUNES = {
    "complete": ((100, 1568), (100, 2093), (100, 2637), (300, 3136)),
    "failed": ((300, 2093), (300, 1568), (700, 1047)),
}


def changes_only(log):
    """log() for something that may repeat itself for hours: the same text, or
    any text about the same topic, is logged only once in a row."""
    last = None

    def say(text, topic=None):
        nonlocal last
        if (topic or text) != last:
            last = topic or text
            try:
                log(text)
            except Exception:       # stdout is gone: no reason to be silent
                pass
    return say


def dig(data, *keys):
    """data[key][key]..., or None if something is missing or of another type:
    messages come from outside."""
    for key in keys:
        try:
            data = data[key]
        except (LookupError, TypeError):
            return None
    return data


def clamp(value, low, high):
    return int(max(low, min(high, value)))


def connect_unix(path):
    """How MoonrakerClient connects; the tests give it another function."""
    if not hasattr(socket, "AF_UNIX"):      # Python on Windows
        raise OSError("no Unix sockets on this system")
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(ANSWER_TIMEOUT)
        sock.connect(os.path.expanduser(path))
    except BaseException:
        sock.close()
        raise
    return sock


class Refused(Exception):
    """Moonraker answered a request with an error."""

    def __init__(self, method, error):
        super().__init__("%s: %s" % (method, dig(error, "message")))
        self.code = dig(error, "code")


class MoonrakerClient:
    """A thread that stays connected to Moonraker and calls
    on_event(kind, params) for everything that may make a sound:

      "beep"      a macro has called METHOD; params as they came
      "complete"  a print is finished
      "failed"    a print ended with an error, or Klipper shut down or went
                  away while it was printing or paused; but nothing if the
                  user cancels a print

    on_event() runs in this thread. Moonraker may be missing, start later or
    restart. An empty path switches everything off."""

    def __init__(self, path, on_event, log=print, connect=connect_unix):
        self._path, self._on_event = path, on_event
        self._say, self._connect = changes_only(log), connect
        self._stopping = threading.Event()
        self._thread = None
        self._sock = None
        self._buf = b""
        self._id = 0
        self._retry = RETRY_MIN
        self._subscribe_now = False
        # State of the print, None while it does not count: until Klipper is
        # ready, and again as soon as it shuts down. Klipper turns "printing"
        # into "paused" or "error" after that, and then it restarts: one
        # failed print, not three.
        self._print_state = None
        # When there was an error message, and when a print was cancelled
        self._error_at = self._cancelled_at = NEVER

    def start(self):
        if self._path:
            self._thread = threading.Thread(target=self._run, daemon=True,
                                            name="moonraker")
            self._thread.start()

    def stop(self):
        """Ends the connection and the thread, whatever it is waiting for."""
        self._stopping.set()
        sock = self._sock
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)     # wakes up recv()
            except OSError:
                pass                                # closed already
        if self._thread is not None:
            self._thread.join(2)

    # ---- everything below runs in the thread ----

    def _run(self):
        while not self._stopping.is_set():
            try:
                self._talk()
            except Exception as e:      # any: sounds must come back by themselves
                if not self._stopping.is_set():
                    # While Moonraker is not running, the reason changes from
                    # "closed" to "refused" or "no such file": logged once
                    away = isinstance(e, (ConnectionError, FileNotFoundError))
                    # mel007_record.py does not count the first text as an
                    # error of the bridge. Anything else is a bug and has to.
                    what = ("no connection to Moonraker at %s" % self._path
                            if isinstance(e, (OSError, Refused)) else
                            "a bug in the connection to Moonraker")
                    self._say("%s (%s: %s), trying again" % (what, type(e).__name__, e),
                              "away" if away else None)
            self._sleep(self._retry)
            self._retry = min(2 * self._retry, RETRY_MAX)

    def _sleep(self, seconds):
        self._stopping.wait(seconds)

    def _talk(self):
        """One connection. It ends with an exception."""
        sock = self._connect(self._path)
        try:
            self._sock, self._buf, self._print_state = sock, b"", None
            if self._stopping.is_set():     # stop() did not see this socket
                return
            self._call("server.connection.identify", {
                "client_name": AGENT, "type": "agent", "url": URL,
                "version": "1"})            # of METHOD and its parameters
            # Moonraker passes this on to Klipper, also when that restarts
            self._call("connection.register_remote_method", {"method_name": METHOD})
            self._watch_print()
            self._say("connected to Moonraker")
            self._retry = RETRY_MIN
            while True:
                if self._subscribe_now:
                    self._watch_print()
                else:
                    self._handle(self._receive())
        finally:
            self._sock = None
            sock.close()

    def _call(self, method, params):
        """Sends a request and returns the result. Other messages that come
        before the answer are handled as usual."""
        self._id += 1
        self._send({"method": method, "params": params, "id": self._id})
        deadline = time.monotonic() + ANSWER_TIMEOUT
        while True:
            msg = self._receive(deadline)
            if "method" in msg or msg.get("id") != self._id:
                self._handle(msg)
            elif "error" in msg:
                raise Refused(method, msg["error"])
            else:
                return msg.get("result")

    def _send(self, msg):
        self._sock.settimeout(ANSWER_TIMEOUT)
        self._sock.sendall(json.dumps(dict(msg, jsonrpc="2.0")).encode() + ETX)

    def _receive(self, deadline=None):
        """The next message. Everything that is no JSON object is skipped."""
        while True:
            raw, end, rest = self._buf.partition(ETX)
            if end:
                self._buf = rest
                try:
                    msg = json.loads(raw)
                except (ValueError, RecursionError):
                    continue
                if isinstance(msg, dict):
                    return msg
                continue
            if len(raw) > MAX_MESSAGE:
                # Some long list for other clients. Do not collect it: with
                # this in front the rest of it is no JSON and gets skipped.
                self._buf = b"!"
            self._sock.settimeout(None if deadline is None else
                                  max(0.001, deadline - time.monotonic()))
            data = self._sock.recv(65536)
            if not data:
                raise ConnectionError("closed by Moonraker")
            self._buf += data

    def _handle(self, msg):
        """A message that does not answer a request of ours."""
        method = msg.get("method")
        if method == METHOD:
            self._on_event("beep", msg.get("params", {}))
        elif method == "notify_status_update":
            self._print_changed(dig(msg, "params", 0, "print_stats", "state"))
        elif method == "notify_gcode_response":
            if str(dig(msg, "params", 0)).startswith("!!"):     # an error
                self._error_at = time.monotonic()
                self._check_cancelled()
        elif method == "notify_klippy_ready":
            self._subscribe_now = True      # the old one ended with the restart
        elif method in ("notify_klippy_shutdown", "notify_klippy_disconnected"):
            if self._print_state in ("printing", "paused"):
                self._failed()
            self._print_state = None
        if method is not None and "id" in msg:
            # Called by another client (server.extensions.request), which
            # waits for an answer. Calls from Klipper have no id.
            answer = ({"result": "ok"} if method == METHOD else
                      {"error": {"code": -32601, "message": "Method not found"}})
            self._send(dict(answer, id=msg["id"]))

    def _watch_print(self):
        """Subscribes to the state of the print. The present state is no news:
        no sound for a print that ended before."""
        self._subscribe_now = False         # may be set again during the call
        self._print_state = None
        try:
            result = self._call("printer.objects.subscribe", {"objects": {
                "print_stats": ["state"], "webhooks": ["state"]}})
        except Refused as e:
            if e.code in (503, -32601):     # no Klipper yet, or not ready:
                return                      # notify_klippy_ready will follow
            raise
        # webhooks is Klipper itself. A print that is "paused" because Klipper
        # has shut down is over.
        if dig(result, "status", "webhooks", "state") == "ready":
            self._print_state = dig(result, "status", "print_stats", "state")

    def _print_changed(self, state):
        before = self._print_state
        if before is None or state in (None, before):
            return
        self._print_state = state
        if state == "complete":
            self._on_event("complete", {})
        elif state == "error":
            self._failed()
        elif state == "cancelled" and before != "paused":
            self._cancelled_at = time.monotonic()
            self._check_cancelled()

    def _check_cancelled(self):
        """After an error in the file Klipper runs on_error_gcode. The usual
        configurations of Mainsail and Fluidd have CANCEL_PRINT there, and then
        the state is "cancelled", not "error". Only the error message tells it
        from a print that the user cancels. It is sent first, but Moonraker may
        turn the two around if they are close together. A paused print cannot
        fail like this: nothing is read from the file."""
        if -1 < self._cancelled_at - self._error_at < CANCEL_TIME:
            self._failed()

    def _failed(self):
        self._error_at = self._cancelled_at = NEVER     # used up
        self._on_event("failed", {})


class Tones:
    """Decides what the display plays, and when: one tone after the other,
    because the display drops a running tone when the next one arrives. Has no
    thread and never waits; the bridge asks next() on every turn of its loop.

    event() may be called by another thread. That needs no lock: a deque
    allows adding from any thread, and only the bridge takes tones out."""

    def __init__(self, clicks=False, tunes=False, log=print, clock=time.monotonic):
        self._clicks, self._tunes = clicks, tunes
        self._say, self._clock = changes_only(log), clock
        self._on = False
        self._queue = collections.deque()   # (ms, Hz), 0 Hz is a pause
        self._free_at = 0                   # when the last tone has ended

    def reset(self, on):
        """A new connection to the display, or the end of one (on=False): tones
        from before would come too late. on: the display plays in the
        background (FLAG_TONE); without that every tone would hold up the
        picture, so there are none."""
        self._on = bool(on)
        self._queue.clear()
        self._free_at = 0

    def next(self):
        """The tone to start now as (ms, Hz), or None."""
        if not self._queue:                 # nearly always: must cost nothing
            return None
        now = self._clock()
        if now < self._free_at:
            return None
        ms, hz = self._queue.popleft()
        self._free_at = now + ms / 1000 + GAP
        return (ms, hz) if hz else None     # a pause only takes its time

    def click(self):
        """The screen was touched. No click while something else plays."""
        if self._clicks and not self._queue and self._clock() >= self._free_at:
            self._add(*CLICK)

    def event(self, kind, params):
        """What MoonrakerClient reports."""
        if kind == "beep":
            self._beep(params)
        elif self._tunes:
            for tone in TUNES[kind]:
                self._add(*tone)

    def _beep(self, params):
        """Parameters of METHOD: frequency in Hz (0 or less is a pause, as with
        M300 S0 in Marlin) and duration in ms, both optional."""
        try:
            hz = float(params.get("frequency", 1000))
            ms = float(params.get("duration", 100))
        except (AttributeError, TypeError, ValueError, OverflowError):
            self._say("beep ignored, wrong parameters: %.80r" % (params,))
            return
        if ms > 0:
            self._add(clamp(ms, 1, MAX_MS), clamp(hz, MIN_HZ, MAX_HZ) if hz > 0 else 0)

    def _add(self, ms, hz):
        if not self._on:
            return
        if len(self._queue) < MAX_TONES:
            self._queue.append((ms, hz))
        else:
            self._say("more than %d tones are waiting, the rest is dropped" % MAX_TONES)
