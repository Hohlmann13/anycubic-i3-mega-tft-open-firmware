# The sounds of the whole service: offline tests with a simulated Moonraker, a
# simulated display that notes every tone, and a simulated clock.
#
#   python -m unittest discover -s tests -v
import functools
import io
import os
import queue
import sys
import threading
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _d in ("tools", "pi", "tests"):
    sys.path.insert(0, os.path.join(ROOT, _d))

import mel007_host as mh        # noqa: E402
import mel007_moonraker as mm   # noqa: E402
import mel007_record as record  # noqa: E402
import mel007_screen as ms      # noqa: E402
import test_moonraker as moonraker  # noqa: E402
import test_reconnect as service  # noqa: E402

LONG = moonraker.LONG
SOCKET = "--moonraker=~/moonraker.sock"


class SoundTest(service.ServiceTest):
    """Moonraker and its client run in threads of their own. at() lets
    something happen there and waits until the bridge knows it. So the times on
    the simulated clock are always the same."""

    def setUp(self):
        super().setUp()
        self.sim.more_flags = mh.FLAG_TONE
        self.moonraker = moonraker.SimMoonraker()
        self.handled = queue.Queue()        # events that the bridge knows
        self.started = []                   # when each tone began
        self.frames = []                    # (time, command)
        firmware = self.sim._firmware

        def noted(cmd, payload):
            self.assertFalse(self.sim.outbuf, "the answer before was not read")
            self.frames.append((self.clock.now, cmd))
            if cmd == mh.CMD_BEEP:
                self.started.append(self.clock.now)
            firmware(cmd, payload)

        def client(path, on_event, log):
            def handled(kind, params):
                on_event(kind, params)
                self.handled.put(kind)
            return moonraker.Client(path, handled, log, self.moonraker.connect)

        self.sim._firmware = noted
        for patch in (mock.patch.object(mm, "MoonrakerClient", client),
                      mock.patch.object(mm, "Tones", functools.partial(
                          mm.Tones, clock=self.clock.monotonic))):
            patch.start()
            self.addCleanup(patch.stop)

    # ---- what happens ----

    def ready(self):
        """Waits until the client has subscribed to the print."""
        while self.moonraker.requests.get(timeout=LONG)[0] != moonraker.SUBSCRIBE:
            pass

    def at(self, when, what, *args, events=1, **params):
        def happens():
            what(*args, **params)
            for _ in range(events):
                self.handled.get(timeout=LONG)

        self.clock.after(when, happens)

    def beep(self, when, hz, ms):
        self.at(when, lambda: self.moonraker.call(frequency=hz, duration=ms))

    def run_bridge(self, seconds, *options):
        """With Moonraker, which is there from the beginning."""
        self.begin = self.clock.now
        self.clock.after(0, self.ready)
        super().run_bridge(seconds, SOCKET, *options)

    # ---- what the display did ----

    def assert_tones(self, *expected):
        """These tones, and none of them cut off by the next one."""
        self.assertEqual(self.sim.beeps, list(expected))
        for start, following, (length, _) in zip(self.started, self.started[1:], expected):
            self.assertGreaterEqual(following, start + length / 1000)

    def assert_started(self, *seconds, late):
        """When the tones began, counted from the start of the bridge."""
        self.assertEqual(len(self.started), len(seconds))
        for found, planned in zip(self.started, seconds):
            self.assertGreaterEqual(found - self.begin, planned)
            self.assertLess(found - self.begin, planned + late)

    # ---- the tests ----

    def test_tones_of_a_macro(self):
        """One after the other, inside of the limits of the display."""
        for hz, length in ((440, 200), (0, 300), (20000, 60000), (1, 1), (880, 100)):
            self.beep(1, hz, length)
        self.run_bridge(5)
        self.assert_tones((200, 440), (2000, 5000), (1, 100), (100, 880))
        # 10 ms after each of them; the bridge looks about every 7 ms
        self.assert_started(1, 1.52, 3.53, 3.541, late=0.05)
        self.assert_shown()

    def test_picture_does_not_wait(self):
        """A change during a long tone is on the screen as fast as ever."""
        shown = []
        for tones in (False, True):
            start = self.clock.now
            if tones:
                self.beep(1, 440, 2000)
            self.clock.after(1.5, lambda: self.draw(self.page(1)))
            self.frames.clear()
            self.run_bridge(3)
            self.assert_shown()
            shown.append([when - start for when, cmd in self.frames if cmd == mh.CMD_BLIT_PAL])
            self.start_x(ms.test_pattern())
        without, with_tone = shown
        self.assertEqual(len(without), len(with_tone))
        self.assertLess(max(abs(a - b) for a, b in zip(without, with_tone)), 0.02)

    def test_during_a_large_picture(self):
        """Between its pieces. That costs next to no time."""
        times = []
        for n in range(2):
            self.start_x(ms.test_pattern())
            self.clock.after(1, lambda: self.draw(self.noise(1)))
            if n:
                for _ in range(3):
                    self.beep(1.2, 440, 100)
            self.logs.clear()
            self.frames.clear()
            self.run_bridge(8)
            self.assert_shown()
            times.append(self.statistics()[-1]["update_max_ms"])
        self.assertLess(times[1] - times[0], 5)
        self.assert_tones(*[(100, 440)] * 3)
        commands = [cmd for _, cmd in self.frames if cmd != mh.CMD_TOUCH]
        first = commands.index(mh.CMD_BEEP)
        self.assertEqual(commands[first:first + 6], [mh.CMD_BEEP, mh.CMD_BLIT] * 3)

    def test_click(self):
        """When the finger comes, not while it moves or when it goes."""
        self.tap(1, seconds=1)
        self.clock.after(1.5, lambda: setattr(self, "finger", (2500, 2500)))
        self.tap(3)
        self.run_bridge(4, "--beep-touch")
        self.assert_tones(mm.CLICK, mm.CLICK)
        self.assertEqual([kind for kind, _, _ in self.x.clicks], ["down", "up"] * 2)
        self.assert_started(1, 3, late=0.06)        # two readings, 20 ms apart

    def test_no_click(self):
        """Not if nobody has asked for it, and not into a melody."""
        self.tap(1)
        self.run_bridge(2)
        self.assert_tones()
        for when in 1, 1.1:
            self.beep(when, 440, 500)
        for when in 1.2, 1.7:               # during the first one and the second one
            self.tap(when)
        self.run_bridge(3, "--beep-touch")
        self.assert_tones((500, 440), (500, 440))
        self.assert_clicks(3)

    def test_click_without_moonraker(self):
        self.tap(1)
        super().run_bridge(2, "--beep-touch")
        self.assert_tones(mm.CLICK)
        self.assertEqual(self.moonraker.connections, [])

    def test_tunes(self):
        """One for each print that is finished, another one if it failed."""
        self.moonraker.state = "complete"   # from yesterday
        steps = (("printing", 0), ("paused", 0), ("printing", 0), ("complete", 1),
                 ("standby", 0), ("printing", 0), ("cancelled", 0),
                 ("printing", 0), ("error", 1), ("standby", 0))
        for n, (state, events) in enumerate(steps):
            self.at(1 + 2 * n, self.moonraker.set_print, state, events=events)
        self.run_bridge(22, "--beep-print")
        self.assert_tones(*mm.TUNES["complete"], *mm.TUNES["failed"])

    def test_no_tunes(self):
        self.at(1, self.moonraker.set_print, "printing", events=0)
        self.at(2, self.moonraker.set_print, "complete")
        self.beep(3, 440, 100)              # M300 needs no option
        self.run_bridge(4)
        self.assert_tones((100, 440))

    def test_firmware_without_tones(self):
        """It would do nothing else during a tone."""
        self.sim.more_flags = 0
        self.beep(1, 440, 1000)
        self.at(1, self.moonraker.set_print, "printing", events=0)
        self.at(1.1, self.moonraker.set_print, "complete")
        self.tap(1.2)
        self.clock.after(1.3, lambda: self.draw(self.page(1)))
        self.clock.after(2, self.assert_shown)
        self.run_bridge(3, "--beep-touch", "--beep-print")
        self.assert_tones()
        self.assert_clicks(1)
        self.assertEqual(self.no_sounds(), 1)

    def no_sounds(self):
        return sum("no sounds: they need firmware 0.5.0" in line for line in self.logs)

    def test_nobody_asked_for_sounds(self):
        self.sim.more_flags = 0
        super().run_bridge(1)
        self.assertEqual(self.no_sounds(), 0)
        super().run_bridge(1, "--beep-touch")
        self.assertEqual(self.no_sounds(), 1)

    def test_unplugged_during_a_song(self):
        """The rest of it does not come after the display is back."""
        for _ in range(20):
            self.beep(self.BREAK - 1, 440, 400)
        self.clock.after(self.BREAK, self.unplug)
        self.beep(self.BREAK + 5, 550, 100)     # while nobody can hear it
        self.clock.after(self.REPAIR, self.plug)
        self.beep(self.REPAIR + 3, 660, 100)
        self.assert_recovers("write failed", "could not open port", within=5)
        self.assert_tones(*[(400, 440)] * 3, (100, 660))

    def test_too_many_tones(self):
        """The log says so, but not while there is no display to play them."""
        def none_dropped():
            self.assertNotIn("more than 64 tones", " ".join(self.logs))

        self.clock.after(self.BREAK, self.unplug)
        for when in self.BREAK + 5, self.REPAIR + 3:
            for _ in range(70):
                self.beep(when, 440, 10)
        self.clock.after(self.REPAIR, none_dropped)
        self.clock.after(self.REPAIR, self.plug)
        self.assert_recovers("write failed", "could not open port", within=6)
        self.assert_tones(*[(10, 440)] * mm.MAX_TONES)
        self.assertEqual(sum("more than 64 tones" in line for line in self.logs), 1)

    def test_moonraker_comes_later_and_restarts(self):
        """The bridge works without it, and that is no error."""
        self.moonraker.failures = [moonraker.no_file() for _ in range(3)]

        def restart():
            self.moonraker.failures = [ConnectionRefusedError(111, "Connection refused")] * 2
            self.moonraker.drop()
            self.ready()

        self.beep(1, 440, 100)
        self.clock.after(2, restart)
        self.beep(3, 880, 100)
        self.run_bridge(4)
        self.assert_shown()
        self.assert_tones((100, 440), (100, 880))
        lines = [line for line in self.logs if "Moonraker" in line]
        self.assertEqual([line.startswith(record.NO_MOONRAKER) for line in lines],
                         [True, False] * 2)
        self.assertNotIn("retrying", " ".join(self.logs))

    def test_stopped(self):
        """No thread and no connection stays, also after an error."""
        self.clock.after(0, self.ready)
        self.beep(1, 440, 2000)
        self.assertLess(self.run_until_sigterm(1.5, SOCKET), 0.3)
        self.assertEqual(self.moonraker.closed.get(timeout=LONG).objects.keys(),
                         {"print_stats", "webhooks"})
        with mock.patch.object(ms, "show_screen", side_effect=MemoryError):
            with self.assertRaises(MemoryError):
                self.run_bridge(1)
        self.assertNotIn("moonraker", [t.name for t in threading.enumerate()])

    def test_options(self):
        args = ms.make_parser().parse_args(["run"])
        self.assertEqual((args.moonraker, args.beep_touch, args.beep_print),
                         ("~/printer_data/comms/moonraker.sock", False, False))
        self.assertEqual(ms.make_parser().parse_args(["run", "--moonraker="]).moonraker, "")


class LogTest(unittest.TestCase):
    def test_lines_stay_whole(self):
        """Two threads write them. Python runs with -u in the service, so every
        write() goes out by itself."""
        class Output(io.StringIO):
            pieces = []

            def write(self, text):
                self.pieces.append(text)

        with mock.patch.object(sys, "stdout", Output()):
            ms.log("text")
        written = [text for text in Output.pieces if text]
        self.assertEqual(len(written), 1)
        self.assertRegex(written[0], r"^\d\d:\d\d:\d\d text\n$")


if __name__ == "__main__":
    unittest.main()
