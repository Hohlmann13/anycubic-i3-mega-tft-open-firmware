# Offline tests for the sounds: pi/mel007_moonraker.py and pi/mel007_macros.cfg
# against a simulated Moonraker and the simulated display. No Klipper needed.
#
#   python -m unittest discover -s tests -v
import configparser
import json
import os
import queue
import re
import socket
import sys
import tempfile
import threading
import types
import unittest
from unittest import mock

try:
    import jinja2
except ImportError:
    jinja2 = None

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, os.path.join(ROOT, "pi"))

import mel007_host as mh        # noqa: E402
import mel007_moonraker as mm   # noqa: E402
from mel007_sim import Mel007Sim  # noqa: E402

IDENTIFY = "server.connection.identify"
REGISTER = "connection.register_remote_method"
SUBSCRIBE = "printer.objects.subscribe"
HANDSHAKE = [IDENTIFY, REGISTER, SUBSCRIBE]
LONG = 5        # s until a test gives up; if all is well nothing waits for it


def message(method, params=None, **more):
    """As Moonraker sends it: no "params" if there are none."""
    msg = dict(more, jsonrpc="2.0", method=method)
    if params:
        msg["params"] = params
    return json.dumps(msg).encode() + b"\x03"


class SimError(Exception):
    """(code, message) of an error answer."""


class SimConnection:
    def __init__(self, sock):
        self.sock = sock
        self.identified = False
        self.objects = {}           # what it has subscribed to


class SimMoonraker:
    """Moonraker with Klipper behind it, as a client on the Unix socket sees
    them (written after extensions.py, websockets.py and klippy_connection.py
    of Moonraker). connect() takes the place of connect_unix()."""

    def __init__(self, klipper="ready", state="standby"):
        self.klipper = klipper      # state of Klipper, or "gone" (not connected)
        #                             or "new" (Moonraker does not know it yet)
        self.state = state          # state of the print
        self.failures = []          # the next attempts to connect end with these
        self.errors = {}            # method: [(code, message), ...] to begin with
        self.mute = ()              # methods that get no answer
        self.meanwhile = {}         # method: called once just before the answer
        self.sockets = []           # what to make of the next sockets (Crumbs ...)
        self.requests = queue.Queue()   # (method, params), after the answer
        self.answers = queue.Queue()    # to requests that came from here
        self.closed = queue.Queue()     # connections
        self.connections = []
        self.agents = {}            # name: connection
        self.methods = {}           # remote method: connection
        self._lock = threading.RLock()

    def connect(self, path):
        if self.failures:
            raise self.failures.pop(0)
        ours, theirs = socket.socketpair()
        conn = SimConnection(ours)
        with self._lock:
            self.connections.append(conn)
        threading.Thread(target=self._serve, args=(conn,), daemon=True).start()
        return self.sockets.pop(0)(theirs) if self.sockets else theirs

    def _serve(self, conn):
        buf = b""
        try:
            while True:
                data = conn.sock.recv(4096)
                if not data:
                    break
                *messages, buf = (buf + data).split(b"\x03")
                for raw in messages:
                    self._message(conn, json.loads(raw))
        except OSError:
            pass
        self._close(conn)

    def _close(self, conn):
        with self._lock:
            if conn not in self.connections:
                return
            self.connections.remove(conn)
            for names in (self.agents, self.methods):
                for name in [n for n in names if names[n] is conn]:
                    del names[name]
            try:
                conn.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            conn.sock.close()
        self.closed.put(conn)

    def _message(self, conn, msg):
        if "method" not in msg:
            self.answers.put(msg)
            return
        method, params = msg["method"], msg.get("params", {})
        with self._lock:
            try:
                if msg.get("jsonrpc") != "2.0":
                    raise SimError(-32600, "Invalid Request")
                if self.errors.get(method):
                    raise SimError(*self.errors[method].pop(0))
                answer = {"result": self._request(conn, method, params)}
            except SimError as e:
                answer = {"error": {"code": e.args[0], "message": e.args[1]}}
            self.meanwhile.pop(method, lambda: None)()
            if method not in self.mute:
                answer.update(jsonrpc="2.0", id=msg["id"])
                conn.sock.sendall(json.dumps(answer).encode() + b"\x03")
        self.requests.put((method, params))

    def _request(self, conn, method, params):
        if method == IDENTIFY:
            if conn.identified:
                raise SimError(400, "Connection already identified")
            for name in ("client_name", "version", "type", "url"):
                if not isinstance(params.get(name), str):
                    raise SimError(400, "No data for argument: %s" % name)
            conn.identified = True      # stays so if the name is refused
            if params["type"] == "agent":
                if params["client_name"] in self.agents:
                    raise SimError(400, "Agent '%s' already registered and connected'"
                                   % params["client_name"])
                self.agents[params["client_name"]] = conn
            return {"connection_id": 1730367696}
        if method == REGISTER:
            if conn not in self.agents.values():
                raise SimError(400, "Only connections of the 'agent' type can "
                               "register methods")
            self.methods[params["method_name"]] = conn
            return "ok"
        if method == SUBSCRIBE:
            if self.klipper == "gone":
                raise SimError(503, "Klippy Host not connected")
            if self.klipper == "new":
                raise SimError(-32601, "Method not found")
            conn.objects = params["objects"]
            return {"eventtime": 578243.578, "status": self._pruned(conn, {
                "print_stats": {"state": self.state, "filename": "part.gcode"},
                "webhooks": {"state": self.klipper, "state_message": "..."}})}
        raise SimError(-32601, "Method not found")

    @staticmethod
    def _pruned(conn, status):
        return {name: {k: v for k, v in status[name].items() if k in fields}
                for name, fields in conn.objects.items() if name in status}

    # ---- what the tests let happen ----

    def send(self, data):
        with self._lock:
            for conn in self.connections:
                conn.sock.sendall(data)

    def call(self, **params):
        """A macro calls the remote method."""
        with self._lock:
            self.methods[mm.METHOD].sock.sendall(message(mm.METHOD, params))

    def respond(self, text):
        """Klipper writes something to the console."""
        self.send(message("notify_gcode_response", [text]))

    def set_print(self, state):
        self.state = state
        self._update({"print_stats": {"state": state}})

    def set_klipper(self, klipper):
        with self._lock:
            self.klipper = klipper
            if klipper == "ready":
                self.state = "standby"
                self.send(message("notify_klippy_ready"))
            elif klipper == "shutdown":
                self._update({"webhooks": {"state": "shutdown"}})
                self.send(message("notify_klippy_shutdown"))
            elif klipper == "gone":
                for conn in self.connections:
                    conn.objects = {}
                self.send(message("notify_klippy_disconnected"))

    def _update(self, status):
        with self._lock:
            for conn in self.connections:
                pruned = self._pruned(conn, status)
                if any(pruned.values()):
                    conn.sock.sendall(message("notify_status_update", [pruned, 578250.1]))

    def drop(self):
        for conn in list(self.connections):
            self._close(conn)


