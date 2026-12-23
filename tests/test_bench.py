# Tests for the benchmark (pi/mel007_bench.py) on the simulated line of
# test_reconnect.py: 60 KB/s as over J1, in simulated time.
#
#   python -m unittest discover -s tests -v
import contextlib
import io
import json
import os
import platform
import sys
import tempfile
import threading
import unittest
from unittest import mock

import numpy as np
import serial

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _d in ("tools", "pi", "tests"):
    sys.path.insert(0, os.path.join(ROOT, _d))

import mel007_bench as bench    # noqa: E402
import mel007_host as mh        # noqa: E402
import mel007_screen as ms      # noqa: E402
import test_reconnect as reconnect  # noqa: E402


class BenchTest(reconnect.LineTest):
    def setUp(self):
        super().setUp()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = folder.name
        for patch in (mock.patch.object(bench, "time", self.clock),
                      mock.patch.object(ms, "log")):
            patch.start()
            self.addCleanup(patch.stop)

    def run_bench(self, *options):
        """(exit code, printed text, simulated seconds)"""
        out, start = io.StringIO(), self.clock.now
        with contextlib.redirect_stdout(out):
            code = ms.main(["bench", "--port", "/dev/mel007", *options])
        self.assertFalse(any(port.is_open for port in self.line.ports))
        return code, out.getvalue(), self.clock.now - start

    def path(self, name):
        return os.path.join(self.folder, name)

    def test_old_firmware_then_new_one(self):
        self.sim.pal = False
        code, out, seconds = self.run_bench("--json", self.path("old.json"))
        self.assertEqual(code, 0)
        self.assertLess(seconds, 60)
        with open(self.path("old.json"), encoding="utf-8") as f:
            old = json.load(f)
        # nothing else, so nothing that tells whose computer it is
        self.assertEqual(set(old), {"firmware", "flags", "python", "numpy", "machine", "model",
                                    "memory_mb", "results"})
        self.assertEqual((old["firmware"], old["flags"]), (self.sim.fw_name, 0x09))
        self.assertEqual((old["python"], old["numpy"], old["machine"]),
                         (platform.python_version(), np.__version__, platform.machine()))
        results = old["results"]
        self.assertEqual(set(results), set(bench.MEASUREMENTS) - {"page_pal"})
        self.assertEqual(results["noise"]["bytes"], 2 * 480 * 320 + 5 * 8)
        self.assertAlmostEqual(results["noise"]["kb_s"], 60, delta=0.5)
        self.assertAlmostEqual(results["noise"]["cpu_percent"], 10, delta=0.5)
        self.assertAlmostEqual(results["page_rle"]["bytes"], 28000, delta=4000)
        self.assertGreater(results["page"]["ms"], results["page_rle"]["ms"] / 2)
        self.assertEqual((results["idle"]["bytes"], results["idle"]["ms"]), (0, 0))
        for r in results.values():
            self.assertLessEqual({type(value) for value in r.values()}, {int, float})
            self.assertGreaterEqual(r["max_ms"], r["ms"])
        self.assertEqual(self.sim.texts[-2][2], "BENCHMARK DONE")
        self.assertNotIn("before", out)

        self.sim.pal, self.line.RATE = True, 120000.0
        code, out, seconds = self.run_bench("--quick", "--compare", self.path("old.json"))
        self.assertEqual(code, 0)
        self.assertLess(seconds, 15)
        self.assertRegex(out, r"noise, only BLIT +51\d\d\.\d\d +25\d\d\.\d\d +2\.00 ")
        self.assertRegex(out, r"page, only BLIT_PAL +- +\d+\.\d\d +- ")

    def test_first_call_does_not_count(self):
        def send(seconds):
            self.clock.sleep(seconds)
            return 1000

        r = bench.measure(send, [5, 0.1, 0.3])
        self.assertEqual(r["count"], 2)
        for key, value in (("bytes", 1000), ("ms", 200), ("max_ms", 300), ("kb_s", 5),
                           ("cpu_ms", 20), ("cpu_percent", 10)):
            self.assertAlmostEqual(r[key], value, msg=key)

    def watch_encoding(self, what):
        """Calls what(name of the thread) for every block that is encoded."""
        encode = ms.encode_block

        def watched(*args, **options):
            what(threading.current_thread().name)
            return encode(*args, **options)

        patch = mock.patch.object(ms, "encode_block", watched)
        patch.start()
        self.addCleanup(patch.stop)

    def test_with_and_without_second_thread(self):
        threads, measure = set(), bench.measure

        def measured(send, items):
            threads.clear()             # these blocks were encoded beforehand
            return dict(measure(send, items), threads=set(threads))

        self.watch_encoding(threads.add)
        dev = mh.Mel007("/dev/mel007")
        with mock.patch.object(bench, "measure", measured):
            results = bench.bench(dev, quick=True)
        dev.close()
        self.assertEqual(results["page"]["threads"], {"mel007-encoder_0"})
        self.assertEqual(results["page_one_thread"]["threads"],
                         {threading.current_thread().name})

    def test_no_thread_stays_behind(self):
        """Not even after an error: another program may go on after it."""
        def unplug(thread):
            if "mel007" in thread:
                self.line.unplug()

        self.watch_encoding(unplug)
        dev = mh.Mel007("/dev/mel007")
        self.addCleanup(dev.close)
        with self.assertRaises(serial.SerialException):
            try:
                bench.bench(dev, quick=True)
            finally:                    # the error still holds on to the bridge
                self.assertFalse([t for t in threading.enumerate() if "mel007" in t.name])

    def test_smaller_pieces_over_j1(self):
        """Else the display would lose a part of them, see frame_pixels()."""
        self.sim.usb = False
        dev = mh.Mel007("/dev/mel007")
        dev.ping_raw()
        results = bench.bench(dev, quick=True)
        dev.close()
        self.assertEqual(results["noise"]["bytes"], 2 * 480 * 320 + 12 * 8)

    def test_changed_areas(self):
        page = bench.testpics.page(0)
        self.assertEqual(ms.dirty_rects(page, bench.pressed_button(page)), [(60, 60, 120, 80)])

    def test_on_a_raspberry_pi(self):
        """Model and memory, as Linux tells them."""
        files = {"/proc/device-tree/model": "Raspberry Pi 3 Model B Rev 1.2\0",
                 "/proc/self/statm": "20000 10240 3000 1 0 5000 0\n"}

        def fake_open(path, *_):
            return io.StringIO(files[path])

        with mock.patch.object(bench, "open", fake_open, create=True), \
                mock.patch.object(ms, "open", fake_open, create=True), \
                mock.patch.object(ms.os, "sysconf", lambda name: 4096, create=True):
            code, out, _ = self.run_bench("--quick")
        self.assertEqual(code, 0)
        self.assertIn("; Raspberry Pi 3 Model B Rev 1.2, Python", out)
        self.assertIn("memory of this program: 40.0 MB", out)

    def test_display_goes_away(self):
        self.clock.after(3, self.line.unplug)
        code, out, _ = self.run_bench("--json", self.path("new.json"))
        self.assertEqual(code, 1)
        self.assertIn("bench: SerialException: write failed", out)
        self.assertFalse(os.path.exists(self.path("new.json")))

    def test_service_still_runs(self):
        service = mh.Mel007("/dev/mel007")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(ms.main(["bench"]), 1)
        self.assertIn("systemctl stop mel007-screen", out.getvalue())
        service.close()

    def test_wrong_file_for_the_results(self):
        """Noticed before the measurement, not after it."""
        for path in (self.folder, self.path("missing/new.json")):
            code, out, seconds = self.run_bench("--json", path)
            self.assertEqual((code, seconds), (1, 0), path)
            self.assertRegex(out, r"^bench: \w+Error: ")

    def test_wrong_file_to_compare(self):
        for content in (None, "", "[]", "{}", '{"firmware": 1, "results": {}}',
                        '{"firmware": "x", "results": {"ping": {"ms": 1}}}'):
            if content is not None:
                with open(self.path("block.json"), "w") as f:
                    f.write(content)
            code, out, seconds = self.run_bench("--compare", self.path("block.json"))
            self.assertEqual((code, seconds), (1, 0), content)
            self.assertIn("block.json", out)
            self.assertNotIn("Another program uses the port", out)


if __name__ == "__main__":
    unittest.main()