def no_file():
    return FileNotFoundError(2, "No such file or directory")


class Clock:
    def __init__(self):
        self.ms = 5000

    def __call__(self):
        return self.ms / 1000


class Crumbs:
    """A socket that gives away only one byte at a time."""

    def __init__(self, sock):
        self._sock = sock

    def recv(self, size):
        return self._sock.recv(1)

    def __getattr__(self, name):
        return getattr(self._sock, name)


class LostRequest(Crumbs):
    """A socket that loses a request. Instead of the answer there comes another
    message every second (of the clock)."""

    def __init__(self, sock, method, clock):
        super().__init__(sock)
        self._method, self._clock = method.encode(), clock
        self._timeout, self._lost = None, False

    def sendall(self, data):
        if self._method in data:
            self._lost = True
        else:
            self._sock.sendall(data)

    def settimeout(self, seconds):
        self._timeout = seconds
        self._sock.settimeout(seconds)

    def recv(self, size):
        if not self._lost:
            return self._sock.recv(size)
        if self._timeout < 1:           # a TypeError if it would wait forever
            raise TimeoutError("timed out")
        self._clock.ms += 1000
        return message("notify_proc_stat_update", [{}])


class Client(mm.MoonrakerClient):
    """Notes how long it would wait before the next attempt, but goes on."""

    def __init__(self, *args, **kw):
        super().__init__(*args, **kw)
        self.delays = []

    def _sleep(self, seconds):
        self.delays.append(seconds)
        super()._sleep(0.001)


class ClientCase(unittest.TestCase):
    def connect(self, moonraker, log=None):
        self.moonraker = moonraker
        self.events, self.log = queue.Queue(), []
        self.client = Client("~/moonraker.sock", self.on_event, log or self.log.append,
                             moonraker.connect)
        self.addCleanup(self.client.stop)
        self.client.start()

    def on_event(self, kind, params):
        self.events.put((kind, params))

    def expect(self, requests):
        """The client's next requests; all of them have their answers then."""
        self.assertEqual([self.moonraker.requests.get(timeout=LONG)[0] for _ in requests],
                         requests)

    def start(self, *args):
        self.connect(SimMoonraker(*args))
        self.expect(HANDSHAKE)

    def new_events(self):
        """All events up to now: a last beep shows that there are no more."""
        self.moonraker.call(last=True)
        return list(iter(lambda: self.events.get(timeout=LONG), ("beep", {"last": True})))

    def run_steps(self, steps, clock=None):
        """New states of the print and, in capitals, of Klipper; "!!" is an
        error message, "//" any other one, "+5" lets 5 s of the clock pass.
        Returns the kinds of the events."""
        events = []
        for step in steps.split():
            if step in ("!!", "//"):
                self.moonraker.respond(step + " Must home axis first")
            elif step[0] == "+":
                events += self.new_events()     # the client is up to date now
                clock.ms += 1000 * int(step)
            elif step.isupper():
                self.moonraker.set_klipper(step.lower())
                if step == "READY":
                    self.expect([SUBSCRIBE])
            else:
                self.moonraker.set_print(step)
        return " ".join(kind for kind, _ in events + self.new_events())


class ConnectionTest(ClientCase):
    def test_handshake(self):
        self.connect(SimMoonraker())
        requests = [self.moonraker.requests.get(timeout=LONG) for _ in HANDSHAKE]
        self.assertEqual([method for method, _ in requests], HANDSHAKE)
        self.assertEqual(requests[0][1]["type"], "agent")
        self.assertEqual(requests[1][1], {"method_name": "mel007_beep"})
        self.assertEqual(self.new_events(), [])
        self.assertEqual(self.log, ["connected to Moonraker"])

    def test_quiet_connection(self):
        """It may be quiet for hours: no timeout remains from the handshake."""
        self.start()
        for _ in range(2):      # the first beep may come together with an answer
            self.assertEqual(self.new_events(), [])
        self.assertIsNone(self.client._sock.gettimeout())

    def test_beep_calls(self):
        self.start()
        self.moonraker.call(frequency=440, duration=200)
        self.moonraker.call()
        self.moonraker.call(frequency="abc", other=[1.5, None])
        self.assertEqual(self.new_events(), [
            ("beep", {"frequency": 440, "duration": 200}),
            ("beep", {}),
            ("beep", {"frequency": "abc", "other": [1.5, None]})])

    def test_many_messages_in_one_packet(self):
        self.start()
        self.moonraker.send(b"".join(
            message(mm.METHOD, {"n": n}) + message("notify_proc_stat_update", [{}])
            for n in range(50)))
        self.assertEqual(self.new_events(), [("beep", {"n": n}) for n in range(50)])

    def test_messages_in_pieces(self):
        moonraker = SimMoonraker()
        moonraker.sockets = [Crumbs]
        self.connect(moonraker)
        self.expect(HANDSHAKE)
        text = '{"jsonrpc": "2.0", "method": "notify_gcode_response", "params": ["21 \u00b0C"]}'
        moonraker.send(text.encode() + b"\x03")
        moonraker.call(frequency=440)
        moonraker.set_print("complete")
        self.assertEqual(self.new_events(), [("beep", {"frequency": 440}), ("complete", {})])

    def test_garbage(self):
        self.start()
        update = b'{"method": "notify_status_update", "params": %s}'
        for raw in (b"", b"hello", b"\xff\xfe\x00\x80", b"null", b"17", b'"text"', b"[1, 2]",
                    b"{", b'{"method": "mel007_beep"', b"[" * 50000, b"1" * 5000, b'{"a": NaN}',
                    b"{}", b'{"id": 1}', b'{"id": 1, "result": {}}', b'{"id": {}, "error": 5}',
                    b'{"method": null}', b'{"method": ["notify_klippy_ready"]}',
                    b'{"method": "notify_status_update"}', update % b"[]", update % b'{"0": 1}',
                    update % b"[null, 1.5]", update % b'[{"print_stats": "error"}]',
                    update % b'[{"print_stats": {}}]',
                    update % b'[{"print_stats": {"state": null}}]',
                    b'{"method": "notify_gcode_response"}',
                    b'{"method": "notify_gcode_response", "params": [null]}'):
            with self.subTest(raw=raw[:60]):
                self.moonraker.send(raw + b"\x03")
                self.assertEqual(self.new_events(), [])
        self.assertEqual(self.run_steps("complete"), "complete")
        self.assertEqual(self.client.delays, [])        # still the same connection
        self.assertTrue(self.moonraker.answers.empty())

    def test_endless_message_is_not_collected(self):
        self.start()
        self.moonraker.send(b" " * 300000 + message(mm.METHOD))
        self.assertEqual(self.new_events(), [])
        self.assertEqual(self.client.delays, [])

    def test_call_from_another_client_is_answered(self):
        """Moonraker would wait for this answer forever."""
        self.start()
        self.moonraker.call(n=1)                # from Klipper: wants no answer
        self.moonraker.send(message(mm.METHOD, {"n": 2}, id=7))
        self.moonraker.send(message("other_method", id=8))
        self.assertEqual(self.moonraker.answers.get(timeout=LONG),
                         {"jsonrpc": "2.0", "id": 7, "result": "ok"})
        answer = self.moonraker.answers.get(timeout=LONG)
        self.assertEqual((answer["id"], answer["error"]["code"]), (8, -32601))
        self.assertEqual(self.new_events(), [("beep", {"n": 1}), ("beep", {"n": 2})])

    def test_messages_before_an_answer(self):
        """They are not lost and not taken for the answer."""
        moonraker = SimMoonraker()
        moonraker.meanwhile = {
            REGISTER: lambda: moonraker.call(n=1),
            SUBSCRIBE: lambda: moonraker.send(
                message(mm.METHOD, {"n": 2}, id=3) + b'{"id": null, "error": {"code": 503}}\x03')}
        self.connect(moonraker)
        self.expect(HANDSHAKE)
        self.assertEqual(self.new_events(), [("beep", {"n": 1}), ("beep", {"n": 2})])
        self.assertEqual(self.run_steps("printing complete"), "complete")

    def test_moonraker_starts_later_and_restarts(self):
        moonraker = SimMoonraker()
        moonraker.failures = [no_file() for _ in range(6)]
        self.connect(moonraker)
        self.expect(HANDSHAKE)
        self.assertEqual(self.new_events(), [])
        self.assertEqual(self.client.delays, [5, 10, 20, 30, 30, 30])
        self.assertEqual(self.log, [
            "no connection to Moonraker at ~/moonraker.sock (FileNotFoundError: "
            "[Errno 2] No such file or directory), trying again",
            "connected to Moonraker"])
        moonraker.failures = [ConnectionRefusedError(111, "Connection refused"), no_file(),
                              ConnectionRefusedError(111, "Connection refused")]
        moonraker.send(b'{"half a mess')
        moonraker.drop()
        self.expect(HANDSHAKE)
        moonraker.call(n=1)
        self.assertEqual(self.new_events(), [("beep", {"n": 1})])
        self.assertEqual(self.client.delays[6:], [5, 10, 20, 30])
        # one restart, one line, though the reasons differ
        self.assertEqual(self.log[2:], [
            "no connection to Moonraker at ~/moonraker.sock (ConnectionError: "
            "closed by Moonraker), trying again",
            "connected to Moonraker"])

    def test_reason_that_needs_help(self):
        """It is logged even if Moonraker was just not running before."""
        moonraker = SimMoonraker()
        moonraker.failures = [no_file(), no_file()] + [PermissionError("not allowed")] * 2
        self.connect(moonraker)
        self.expect(HANDSHAKE)
        self.assertEqual(self.new_events(), [])
        self.assertEqual([line.partition("(")[2][:17] for line in self.log],
                         ["FileNotFoundError", "PermissionError: ", ""])

    def test_log_that_fails(self):
        """stdout may be closed, or may not know a character: no reason to end."""
        moonraker, log = SimMoonraker(), mock.Mock(side_effect=BrokenPipeError)
        moonraker.failures = [no_file()]
        self.connect(moonraker, log)
        self.expect(HANDSHAKE)
        self.assertEqual(self.new_events(), [])
        self.assertEqual(self.client.delays, [5])
        self.assertEqual(log.call_count, 2)

    def test_error_in_the_callback(self):
        """It costs the connection, but not the thread."""
        def on_event(kind, params):
            if params == {"n": 1}:
                raise RuntimeError("a bug")
            self.events.put((kind, params))

        self.on_event = on_event
        self.start()
        self.moonraker.call(n=1)
        self.expect(HANDSHAKE)
        self.moonraker.call(n=2)
        self.assertEqual(self.new_events(), [("beep", {"n": 2})])
        # not "no connection": mel007_record.py must see it
        self.assertEqual(self.log[1], "a bug in the connection to Moonraker "
                                      "(RuntimeError: a bug), trying again")

    def test_name_in_use(self):
        """A second bridge gets no sounds as long as the first one runs."""
        self.start()
        first = self.client
        self.connect(self.moonraker)
        self.expect([IDENTIFY, IDENTIFY])
        self.assertEqual(len(self.log), 1)
        self.assertIn("already registered", self.log[0])
        first.stop()
        while self.moonraker.requests.get(timeout=LONG)[0] != SUBSCRIBE:
            pass
        self.moonraker.call(n=1)
        self.assertEqual(self.new_events(), [("beep", {"n": 1})])
        self.assertEqual(self.client.delays[:2], [5, 10])
        self.assertEqual(self.log[1:], ["connected to Moonraker"])

    def test_refused_requests(self):
        """Tries again, later each time, and does not fill the log."""
        for requests, error in (
                (HANDSHAKE[:2], (400, "Remote method (mel007_beep) already registered")),
                (HANDSHAKE, (500, "Klippy request timed out"))):
            with self.subTest(error=error):
                moonraker = SimMoonraker()
                moonraker.errors[requests[-1]] = [error] * 4
                self.connect(moonraker)
                self.expect(requests * 4 + HANDSHAKE)
                self.assertEqual(self.new_events(), [])
                self.assertEqual(self.client.delays, [5, 10, 20, 30])
                self.assertEqual(len(self.log), 2)
                self.assertIn(error[1], self.log[0])
                self.assertEqual(self.log[1], "connected to Moonraker")
                self.client.stop()

    def test_no_answer(self):
        for number in range(3):
            with self.subTest(lost=HANDSHAKE[number]):
                self.lose_request(HANDSHAKE[number], HANDSHAKE[:number])

    def lose_request(self, method, before):
        """The client gives up after 30 s, even if other messages keep coming."""
        moonraker, clock = SimMoonraker(), Clock()
        moonraker.sockets = [lambda sock: LostRequest(sock, method, clock)]
        with mock.patch.object(mm, "time", mock.Mock(monotonic=clock)):
            self.connect(moonraker)
            self.expect(before + HANDSHAKE)     # the second connection is good
            self.assertEqual(self.new_events(), [])
            self.assertEqual(clock.ms, 5000 + 30000)
            self.assertEqual(self.client.delays, [5])
            self.client.stop()


class StopTest(ClientCase):
    """stop() ends the thread at once, whatever it is waiting for."""

    def threads(self):
        return [thread for thread in threading.enumerate() if thread.name == "moonraker"]

    def check_stop(self):
        self.assertEqual([thread.daemon for thread in self.threads()], [True])
        self.client.stop()
        self.assertEqual(self.threads(), [])

    def test_waiting_for_a_message(self):
        self.start()
        self.assertEqual(self.new_events(), [])
        self.check_stop()
        self.moonraker.closed.get(timeout=LONG)
        self.assertEqual(self.log, ["connected to Moonraker"])
        self.client.stop()                      # once more does no harm

    def test_waiting_for_an_answer(self):
        moonraker = SimMoonraker()
        moonraker.mute = (IDENTIFY,)
        self.connect(moonraker)
        self.expect([IDENTIFY])
        self.check_stop()
        moonraker.closed.get(timeout=LONG)
        self.assertEqual(self.log, [])

    def test_waiting_for_the_next_attempt(self):
        moonraker, log = SimMoonraker(), queue.Queue()
        moonraker.failures = [no_file()]
        with mock.patch.object(mm, "RETRY_MIN", 60):
            self.client = mm.MoonrakerClient("~/x", None, log.put, moonraker.connect)
        self.client.start()
        self.assertIn("no connection", log.get(timeout=LONG))
        self.check_stop()

    def test_while_connecting(self):
        """stop() cannot see a socket that is just being made."""
        moonraker, connecting, go_on = SimMoonraker(), threading.Event(), threading.Event()

        def connect(path):
            connecting.set()
            go_on.wait(LONG)
            return moonraker.connect(path)

        self.client = mm.MoonrakerClient("~/x", None, print, connect)
        self.client.start()
        connecting.wait(LONG)
        threading.Timer(0.05, go_on.set).start()
        self.check_stop()
        moonraker.closed.get(timeout=LONG)
        self.assertTrue(moonraker.requests.empty())

    def test_switched_off(self):
        client = mm.MoonrakerClient("", None)
        client.start()
        self.assertEqual(self.threads(), [])
        client.stop()


class PrintTest(ClientCase):
    """Once for each finished or failed print, and never for anything else."""

    def test_events(self):
        for steps, expected in (
                ("printing complete", "complete"),
                ("printing paused printing complete standby", "complete"),
                ("printing complete complete", "complete"),
                ("complete", "complete"),       # so short that "printing" was missed
                ("printing complete printing complete", "complete complete"),
                ("printing cancelled", ""),
                ("printing paused cancelled standby", ""),
                ("printing error", "failed"),
                ("printing error printing complete", "failed complete"),
                # Klipper shuts down: at once, not at the restart. Moonraker may
                # report the new state of the print before that or after it
                ("printing SHUTDOWN", "failed"),
                ("printing SHUTDOWN paused GONE READY", "failed"),
                ("printing SHUTDOWN error GONE READY", "failed"),
                ("printing paused SHUTDOWN GONE READY", "failed"),
                ("printing error SHUTDOWN GONE READY", "failed"),
                ("printing SHUTDOWN paused GONE READY printing complete", "failed complete"),
                # Klipper disappears without a shutdown
                ("printing GONE READY", "failed"),
                ("printing paused GONE READY printing cancelled", "failed"),
                # nothing was printing
                ("SHUTDOWN GONE READY", ""),
                ("printing complete SHUTDOWN GONE READY", "complete"),
                ("printing cancelled GONE READY SHUTDOWN", "")):
            with self.subTest(steps=steps):
                self.start()
                self.assertEqual(self.run_steps(steps), expected)
                self.assertEqual(self.client.delays, [])
                self.client.stop()

    def test_cancelled_after_an_error(self):
        """What an error in the file leads to with on_error_gcode: CANCEL_PRINT
        (Mainsail, Fluidd). A print that the user cancels makes no sound."""
        for steps, expected in (
                ("printing !! cancelled", "failed"),
                ("!! cancelled", "failed"),         # so short that "printing" was missed
                ("printing cancelled !!", "failed"),    # turned around by Moonraker
                ("printing !! +29 cancelled", "failed"),    # CANCEL_PRINT parks the head
                ("printing !! +31 cancelled", ""),
                ("printing cancelled +2 !!", ""),
                ("printing // cancelled //", ""),
                ("printing !! complete", "complete"),
                ("printing paused !! cancelled", ""),   # RESUME failed, the user gave up
                ("printing !! error", "failed"),        # the default of Klipper
                # one message is good for one failure
                ("printing !! cancelled !! standby", "failed"),
                ("printing !! cancelled standby printing cancelled", "failed"),
                ("printing !! error standby printing cancelled", "failed"),
                ("printing !! SHUTDOWN GONE READY printing cancelled", "failed"),
                ("printing !! cancelled standby printing !! cancelled", "failed failed")):
            clock = Clock()
            with self.subTest(steps=steps), \
                    mock.patch.object(mm, "time", mock.Mock(monotonic=clock)):
                self.start()
                self.assertEqual(self.run_steps(steps, clock), expected)
                self.assertEqual(self.client.delays, [])
                self.client.stop()

    def test_state_that_is_there_already(self):
        for state in ("standby", "printing", "paused", "complete", "cancelled", "error", None):
            with self.subTest(state=state):
                self.start("ready", state)
                self.assertEqual(self.new_events(), [])
                self.moonraker.drop()
                self.expect(HANDSHAKE)
                self.assertEqual(self.new_events(), [])
                self.client.stop()

    def test_moonraker_restarts_during_a_print(self):
        for steps, expected in (("complete", "complete"), ("SHUTDOWN", "failed")):
            with self.subTest(steps=steps):
                self.start()
                self.assertEqual(self.run_steps("printing"), "")
                self.moonraker.drop()
                self.expect(HANDSHAKE)
                self.assertEqual(self.run_steps(steps), expected)
                self.client.stop()

    def test_klipper_starts_later(self):
        for klipper in ("gone", "new", "startup", "error"):
            with self.subTest(klipper=klipper):
                self.start(klipper)
                self.assertEqual(self.run_steps("READY printing complete"), "complete")
                self.assertEqual(self.client.delays, [])
                self.assertEqual(self.log, ["connected to Moonraker"])
                self.client.stop()

    def test_klipper_had_shut_down_before(self):
        """The print is still "paused", but its restart is no new failure."""
        self.start("shutdown", "paused")
        self.assertEqual(self.run_steps("GONE READY printing complete"), "complete")

    def test_ready_while_subscribing(self):
        """The answer says that Klipper is starting, but it is ready by now."""
        moonraker = SimMoonraker("startup")
        moonraker.meanwhile[SUBSCRIBE] = lambda: moonraker.set_klipper("ready")
        self.connect(moonraker)
        self.expect(HANDSHAKE + [SUBSCRIBE])
        self.assertEqual(self.run_steps("printing complete"), "complete")


class ConnectUnixTest(unittest.TestCase):
    @unittest.skipUnless(hasattr(socket, "AF_UNIX"), "needs Unix sockets")
    def test_real_socket(self):
        with tempfile.TemporaryDirectory() as folder, \
                socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server, \
                mock.patch.dict(os.environ, HOME=folder):
            with self.assertRaises(FileNotFoundError):
                mm.connect_unix("~/moonraker.sock")
            server.bind(os.path.join(folder, "moonraker.sock"))
            server.listen()
            with mm.connect_unix("~/moonraker.sock") as client, server.accept()[0] as conn:
                client.sendall(b"hello")
                self.assertEqual(conn.recv(100), b"hello")

    def test_calls(self):
        """The same on a system without Unix sockets, as far as possible."""
        fake = mock.Mock(AF_UNIX=1)
        sock = fake.socket.return_value
        with mock.patch.object(mm, "socket", fake):
            self.assertIs(mm.connect_unix("~/x"), sock)
            sock.connect.assert_called_once_with(os.path.expanduser("~/x"))
            sock.close.assert_not_called()
            sock.connect.side_effect = FileNotFoundError
            self.assertRaises(FileNotFoundError, mm.connect_unix, "~/x")
            sock.close.assert_called_once_with()

    def test_system_without_unix_sockets(self):
        with mock.patch.object(mm, "socket", types.SimpleNamespace()):
            self.assertRaisesRegex(OSError, "no Unix sockets", mm.connect_unix, "~/x")


class TonesTest(unittest.TestCase):
    def setUp(self):
        self.log, self.clock = [], Clock()
        self.tones = self.make(clicks=True, tunes=True)
        self.tones.reset(True)

    def make(self, **kw):
        return mm.Tones(log=self.log.append, clock=self.clock, **kw)

    def beep(self, *tones):
        for ms, hz in tones:
            self.tones.event("beep", {"duration": ms, "frequency": hz})

    def play(self, seconds=20, turn=20):
        """The loop of the bridge: returns (start in ms, ms, Hz) of each tone."""
        begin, played = self.clock.ms, []
        while self.clock.ms < begin + 1000 * seconds:
            tone = self.tones.next()
            if tone:
                played.append((self.clock.ms - begin,) + tone)
            self.clock.ms += turn
        return played

    def sounds(self, seconds=20):
        return [tone[1:] for tone in self.play(seconds)]

    def test_one_after_the_other(self):
        tones = [(200, 440), (200, 440), (5, 880), (2000, 100), (33, 5000), (100, 1000)]
        for turn in (1, 5, 20, 70):
            with self.subTest(turn=turn):
                self.beep(*tones)
                played = self.play(turn=turn)
                self.assertEqual([tone[1:] for tone in played], tones)
                self.assertEqual(played[0][0], 0)
                for i in range(1, len(played)):
                    silence = played[i][0] - (played[i - 1][0] + played[i - 1][1])
                    self.assertGreaterEqual(silence, 5)
                    self.assertLessEqual(silence, 15 + turn)

    def test_tone_that_comes_while_another_plays(self):
        self.beep((500, 440))
        self.assertEqual(self.sounds(0.1), [(500, 440)])
        self.beep((100, 880))
        self.assertEqual(self.sounds(0.38), [])
        self.assertEqual(self.sounds(0.1), [(100, 880)])

    def test_pauses(self):
        """The display must not get them: for it, 0 Hz means 2700 Hz."""
        self.beep((100, 440), (300, 0), (100, 880), (50, -1), (5000, 0), (100, 1000))
        played = self.play(turn=1)
        self.assertEqual([tone[1:] for tone in played], [(100, 440), (100, 880), (100, 1000)])
        first, second, third = (tone[0] for tone in played)
        self.assertTrue(410 <= second - first <= 430, second - first)
        self.assertTrue(2160 <= third - second <= 2190, third - second)

    def test_values(self):
        inf, nan = float("inf"), float("nan")
        for params, expected in (
                ({"frequency": 440, "duration": 200}, [(200, 440)]),
                ({}, [(100, 1000)]),
                ({"frequency": 440}, [(100, 440)]),
                ({"duration": 50}, [(50, 1000)]),
                ({"frequency": 440.7, "duration": 99.9}, [(99, 440)]),
                ({"frequency": "440", "duration": " 200.5"}, [(200, 440)]),
                ({"frequency": 440, "duration": 200, "volume": 5}, [(200, 440)]),
                ({"frequency": 1, "duration": 0.1}, [(1, 100)]),
                ({"frequency": 5001, "duration": 2001}, [(2000, 5000)]),
                ({"frequency": 1e300, "duration": inf}, [(2000, 5000)]),
                ({"duration": 0}, []),
                ({"duration": -100}, []),
                ({"duration": nan}, []),
                ({"frequency": nan}, []),
                ({"frequency": -inf}, [])):
            with self.subTest(params=params):
                self.tones.event("beep", params)
                sounds = self.sounds(3)
                self.assertEqual(sounds, expected)
                self.assertTrue(all(isinstance(v, int) for tone in sounds for v in tone))
        self.assertEqual(self.log, [])

    def test_wrong_parameters(self):
        for params in (None, [], [440, 200], "440", 5, {"frequency": None}, {"frequency": "la"},
                       {"duration": [1]}, {"duration": {}}, {"frequency": 10 ** 400}):
            with self.subTest(params=str(params)[:40]):
                self.log.clear()
                self.tones.event("beep", params)
                self.tones.event("beep", params)
                self.assertEqual(self.sounds(1), [])
                self.assertEqual(len(self.log), 1)
                self.assertLess(len(self.log[0]), 130)
        self.beep((100, 440))
        self.assertEqual(self.sounds(1), [(100, 440)])

    def test_too_many_tones(self):
        tones = [(10, 1000 + i) for i in range(200)]
        for _ in range(2):
            self.beep(*tones)
            self.assertEqual(self.sounds(), tones[:64])
            self.assertEqual(self.log, ["more than 64 tones are waiting, the rest is dropped"])

    def test_new_connection_to_the_display(self):
        self.beep((2000, 440), (100, 880), (100, 0), (100, 990))
        self.assertEqual(self.sounds(0.1), [(2000, 440)])
        self.tones.reset(True)
        self.assertEqual(self.sounds(5), [])        # not played late
        self.beep((2000, 440))
        self.assertEqual(self.sounds(0.1), [(2000, 440)])
        self.tones.reset(True)
        self.beep((100, 880))                       # does not wait for the old one
        self.assertEqual(self.play(1), [(0, 100, 880)])

    def test_silent_without_a_suitable_display(self):
        """Before the first connection, and with a firmware that would stop the
        picture for every tone."""
        self.tones = self.make(clicks=True, tunes=True)
        for _ in range(2):
            self.beep(*[(100, 440)] * 100)
            self.tones.event("complete", {})
            self.tones.click()
            self.assertEqual(self.sounds(), [])
            self.tones.reset(False)
        self.tones.reset(True)
        self.assertEqual(self.sounds(), [])
        self.beep((100, 440))
        self.assertEqual(self.sounds(), [(100, 440)])
        self.assertEqual(self.log, [])

    def test_clicks(self):
        self.tones.click()
        self.tones.click()                          # the first one still waits
        self.assertEqual(self.sounds(0.1), [mm.CLICK])
        self.beep((100, 440), (100, 0), (100, 880))
        self.tones.click()                          # a tone is waiting
        self.assertEqual(self.sounds(0.02), [(100, 440)])
        self.tones.click()                          # it plays
        self.assertEqual(self.sounds(0.12), [])
        self.tones.click()                          # the pause
        self.assertEqual(self.sounds(0.12), [(100, 880)])
        self.tones.click()                          # the last tone plays
        self.assertEqual(self.sounds(1), [])
        self.tones.click()
        self.assertEqual(self.sounds(0.1), [mm.CLICK])

    def test_tunes(self):
        for kind in ("complete", "failed"):
            self.tones.event(kind, {})
            tune = self.sounds()
            self.assertEqual(tune, list(mm.TUNES[kind]))
            hz = [tone[1] for tone in tune]
            self.assertEqual(hz, sorted(set(hz), reverse=kind == "failed"))
            self.assertLess(sum(tone[0] for tone in tune), mm.MAX_MS)
            self.assertTrue(all(mm.MIN_HZ <= f <= mm.MAX_HZ for f in hz))

    def test_options_are_off(self):
        self.tones = self.make()
        self.tones.reset(True)
        self.tones.click()
        self.tones.event("complete", {})
        self.tones.event("failed", {})
        self.assertEqual(self.sounds(), [])
        self.beep((100, 440))                       # macros need no option
        self.assertEqual(self.sounds(), [(100, 440)])


class BridgeTest(ClientCase):
    """Everything together, as in the docstring of the module."""

    def on_event(self, kind, params):
        self.tones.event(kind, params)
        super().on_event(kind, params)

    def test_from_the_macro_to_the_display(self):
        display, clock = Mel007Sim(), Clock()
        dev = mh.Mel007(None, ser=display)
        self.tones = mm.Tones(clicks=True, tunes=True, clock=clock)
        self.start()
        self.tones.reset(True)
        self.moonraker.call(frequency=440, duration=200)
        self.moonraker.call(frequency=0, duration=100)
        self.moonraker.call(frequency=20000, duration=60000)
        self.assertEqual(self.run_steps("printing complete"), "beep beep beep complete")
        for _ in range(500):
            tone = self.tones.next()
            if tone:
                dev.beep(*tone)
            clock.ms += 20
        self.tones.click()
        dev.beep(*self.tones.next())
        # (100, 1000) is the last beep of new_events()
        self.assertEqual(display.beeps, [(200, 440), (2000, 5000), *mm.TUNES["complete"],
                                         (100, 1000), mm.CLICK])


def klipper_params(line):
    """The parameters of a G-code line for the macro, split as in gcode.py of
    Klipper: 1E3 is no number there, but the parameters 1 and E3."""
    parts = re.split("([A-Z_]+|[A-Z*])", line.partition(";")[0].upper())
    return {parts[i]: parts[i + 1].strip() for i in range(1, len(parts), 2)}


class MacroTest(unittest.TestCase):
    def setUp(self):
        with open(os.path.join(ROOT, "pi", "mel007_macros.cfg"), encoding="ascii") as f:
            lines = f.read().split("\n")
        # as klippy/configfile.py does it
        parser = configparser.RawConfigParser(strict=False, inline_comment_prefixes=(";", "#"))
        parser.read_string("\n".join(line.partition("#")[0] for line in lines))
        self.assertEqual(parser.sections(), ["gcode_macro M300"])
        self.macro = parser["gcode_macro M300"]

    def test_calls_the_method_of_the_bridge(self):
        self.assertEqual(set(self.macro), {"description", "gcode"})
        gcode = self.macro["gcode"]
        self.assertIn('action_call_remote_method("%s",' % mm.METHOD, gcode)
        self.assertIn("frequency=", gcode)
        self.assertIn("duration=", gcode)
        self.assertEqual(gcode.count("{"), gcode.count("}"))

    @unittest.skipUnless(jinja2, "needs jinja2")
    def test_parameters(self):
        """No parameter may raise an error: that would stop the print."""
        template = jinja2.Environment("{%", "%}", "{", "}").from_string(self.macro["gcode"])
        for line, expected in (
                ("M300 S440 P200", (440, 200)),
                ("M300", (1000, 100)),
                ("M300 S440", (440, 100)),
                ("M300 P200", (1000, 200)),
                ("M300 S P", (1000, 100)),
                ("M300 S440.5 P100.7", (440, 100)),
                ("M300 S0 P500", (0, 500)),
                ("M300 S-5 P-5", (0, 0)),
                ("M300 S99999 P99999", (5000, 2000)),
                ("M300 S=440 P..", (1000, 100)),
                ("M300 SNAN PINF", (1000, 100)),
                ("M300 S1E999 P99999", (1, 2000)),
                ("M300 S%s P%s" % ("9" * 400, "9" * 400), (5000, 2000)),
                ("M300 S-%s P-%s" % ("9" * 400, "9" * 400), (0, 0)),
                ("n5 m300s440p200*33 ; P5", (440, 200))):
            with self.subTest(line=line[:40]):
                method = mock.Mock(return_value="")
                text = template.render(params=klipper_params(line),
                                       action_call_remote_method=method)
                self.assertEqual(text.strip(), "")
                method.assert_called_once_with(mm.METHOD, frequency=expected[0],
                                               duration=expected[1])


if __name__ == "__main__":
    unittest.main()
