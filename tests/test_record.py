# Offline tests for pi/mel007_record.py on a simulated Pi: a /proc in a
# temporary folder, replaced systemctl/journalctl/vcgencmd, a klippy.log and a
# clock that only moves while the recorder waits. No Pi, no real waiting.
#
#   python -m unittest discover -s tests -v
import collections
import contextlib
import csv
import errno
import io
import itertools
import json
import os
import random
import re
import signal
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "pi"))

import mel007_record as rec     # noqa: E402

BOOT = 5000.0                   # the Pi has been running for this long at the start
HOUR = 3600

# As Klipper writes it (klippy/extras/statistics.py), shortened
STATS = ("Stats {t:.1f}: gcodein=0 mcu: mcu_awake=0.012 mcu_task_avg=0.000011 "
         "mcu_task_stddev=0.000013 bytes_write=81234 bytes_read=43210 "
         "bytes_retransmit={mcu[0]} bytes_invalid={mcu[1]} send_seq=987 freq=16000123 "
         "ebb: mcu_awake=0.001 mcu_task_avg=0.000009 mcu_task_stddev=0.000010 "
         "bytes_write=1234 bytes_read=4321 bytes_retransmit={ebb[0]} bytes_invalid={ebb[1]} "
         "freq=64000456 adj=64000321 "
         "heater_bed: target=60 temp=60.0 pwm=0.214 {sd}sysload=0.42 cputime=12.345 "
         "memavail=512000 print_time=99.5 buffer_time=2.013 print_stall=0\n")

# What a shutdown looks like in klippy.log: two lines tell about it (one of them
# twice), the rest only repeats the words.
SHUTDOWN = "\n".join((
    "Transition to shutdown state: MCU shutdown",
    "MCU 'mcu' shutdown: Timer too close",
    "clocksync state: mcu_freq=16000000 last_clock=81234567 min_half_rtt=0.000071",
    "Dumping receive queue 2 messages",
    "Receive: 00 5123.4 5123.3 12: shutdown clock=81234567 static_string_id=Timer too close",
    "Receive: 01 5123.4 5123.3 12: is_shutdown static_string_id=Timer too close",
    "MCU 'ebb' shutdown: ",
    "MCU 'mcu' shutdown: Timer too close",
    "This often indicates the host computer is overloaded. Check",
    "for other processes consuming excessive CPU time, high swap", ""))

Result = collections.namedtuple("Result", "code summary rows printed")


class SdCard:
    """Opens files on a disk that can be full, with Python's own buffers."""

    def __init__(self):
        self.full = False

    def open(self, path, mode="r", **options):
        if mode == "r" or "b" in mode:
            return open(path, mode, **options)
        card = self

        class File(io.FileIO):
            def write(self, data):
                if card.full:
                    raise OSError(errno.ENOSPC, "No space left on device")
                return super().write(data)
        return io.TextIOWrapper(io.BufferedWriter(File(path, mode)), **options)


class FakePi:
    """The Pi and the clock in one object. cpu (percent of one core) and memory
    (MB) are functions of the time since the start."""

    def __init__(self, folder):
        self.root = folder
        self.out = os.path.join(folder, "out")
        self.klippy_log = os.path.join(folder, "klippy.log")
        self.t = 0.0                    # seconds since the start
        self.wall_offset = 1.8e9
        self.stopped = False
        self.events = []                # (time, function), in order
        self.cpu = lambda t: 8.0
        self.memory = lambda t: 31.0
        self.files = lambda t: 12.0
        self.swap = lambda t: 0.0
        self.pid, self.ticks, self.cores = 712, 5000.0, 100000.0
        self.throttled = 0
        self.programs = {"systemctl": self.systemctl, "journalctl": self.journalctl,
                         "vcgencmd": lambda *_: (0, "throttled=0x%x\n" % self.throttled, "")}
        self.calls = []
        self.journal, self.cursors = [], itertools.count()
        self.printing, self.mcu, self.ebb = True, (9, 0), (0, 0)
        self.stats_interval = 60        # the real Klipper: 1; saves time
        self.unwritten = ""             # for klippy.log
        self.written = {}
        os.makedirs(self.path("sys/class/thermal/thermal_zone0"))
        os.makedirs(self.path("proc/device-tree"))
        self.write("sys/class/thermal/thermal_zone0/temp", "54321\n")
        self.write("proc/device-tree/model", "Raspberry Pi 3 Model B Rev 1.2\0")
        self.write_proc()
        self.log("Started MEL007 screen bridge.")
        self.log("06:23:19 display: MEL007-FW 0.4.0 on /dev/mel007")
        self.log("06:23:19 framebuffer: /run/mel007/Xvfb_screen0, 480x320, 32 bpp, rotation 0")
        self.klippy("Start printer at Tue Dec 22 06:20:00 2026 (1.8 5.0)\n")

    def path(self, name):
        return os.path.join(self.root, *name.split("/"))

    def write(self, name, text):
        if self.written.get(name) != text:
            with open(self.path(name), "w", encoding="utf-8", newline="\n") as f:
                f.write(text)
            self.written[name] = text

    # ---- what changes with the time ----

    def write_proc(self):
        idle = 4 * rec.TICKS * (BOOT + self.t) - self.cores
        # user nice system idle iowait irq softirq steal guest (also in user)
        self.write("proc/stat", "cpu  %d 0 %d %d %d 0 0 0 %d 0\ncpu0 1 2 3 4\nintr 12345\n"
                   % (self.cores * 0.8, self.cores * 0.2, idle * 0.9, idle * 0.1, self.cores * 0.5))
        if self.pid:
            self.write_process(self.pid, 2 if self.pid == 712 else self.pid, self.ticks,
                               self.memory(self.t), self.files(self.t), self.swap(self.t))

    def write_process(self, pid, start, ticks, own, files, swap):
        os.makedirs(self.path("proc/%d" % pid), exist_ok=True)
        # user, system, the same of finished children
        times = [int(ticks * part) for part in (0.6, 0.2, 0.15, 0.05)]
        self.write("proc/%d/stat" % pid,
                   "%d (python3 (x) 1) S 1 %d %d 0 -1 4194304 9999 0 21 0 %d %d %d %d 20 0 1 0 %d "
                   "99999744 11111 18446744073709551615\n" % (pid, pid, pid, *times, start))
        kb = [int(1024 * mb) for mb in (own - swap + files, own - swap, files, 0, swap)]
        self.write("proc/%d/status" % pid,
                   "Name:\tpython3\nState:\tS (sleeping)\nPid:\t%d\n" % pid
                   + "".join("%s:\t%8d kB\n" % pair for pair in zip(
                       ("VmRSS", "RssAnon", "RssFile", "RssShmem", "VmSwap"), kb))
                   + "Threads:\t1\n")

    def pass_time(self, until):
        seconds = until - self.t
        share = self.cpu(self.t)
        for second in range(int(self.t), int(until)):
            if self.printing is not None and second % self.stats_interval == 0:
                self.klippy(STATS.format(t=BOOT + second, mcu=self.mcu, ebb=self.ebb,
                                         sd="sd_pos=%d " % second if self.printing else ""))
        self.t = until
        self.ticks += share / 100 * rec.TICKS * seconds
        self.cores += (share + 20) / 100 * rec.TICKS * seconds
        self.write_proc()

    def klippy(self, text):
        self.unwritten += text

    def flush_klippy(self):
        with open(self.klippy_log, "a", encoding="utf-8", newline="\n") as f:
            f.write(self.unwritten)
        self.unwritten = ""

    def rotate_klippy(self):
        """Klipper at midnight: rename, new file with the old settings on top."""
        self.flush_klippy()
        os.replace(self.klippy_log, self.klippy_log + ".2026-12-21")
        self.klippy("MCU 'mcu' config: CLOCK_FREQ=16000000 MCU=atmega2560\n"
                    "===== Config file =====\n[gcode_macro NOTE]\n"
                    "gcode = M117 Lost communication with MCU, Timer too close\n"
                    "=============== Log rollover at Tue Dec 22 00:00:00 2026 ===============\n")

    def log(self, message, priority=6):
        """A new line of the service in the journal."""
        self.journal.append({
            "__CURSOR": "i=%d" % next(self.cursors), "PRIORITY": str(priority), "MESSAGE": message,
            "__MONOTONIC_TIMESTAMP": str(int((BOOT + self.t) * 1e6)), "_BOOT_ID": "0"})

    def restart_service(self, pid=1500):
        os.remove(self.path("proc/%d/stat" % self.pid))
        self.pid, self.ticks = pid, 0.0
        self.write_proc()

    # ---- programs ----

    def run(self, *command):
        self.calls.append(command[0])
        return self.programs[command[0]](*command[1:])

    def systemctl(self, *options):
        assert options[:2] == ("show", "mel007-screen")
        return 0, "MainPID=%d\nLoadState=loaded\n" % self.pid, ""

    def journalctl(self, *options):
        assert options[:4] == ("-u", "mel007-screen", "-o", "json")
        lines = self.journal
        if "-n" in options:
            lines = lines[-int(options[options.index("-n") + 1]):]
        if "--cursor" in options:       # starts with this line, or the next if it is gone
            first = int(options[options.index("--cursor") + 1][2:])
            lines = [entry for entry in lines if int(entry["__CURSOR"][2:]) >= first]
        return 0, "".join(json.dumps(e) + "\n" for e in lines) or "-- No entries --\n", ""

    # ---- the clock ----

    def time(self):
        return self.wall_offset + self.t

    def monotonic(self):
        return BOOT + self.t

    def wait_until(self, moment):
        while self.events and self.events[0][0] <= moment - BOOT and not self.stopped:
            at, action = self.events.pop(0)
            self.pass_time(at)
            action()
        if not self.stopped:
            self.pass_time(moment - BOOT)
        self.flush_klippy()


class RecordCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.pi = FakePi(folder.name)
        # The default folders are in the home folder: never the real one, also
        # if a test fails.
        self.home = os.path.join(folder.name, "home")
        os.mkdir(self.home)
        home = mock.patch.dict(os.environ, HOME=self.home, USERPROFILE=self.home)
        home.start()
        self.addCleanup(home.stop)

    def at(self, hours, action, *args):
        self.pi.events.append((hours * HOUR, lambda: action(*args)))
        self.pi.events.sort(key=lambda event: event[0])

    def record(self, *options, hours=1.5, interval=900):
        """Runs the recorder: just long enough for a trend of the memory, with
        few samples, because changed files are slow to open on Windows."""
        self.pi.flush_klippy()
        with contextlib.redirect_stdout(io.StringIO()) as printed, \
                mock.patch.multiple(rec, INTERVAL=interval,
                                    STATS_INTERVAL=self.pi.stats_interval):
            code = rec.main(["--hours", str(hours), "--out", self.pi.out,
                             "--klippy-log", self.pi.klippy_log, *options],
                            root=self.pi.root, run=self.pi.run, clock=self.pi)
        summary, rows = "", []
        if os.path.exists(os.path.join(self.pi.out, "summary.txt")):
            summary = self.read("summary.txt")
            rows = list(csv.DictReader(io.StringIO(self.read("samples.csv"))))
        return Result(code, summary, rows, printed.getvalue())

    def read(self, name):
        with open(os.path.join(self.pi.out, name), encoding="utf-8") as f:
            return f.read()

    def assertResult(self, result, code, *lines):
        """The exit code, the word for it in the first line, and lines of the
        summary (regular expressions)."""
        word = ("PASSED", "FAILED", "NOT COMPLETE")[code]
        self.assertRegex(result.summary, r"\AMEL007 endurance test: %s\b" % word)
        for line in lines:
            self.assertRegex(result.summary, "(?m)^" + line)
        self.assertEqual(result.code, code)


class VerdictTest(RecordCase):
    def test_normal_run(self):
        self.pi.stats_interval = 1
        result = self.record()
        self.assertResult(
            result, 0, r"1\.5 of 1\.5 h recorded", r"passed +CPU: 8\.0 % .*limit 15",
            r"passed +memory: 31\.0 MB, trend [+-]0\.00 MB per hour \(limit 2\)",
            r"passed +service: 0 restarts, not running in 0 of 6 samples",
            r"passed +journal: 0 errors in 0 new lines",
            r"passed +klippy\.log: 0 errors in 5400 new lines",
            r"passed +print: 1\.50 h, at least 1\.42 h needed$",
            r"computer: Raspberry Pi 3 Model B Rev 1\.2$", r"display: MEL007-FW 0\.4\.0$",
            r"load of all cores: 7\.0 %", r"highest temperature: 54\.3 C",
            r"power supply and throttling: no problem seen$")
        self.assertEqual(result.rows[-1], {
            "time": rec.time.strftime("%Y-%m-%d %H:%M:%S", rec.time.localtime(self.pi.time())),
            "elapsed_s": "5400", "pid": "712", "cpu_percent": "8.0", "memory_mb": "31.00",
            "resident_mb": "43.00", "all_cores_percent": "7.0", "temperature_c": "54.3",
            "throttled": "0x0"})

    def test_schedule(self):
        self.pi.stats_interval = 1
        result = self.record(hours=0.18, interval=rec.INTERVAL)
        self.assertEqual([int(row["elapsed_s"]) for row in result.rows],
                         list(range(10, 641, 10)) + [648])
        self.assertAlmostEqual(float(result.rows[-1]["cpu_percent"]), 8, delta=0.5)     # of 8 s
        # a status line at once and every 10 minutes; systemd is asked only once
        self.assertEqual(re.findall("(?m)([0-9.]+) h: ([0-9.]+) h printed, CPU 8.0 %, "
                                    "memory 31.0 MB, 0 restarts, errors: 0 in the journal, "
                                    "0 in klippy.log$", result.printed),
                         [("0.0", "0.0"), ("0.2", "0.2")])
        self.assertEqual(self.pi.calls.count("systemctl"), 1)

    def test_slow_sample(self):
        """No catching up with a burst of samples after a long wait."""
        def slow(*options):
            self.pi.pass_time(self.pi.t + 100)
            return works(*options)
        works = self.pi.programs["journalctl"]
        self.pi.programs["journalctl"] = slow
        result = self.record(hours=0.1, interval=rec.INTERVAL)
        self.assertEqual([int(row["elapsed_s"]) for row in result.rows],
                         [100, 200] + list(range(210, 361, 10)))

    def test_cpu_too_high(self):
        self.pi.cpu = lambda t: 14 if t < HOUR else 18
        self.assertResult(self.record(), 1, r"FAILED +CPU: 15\.3 %.*highest 18\.0 %",
                          "passed +memory")

    def test_cpu_peaks_are_fine_if_the_average_is(self):
        self.pi.cpu = lambda t: 50 if t < 900 else 5
        self.assertResult(self.record(), 0, r"passed +CPU: 12\.5 %.*highest 50\.0 %")

    def test_limits_are_options(self):
        self.pi.cpu = lambda t: 20
        self.pi.memory = lambda t: 30 + 3 * t / HOUR
        self.assertResult(self.record("--max-cpu", "21", "--max-growth", "3.5"), 0,
                          r"passed +CPU: 20\.0 %.*limit 21",
                          r"passed +memory:.*\+3\.00.*limit 3\.5")

    def test_growing_memory(self):
        self.pi.memory = lambda t: 30 + 2.5 * t / HOUR
        self.assertResult(self.record(), 1, "passed +CPU",
                          r"FAILED +memory: 33\.8 MB, trend \+2\.50 MB per hour")

    def test_memory_that_grows_in_steps(self):
        self.pi.memory = lambda t: 30 + 4 * (t // (1.5 * HOUR))
        self.assertResult(self.record(hours=8, interval=1200), 1, "FAILED +memory")

    def test_noisy_but_flat_memory(self):
        # settles in the first half hour, then buffers come and go
        rng = random.Random(1)
        self.pi.memory = lambda t: 25 + min(t / 200, 9) + rng.uniform(-2, 2)
        self.assertResult(self.record(hours=8, interval=1200), 0,
                          r"passed +memory: .* trend [+-]0\.\d\d MB per hour")

    def test_leak_is_not_hidden_by_the_kernel(self):
        # The Pi runs out of memory: it drops file pages and swaps, and the
        # resident size even shrinks although the bridge needs more and more.
        self.pi.memory = lambda t: 30 + 3 * t / HOUR
        self.pi.files = lambda t: 12 - t / HOUR
        self.pi.swap = lambda t: 2.5 * t / HOUR
        result = self.record()
        self.assertResult(result, 1, r"FAILED +memory:.*trend \+3\.00")
        self.assertLess(float(result.rows[-1]["resident_mb"]), float(result.rows[0]["resident_mb"]))

    def test_too_short_for_a_trend(self):
        self.assertResult(self.record(hours=1), 2, "passed +CPU",
                          r"not measured +memory: 31\.0 MB, a trend needs 1\.5 h")

    def test_information(self):
        self.at(0.5, setattr, self.pi, "mcu", (109, 0))
        self.at(1, setattr, self.pi, "ebb", (0, 7))
        self.at(1.2, setattr, self.pi, "mcu", (30, 0))      # Klipper connected anew
        for hours, temperature in ((0.5, "61200\n"), (1, "50000\n")):
            self.at(hours, self.pi.write, "sys/class/thermal/thermal_zone0/temp", temperature)
        self.assertResult(self.record(), 0, "link to ebb: 0 bytes sent again, 7 invalid",
                          "link to mcu: 130 bytes sent again, 0 invalid",
                          r"highest temperature: 61\.2 C")


class PrintTest(RecordCase):
    """Eight quiet hours next to a printer that does nothing prove nothing."""

    def test_print_is_shorter_than_the_test(self):
        self.pi.stats_interval = 1
        self.at(1, setattr, self.pi, "printing", False)     # still hot, still "Stats"
        self.at(1.1, setattr, self.pi, "printing", None)    # cold
        self.assertResult(self.record(), 2, r"passed +klippy\.log",
                          r"not measured +print: 1\.00 h, at least 1\.42 h needed")

    def test_short_breaks_are_fine(self):
        """Before the start of the print, for a change of the filament, at the end."""
        self.pi.stats_interval = 1
        self.pi.printing = False
        self.at(0.02, setattr, self.pi, "printing", True)
        self.at(0.8, setattr, self.pi, "printing", False)
        self.at(0.82, setattr, self.pi, "printing", True)
        self.at(1.48, setattr, self.pi, "printing", False)
        self.at(1.5, setattr, self.pi, "printing", None)
        self.assertResult(self.record(), 0, r"passed +print: 1\.4\d h")

    def test_only_heating(self):
        self.pi.printing = False
        self.assertResult(self.record(), 2, r"not measured +print: 0\.00 h", "passed +klippy")

    def test_idle_printer(self):
        self.pi.printing = None                 # Klipper logs nothing then
        result = self.record()
        self.assertResult(result, 2, r"not measured +klippy\.log: 0 errors in 0 new lines, "
                          "nothing from a working Klipper", r"not measured +print: 0\.00 h")
        self.assertIn("0 in the journal, ? in klippy.log", result.printed)

    def test_klipper_is_killed_and_started_again(self):
        """Out of memory, for example: no error, just a new beginning."""
        self.at(1, setattr, self.pi, "printing", None)
        self.at(1.01, self.pi.klippy, "Starting Klippy...\n"
                                      "Start printer at Tue Dec 22 07:20:00 2026 (1.8 5.0)\n")
        self.assertResult(self.record(), 1, r"FAILED +klippy\.log: 1 errors in 62 new lines",
                          r"  1\.25 h  Start printer at ", r"not measured +print: 1\.00 h")

    def test_klipper_is_killed_near_the_end(self):
        """... and stays away. The time that was printed is nearly enough."""
        self.at(7.65, setattr, self.pi, "printing", None)
        self.assertResult(self.record(hours=8, interval=600), 2, r"passed +print: 7\.65 h",
                          r"not measured +klippy\.log: 0 errors in 459 new lines, then silence")


class ServiceTest(RecordCase):
    def test_restart_in_the_middle(self):
        self.pi.cpu = lambda t: 10
        self.at(0.502, self.pi.restart_service)
        result = self.record(hours=1, interval=120)
        # the new process counts from 0: neither negative nor lost
        self.assertResult(result, 1, r"passed +CPU: 10\.0 %.*highest 10\.0 %",
                          "FAILED +service: 1 restarts, not running in 0 of 30 samples")
        self.assertEqual({row["pid"] for row in result.rows}, {"712", "1500"})

    def test_memory_of_each_process_on_its_own(self):
        self.pi.memory = lambda t: 30 if t < 1.5 * HOUR else 40     # no trend, just another one
        self.at(1.5, self.pi.restart_service)
        self.assertResult(self.record(hours=3), 1, r"passed +memory: 40\.0 MB, trend [+-]0\.00")

    def test_leak_before_a_restart(self):
        self.pi.memory = lambda t: 30 + 3 * t / HOUR if t < 1.5 * HOUR else 30
        self.at(1.5, self.pi.restart_service)
        self.assertResult(self.record(hours=3), 1, r"FAILED +memory: 30\.0 MB, trend \+3\.00")

    def test_new_process_may_settle_too(self):
        self.pi.memory = lambda t: 30 + min(max(0, t / HOUR - 1) * 20, 10)
        self.at(1, self.pi.restart_service)
        self.assertResult(self.record(hours=3), 1, r"passed +memory: 40\.0 MB, trend [+-]0\.00")

    def test_old_number_belongs_to_another_process(self):
        def restart():
            self.pi.restart_service()
            self.pi.write_process(712, 99, 900000, 300, 0, 0)
        self.at(1, restart)
        result = self.record(hours=3)
        self.assertResult(result, 1, "passed +CPU", r"passed +memory: 31\.0 MB",
                          "FAILED +service: 1 restarts")
        self.assertEqual(result.rows[-1]["pid"], "1500")

    def test_service_stops(self):
        self.at(1.001, self.pi.restart_service, 0)
        result = self.record()
        self.assertResult(result, 1, "FAILED +service: 0 restarts, not running in 2 of 6 samples")
        self.assertEqual((result.rows[-1]["pid"], result.rows[-1]["cpu_percent"]), ("", ""))

    def test_process_that_is_just_ending(self):
        """A zombie still has a number and CPU time, but no memory any more."""
        def end():
            with open(self.pi.path("proc/712/status"), "w") as f:
                f.write("Name:\tpython3\nState:\tZ (zombie)\n")
        self.at(1.001, end)
        result = self.record()
        self.assertResult(result, 1, "FAILED +service: 0 restarts, not running in 2 of 6 samples")
        self.assertEqual(result.rows[-1]["memory_mb"], "")

    def test_process_file_is_cut_off(self):
        def cut():
            self.pi.write("proc/712/stat", "712 (python3) S 1")
            self.pi.pid = 0
        self.at(1.001, cut)
        self.assertResult(self.record(), 1, "FAILED +service: 0 restarts, not running in 2 of 6")

    def test_systemctl_fails_during_the_test(self):
        self.at(0.5, self.pi.programs.update, {"systemctl": lambda *_: (1, "", "Failed")})
        self.at(0.501, self.pi.restart_service)
        self.assertResult(self.record(), 1, "FAILED +service: 0 restarts, not running in 4 of 6")

    def test_bridge_hangs(self):
        """No line in the journal, no restart, memory as flat as it can be."""
        self.pi.cpu = lambda t: 8 if t < 0.5 * HOUR else 0
        self.assertResult(self.record(), 1, "FAILED +service: 0 restarts, not running in 0 of 6 "
                          r"samples, hung for 3600 s \(no CPU time\)$", "passed +CPU",
                          "passed +memory", "passed +journal")

    def test_bridge_hangs_and_goes_on(self):
        self.pi.cpu = lambda t: 0 if 0.5 * HOUR <= t < HOUR else 8
        self.assertResult(self.record(), 1, "FAILED +service: .*hung for 1800 s")

    def test_bridge_waits_for_a_moment(self):
        self.pi.stats_interval = 1
        self.pi.cpu = lambda t: 0 if t in (100, 110, 200, 210) else 8
        self.assertResult(self.record(hours=0.1, interval=10), 2,
                          "passed +service: 0 restarts, not running in 0 of 36 samples$")

    def test_clock_of_the_pi_jumps(self):
        self.at(0.5, setattr, self.pi, "wall_offset", 1.9e9)
        self.at(1, setattr, self.pi, "wall_offset", 1.7e9)
        self.assertResult(self.record(), 0, r"1\.5 of 1\.5 h",
                          r"passed +CPU: 8\.0 %.*highest 8\.0 %")


class KlipperLogTest(RecordCase):
    def test_errors_before_the_start_do_not_count(self):
        self.pi.klippy(SHUTDOWN)
        self.pi.klippy("Transition to shutdown state: Lost communication with MCU 'mcu'\n")
        self.assertResult(self.record(), 0, r"passed +klippy\.log: 0 errors")

    def test_shutdown_during_the_print(self):
        self.at(1.25, self.pi.klippy, SHUTDOWN)
        result = self.record()
        self.assertResult(
            result, 1, r"FAILED +klippy\.log: 3 errors", "passed +journal",
            r"  1\.25 h  Transition to shutdown state: MCU shutdown$",
            r"  1\.25 h  MCU 'mcu' shutdown: Timer too close \(2 times\)$")
        self.assertIn("look for private data", result.summary)

    def test_rotation(self):
        """Errors right before and right after midnight count once each; the
        settings that Klipper copies into the new file do not."""
        with open(self.pi.klippy_log + ".2026-12-20", "w") as f:    # of the day before
            f.write(SHUTDOWN)
        self.at(1, self.pi.klippy, "MCU 'mcu' shutdown: Timer too close\n")
        self.at(1, self.pi.rotate_klippy)
        self.at(1, self.pi.klippy, "Transition to shutdown state: Lost communication with "
                                   "MCU 'mcu'\n")
        self.assertResult(self.record(), 1, r"FAILED +klippy\.log: 2 errors in 97 new lines",
                          r"  1\.00 h  .*Timer too close$", r"  1\.00 h  .*Lost communication")

    def test_rotation_without_errors(self):
        self.at(1, self.pi.rotate_klippy)
        self.assertResult(self.record(), 0, r"passed +klippy\.log: 0 errors in 95 new lines")

    def test_rotation_next_to_unreadable_files(self):
        """Anything can lie next to the log; what comes after midnight counts
        all the same. (A folder, because it is unreadable on every system.)"""
        folder = os.path.join(self.pi.root, "logs [1]")     # not a pattern for glob
        os.mkdir(folder)
        self.pi.klippy_log = os.path.join(folder, "klippy.log")
        os.mkdir(self.pi.klippy_log + ".0")
        os.mkdir(self.pi.klippy_log + "s")
        self.at(0.5, self.pi.klippy, "MCU 'ebb' shutdown: Move queue overflow\n")
        self.at(0.5, self.pi.rotate_klippy)
        self.at(1.2, self.pi.klippy, SHUTDOWN)
        self.assertResult(self.record(), 1, r"FAILED +klippy\.log: 4 errors in 106 new lines",
                          r"passed +print: 1\.50 h")

    def test_old_file_is_deleted_at_the_rotation(self):
        """Another program may do that, and pack the old one."""
        def rotate():
            self.pi.klippy("MCU 'mcu' shutdown: Timer too close\n")
            self.pi.rotate_klippy()
            os.remove(self.pi.klippy_log + ".2026-12-21")
        self.at(1.24, rotate)
        self.assertResult(self.record(interval=100), 2, r"not measured +klippy\.log: 0 errors in "
                          r"\d+ new lines, some lines are gone")

    def test_new_file_with_the_inode_of_the_old_one(self):
        """Linux gives the number of a deleted file to the next new one."""
        def replace():
            self.pi.klippy("MCU 'mcu' shutdown: Timer too close\n")
            self.pi.flush_klippy()
            size = os.path.getsize(self.pi.klippy_log)
            with open(self.pi.klippy_log, "w") as f:
                f.write("a new file\n" * size)          # longer than the old one
        self.at(1.24, replace)
        self.assertResult(self.record(interval=100), 2, r"not measured +klippy\.log: 0 errors in "
                          r"\d+ new lines, some lines are gone")

    def test_log_disappears(self):
        def remove():
            self.pi.flush_klippy()
            os.remove(self.pi.klippy_log)
            self.pi.klippy_log += ".elsewhere"
            self.pi.klippy(SHUTDOWN)
        self.at(0.2, remove)
        result = self.record()
        self.assertResult(result, 2, r"not measured +klippy\.log: 0 errors in 0 new lines, could "
                          "not be read at the end", r"not measured +print: 0\.00 h")
        self.assertIn("? in klippy.log", result.printed)

    def test_log_is_away_for_a_moment(self):
        """Between renaming the old file and the first line of the new one."""
        def rename():
            self.pi.klippy("MCU 'mcu' shutdown: Move queue overflow\n")
            self.pi.rotate_klippy()
            self.pi.klippy_log += ".later"      # Klipper has not opened the new one yet

        def back():
            self.pi.klippy_log = self.pi.klippy_log[:-6]
            os.replace(self.pi.klippy_log + ".later", self.pi.klippy_log)
        self.at(1, rename)
        self.at(1.2, back)
        self.assertResult(self.record(), 1, r"FAILED +klippy\.log: 1 errors in 96 new lines")

    def test_log_is_away_at_one_look(self):
        """That alone is no reason to doubt the result: nothing got lost."""
        away = self.pi.klippy_log + ".away"
        self.at(0.9, lambda: (self.pi.flush_klippy(), os.rename(self.pi.klippy_log, away),
                              setattr(self.pi, "klippy_log", away)))
        self.at(1.1, lambda: (self.pi.flush_klippy(), os.rename(away, away[:-5]),
                              setattr(self.pi, "klippy_log", away[:-5])))
        result = self.record()
        self.assertResult(result, 0, r"passed +klippy\.log: 0 errors in 90 new lines")
        self.assertIn("? in klippy.log", result.printed)

    def test_emptied_log(self):
        def empty():
            self.pi.flush_klippy()
            open(self.pi.klippy_log, "w").close()
            self.pi.klippy("Transition to shutdown state: MCU 'mcu' spontaneous restart\n")
        self.at(1, empty)
        self.assertResult(self.record(), 1, r"FAILED +klippy\.log: 1 errors")

    def test_half_written_line_waits_for_its_end(self):
        path = os.path.join(self.pi.root, "x.log")
        with open(path, "wb") as f:
            f.write(b"old\n")
            f.flush()
            follower = rec.LogFollower(path)
            f.write(b"new\nTransition to shut")
            f.flush()
            self.assertEqual(list(follower.lines()), ["new"])
            self.assertEqual(list(follower.lines()), [])
            f.write(b"down state: \xc3\xa4\xff\n" + b"x" * 200000 + b"\n")
            f.flush()
            self.assertEqual(list(follower.lines()),
                             ["Transition to shutdown state: \u00e4\ufffd", "x" * 200000])

    def test_which_lines_count(self):
        """Texts from the sources of Klipper 0.11 to 0.13 and its master branch."""
        for line in ("Transition to shutdown state: MCU 'mcu' shutdown: Timer too close",
                     "Transition to shutdown state: Lost communication with MCU 'mcu'",
                     "Transition to shutdown state: MCU 'ebb' spontaneous restart",
                     "Transition to shutdown state: Shutdown due to M112 command",
                     "MCU 'ebb' shutdown: Move queue overflow",
                     # up to 0.12, if the first message of the MCU got lost
                     "Transition to shutdown state: Previous MCU 'mcu' shutdown: Timer too close",
                     "MCU 'mcu' is_shutdown: Timer too close",
                     "Start printer at Tue Dec 22 07:20:00 2026 (1.8 5.0)",
                     "serialhdl.error: Unable to obtain 'tmcuart_response' response",
                     "Error during homing move: Communication timeout during homing"):
            self.assertRegex(line, rec.KLIPPER_ERROR)
        for line in ("MCU 'ebb' shutdown: ",
                     "mcu 'mcu': Wait for identify_response",
                     "serialhdl.error: Unable to obtain 'identify_response' response",
                     "Unable to obtain tmc stepper_x phase",
                     "Receive: 00 1.0 1.0 12: shutdown clock=1 static_string_id=Timer too close",
                     "MCU 'mcu' config: CLOCK_FREQ=16000000 MCU=atmega2560",
                     "gcode = M117 Lost communication with MCU"):
            self.assertNotRegex(line, rec.KLIPPER_ERROR)

    def test_no_log(self):
        self.pi.klippy_log += ".wrong"
        with mock.patch.object(self.pi, "flush_klippy"):
            result = self.record()
        self.assertResult(result, 2, r"not measured +klippy\.log: not readable", "passed +journal",
                          "not measured +print: unknown")
        self.assertIn(" ? h printed", result.printed)
        self.assertIn("--klippy-log", result.printed)


class JournalTest(RecordCase):
    LOST = "12:34:56 SerialException: device reports readiness to read; retrying every 2 s"
    BACK = "12:35:04 display: MEL007-FW 0.4.0 on /dev/mel007"
    PICTURE = "12:35:04 framebuffer: /run/mel007/Xvfb_screen0, 480x320, 32 bpp, rotation 0"

    def test_errors_before_the_start_do_not_count(self):
        self.pi.log(self.LOST)
        self.pi.log(self.BACK)
        self.pi.log(self.PICTURE)
        self.assertResult(self.record(), 0, "passed +journal: 0 errors in 0 new lines")

    def test_errors_during_the_print(self):
        self.at(0.5, self.pi.log, self.LOST)
        self.at(0.5, self.pi.log, self.BACK)
        self.assertResult(self.record(), 1, "FAILED +journal: 1 errors in 2 new lines",
                          r"  0\.50 h  SerialException: device reports readiness to read; retrying")

    def test_error_after_the_last_status_line(self):
        self.at(0.04, self.pi.log, self.LOST)
        self.assertResult(self.record(hours=0.05, interval=rec.INTERVAL), 1,
                          "FAILED +journal: 1 errors in 1 new lines")

    def test_which_lines_count(self):
        good = ("06:23:19 python3-xlib missing, using xdotool",
                "06:23:19 Xvfb restarted, reopening",
                "stats updates=120 kb=5120 errors=0 reconnects=0 cpu=8.1")
        bad = ("Traceback (most recent call last):", "mel007_host.Mel007Error: no answer",
               "the display restarted by itself after a hang (watchdog)",
               "timeout: timed out; retrying every 2 s", "SomeException: x")
        for line in good + bad:
            self.at(1, self.pi.log, line)
        self.at(1, self.pi.log, "mel007-screen.service: Failed with result 'exit-code'.", 4)
        self.at(1, self.pi.log, "mel007-screen.service: Consumed 25min CPU time.", 5)
        self.assertResult(self.record(), 1, "FAILED +journal: 6 errors in 10 new lines")

    def test_restart_of_moonraker(self):
        """Only the sounds are missing meanwhile. A bug still counts."""
        away = "12:34:56 no connection to Moonraker at ~/moonraker.sock (%s), trying again"
        for reason in ("ConnectionError: closed by Moonraker",
                       "FileNotFoundError: [Errno 2] No such file or directory"):
            self.at(1, self.pi.log, away % reason)
        self.at(1, self.pi.log, "12:35:04 connected to Moonraker")
        self.assertResult(self.record(), 0, "passed +journal: 0 errors in 3 new lines")
        self.pi.out += "2"
        self.at(1, self.pi.log, "12:36:00 a bug in the connection to Moonraker "
                                "(KeyError: 'x'), trying again")
        self.at(1, self.pi.log, "12:36:00 " + self.LOST[9:])
        self.assertResult(self.record(), 1, "FAILED +journal: 2 errors in 2 new lines")

    def test_texts_of_the_bridge(self):
        """The recorder looks for these. If the bridge says it in another way
        one day, the recorder would no longer see any problem."""
        with open(os.path.join(ROOT, "pi", "mel007_screen.py"), encoding="utf-8") as f:
            bridge = f.read()
        self.assertIn('; retrying every 2 s"', bridge)
        self.assertIn('log("display: %s on %s', bridge)
        self.assertIn('log("framebuffer: %s', bridge)
        with open(os.path.join(ROOT, "pi", "mel007_moonraker.py"), encoding="utf-8") as f:
            self.assertIn('"%s%%s" %% self._path' % rec.NO_MOONRAKER, f.read())
        self.assertTrue(os.path.exists(
            os.path.join(ROOT, "pi", "systemd", rec.SERVICE + ".service")))

    def test_lost_display_before_the_start(self):
        """The bridge reports it only once, so nothing new would come."""
        self.pi.log(self.LOST)
        result = self.record()
        self.assertEqual(result.code, 2)
        self.assertIn("the bridge has a problem: SerialException", result.printed)
        self.assertFalse(os.path.exists(self.pi.out))

    def test_display_answers_but_there_is_no_picture(self):
        """Without Xvfb, a bridge up to 0.4 finds the display again and again,
        but repeats neither the error nor the line about the framebuffer."""
        self.pi.log("06:23:20 FileNotFoundError: [Errno 2] No such file or directory: "
                    "'/run/mel007/Xvfb_screen0'; retrying every 2 s")
        for _ in range(3):
            self.pi.log(self.BACK)
        result = self.record()
        self.assertEqual(result.code, 2)
        self.assertIn("the bridge has a problem: FileNotFoundError", result.printed)

    def test_long_time_since_the_last_connection(self):
        """A bridge that writes statistics every hour, for some days."""
        stats = "stats updates=120 kb=5120 errors=0 reconnects=0 cpu=8.1"
        for _ in range(100):
            self.pi.log(stats)
        self.assertResult(self.record(), 0, r"display: MEL007-FW 0\.4\.0$")
        self.pi.log(self.LOST)
        for _ in range(100):
            self.pi.log(stats)
        self.assertIn("the bridge has a problem: SerialException", self.record().printed)

    def test_partly_readable(self):
        """Without the group systemd-journal, but as the user of the bridge:
        its own lines are there, those of systemd about it are not."""
        works = self.pi.programs["journalctl"]
        self.pi.programs["journalctl"] = lambda *options: works(*options)[:2] + (
            "Hint: You are currently not seeing messages from other users and the system.\n"
            "      Users in groups 'adm', 'systemd-journal' can see all messages.\n"
            "      Pass -q to turn off this notice.\n",)
        self.at(1, self.pi.log, "stats updates=120")
        result = self.record()
        self.assertResult(result, 2, "not measured +journal: 0 errors in 1 new lines, those of "
                          "systemd are not readable", r"display: MEL007-FW 0\.4\.0$")
        self.assertRegex(result.printed, "warning: .* systemd .*usermod -aG systemd-journal")
        self.pi.out += "2"
        self.at(1.6, self.pi.log, self.LOST)
        self.assertResult(self.record(hours=3), 1, "FAILED +journal: 1 errors in 1 new lines")

    def test_not_readable(self):
        for answer in ((1, "", "No journal files were opened due to insufficient permissions.\n"),
                       (0, "-- No entries --\n", "Hint: You are currently not seeing messages from "
                        "other users and the system.\n")):
            with self.subTest(answer=answer):
                self.pi.programs["journalctl"] = lambda *_, answer=answer: answer
                result = self.record()
                self.assertResult(result, 2, "not measured +journal: not readable",
                                  "passed +klippy")
                self.assertIn("systemd-journal", result.printed)
                self.assertIn("? in the journal, 0 in klippy.log", result.printed)
                self.pi.out += "2"

    def test_no_journalctl(self):
        self.pi.programs["journalctl"] = mock.Mock(side_effect=FileNotFoundError("journalctl"))
        self.assertResult(self.record(), 2, "not measured +journal: not readable")

    def test_no_lines_yet(self):
        self.pi.journal.clear()
        self.at(1, self.pi.log, self.LOST)
        self.assertResult(self.record(), 1, "FAILED +journal: 1 errors in 1 new lines")

    def test_old_lines_are_deleted(self):
        """journald keeps a limited amount: the line that was read last may be gone."""
        for hours in (0.6, 1.1):
            self.at(hours, self.pi.journal.clear)
            self.at(hours, self.pi.log, self.LOST)
            self.at(hours, self.pi.log, self.BACK)
        self.assertResult(self.record(), 1, "FAILED +journal: 2 errors in 4 new lines")

    def test_journalctl_fails_for_a_while(self):
        works = self.pi.programs["journalctl"]
        timeout = mock.Mock(side_effect=subprocess.TimeoutExpired("journalctl", 60))
        self.at(0.4, self.pi.programs.update, {"journalctl": timeout})
        self.at(0.6, self.pi.log, self.LOST)
        self.at(1.1, self.pi.programs.update, {"journalctl": works})
        self.assertResult(self.record(), 1, "FAILED +journal: 1 errors in 1 new lines")
        self.assertEqual(timeout.call_count, 3)

    def test_journalctl_fails_at_the_end(self):
        self.at(1.2, self.pi.programs.update, {"journalctl": lambda *_: (1, "", "Failed")})
        self.assertResult(self.record(), 2, "not measured +journal: .*failed at the end")

    def test_bytes_instead_of_text(self):
        """journalctl does that with lines that contain control characters."""
        self.at(1, self.pi.log, list(b"ValueError: \x1b[31m\xff"))
        self.at(1, self.pi.log, None)
        self.assertResult(self.record(), 1, "FAILED +journal: 1 errors in 2 new lines",
                          r"  1\.00 h  ValueError: \?\[31m\?$")


class PublicSummaryTest(RecordCase):
    def test_nothing_personal(self):
        self.at(1, self.pi.log, "OSError: /home/somebody/mel007/pi/mel007_screen.py is gone")
        summary = self.record().summary
        self.assertIn("OSError: ~/mel007/pi/mel007_screen.py is gone", summary)
        for word in ("somebody", self.pi.root, os.path.basename(self.pi.root), self.pi.out):
            self.assertNotIn(word, summary)

    def test_long_lines_are_cut(self):
        self.at(1, self.pi.log, "OSError: " + "x" * 5000)
        self.assertLess(max(map(len, self.record().summary.split("\n"))), 220)

    def test_only_20_lines_are_quoted(self):
        for i in range(50):
            self.at(1 + i / 100, self.pi.log, "OSError: number %d" % i)
            self.at(1 + i / 100, self.pi.klippy, "MCU 'mcu' shutdown: number %d\n" % i)
        result = self.record()
        self.assertResult(result, 1, "FAILED +journal: 50 errors",
                          r"FAILED +klippy\.log: 50 errors", r"\.\.\. and 80 more$")
        times = re.findall(r"(?m)^ +(\d\.\d\d) h  ", result.summary)
        self.assertEqual((len(times), times), (20, sorted(times)))     # the first ones of both logs
        self.assertIn("MCU 'mcu' shutdown: number 0", result.summary)


class PowerTest(RecordCase):
    def test_problem_during_the_test(self):
        # between two samples: only the "has happened" bit tells
        self.at(1, setattr, self.pi, "throttled", 0x10000)
        self.assertResult(self.record(), 0, "power supply and throttling: under-voltage$")

    def test_problem_before_the_test(self):
        self.pi.throttled = 0x50000
        self.at(1, setattr, self.pi, "throttled", 0x50002)
        self.assertResult(self.record(), 0, "power supply and throttling: frequency capped "
                          r"\(there were problems before the test\)$")

    def test_without_vcgencmd(self):
        """Another computer, without a sensor and a model name as well."""
        self.pi.programs["vcgencmd"] = mock.Mock(side_effect=FileNotFoundError("vcgencmd"))
        os.remove(self.pi.path("sys/class/thermal/thermal_zone0/temp"))
        os.remove(self.pi.path("proc/device-tree/model"))
        result = self.record()
        self.assertResult(result, 0, "power supply and throttling: unknown")
        self.assertNotRegex(result.summary, "computer:|temperature:")
        self.assertEqual(self.pi.calls.count("vcgencmd"), 1)        # does not try again and again
        self.assertEqual((result.rows[0]["temperature_c"], result.rows[0]["throttled"]), ("", ""))


class EndTest(RecordCase):
    def test_abort(self):
        """Right at the end, because the print is ready."""
        self.at(1.501, setattr, self.pi, "stopped", True)
        result = self.record(hours=1.55)
        self.assertResult(result, 0, r".*PASSED, ended early$", r"1\.5 of 1\.55 h recorded")
        self.assertIn("PASSED, ended early", result.printed)

    def test_abort_long_before_the_end(self):
        """Everything is fine so far, but the test asks for 8 hours."""
        self.at(1.501, setattr, self.pi, "stopped", True)
        self.assertResult(self.record(hours=8), 2, ".*NOT COMPLETE, ended early$",
                          r"1\.5 of 8 h recorded", "passed +CPU", "passed +memory",
                          r"not measured +print: 1\.5\d h, at least 7\.60 h needed")

    def test_abort_after_an_error(self):
        self.at(1.01, self.pi.log, "ValueError: x")
        self.at(1.01, self.pi.klippy, SHUTDOWN)
        self.at(1.02, setattr, self.pi, "stopped", True)
        self.assertResult(self.record(), 1, "FAILED +journal: 1 errors",
                          r"FAILED +klippy\.log: 3 errors")

    def test_abort_at_once(self):
        self.pi.stopped = True
        self.assertResult(self.record(), 2, "not measured +CPU$", r"0\.0 of 1\.5 h recorded")

    def test_results_are_on_the_disk_all_the_time(self):
        def power_cut():
            self.assertRegex(self.read("summary.txt"), r"\AMEL007 endurance test: still running\n"
                             r"1\.0 of 1\.5 h recorded")
            self.assertEqual(self.read("samples.csv").count("\n"), 1 + 4)
            self.assertEqual(fsync.call_count, 2 * 4)       # not only in the memory
            self.pi.stopped = True
        self.at(1.01, power_cut)
        with mock.patch.object(rec.os, "fsync", wraps=os.fsync) as fsync:
            self.record()
        self.assertTrue(self.pi.stopped)

    def test_disk_is_full_for_a_while(self):
        """It goes on with the measuring and saves again when there is space."""
        card = SdCard()
        self.at(0.3, setattr, card, "full", True)
        self.at(0.9, setattr, card, "full", False)
        with mock.patch.object(rec, "open", card.open, create=True):
            result = self.record()
        self.assertResult(result, 0, r"1\.5 of 1\.5 h recorded")
        self.assertIn("warning: cannot save the results: [Errno %d]" % errno.ENOSPC, result.printed)
        self.assertEqual([int(row["elapsed_s"]) for row in result.rows],
                         [900, 1800, 2700, 3600, 4500, 5400])

    def test_disk_is_full_until_the_end(self):
        """The result of many hours is at least on the terminal."""
        for code, line in enumerate(("passed +journal: 0", "FAILED +journal: 1")):
            with self.subTest(line):
                self.pi = FakePi(os.path.join(self.pi.root, "pi"))
                if code:
                    self.at(0.5, self.pi.log, "ValueError: x")
                card = SdCard()
                self.at(1.1, setattr, card, "full", True)
                with mock.patch.object(rec, "open", card.open, create=True):
                    result = self.record()
                self.assertEqual(result.code, code)
                self.assertIn("warning: cannot save the results", result.printed)
                self.assertRegex(result.printed, "(?m)^" + line)
                # as of the last time that worked
                self.assertRegex(result.summary, r"still running\n1\.0 of 1\.5 h")

    def test_disk_is_full_at_the_start(self):
        card = SdCard()
        card.full = True
        with mock.patch.object(rec, "open", card.open, create=True):
            self.pi.flush_klippy()
            with contextlib.redirect_stdout(io.StringIO()) as printed:
                code = rec.main(["--out", self.pi.out, "--klippy-log", self.pi.klippy_log],
                                root=self.pi.root, run=self.pi.run, clock=self.pi)
        self.assertEqual((code, self.pi.t), (2, 0))         # not after 8 hours
        self.assertIn("cannot save the results", printed.getvalue())

    def test_mistake_in_the_program(self):
        """Python would end with exit code 1, which means "failed"."""
        self.at(1, self.pi.programs.update, {"vcgencmd": lambda *_: 1 // 0})
        result = self.record()
        self.assertEqual(result.code, 2)
        self.assertIn("ZeroDivisionError", result.printed)

    def test_real_clock_and_signals(self):
        """The whole program as it runs on the Pi, only shorter."""
        self.pi.flush_klippy()
        for name in ("SIGTERM", "SIGINT", "SIGHUP"):
            number = getattr(signal, name, None)
            if number is None:                  # Windows has no SIGHUP
                continue
            self.addCleanup(signal.signal, number, signal.getsignal(number))
            signal.signal(number, lambda *_: None)
            with self.subTest(signal=name), mock.patch.object(rec, "INTERVAL", 0.1), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.pi.out = os.path.join(self.pi.root, name)
                timer = threading.Timer(0.5, signal.raise_signal, [number])
                timer.start()
                code = rec.main(["--hours=0.003", "--out", self.pi.out,
                                 "--klippy-log", self.pi.klippy_log],
                                root=self.pi.root, run=self.pi.run)
                timer.join()
                self.assertEqual(code, 2)
                self.assertRegex(self.read("summary.txt"),
                                 r"\AMEL007 endurance test: NOT COMPLETE, ended early\n"
                                 r"0\.0 of 0\.003 h recorded")
                self.assertGreater(self.read("samples.csv").count("\n"), 1)

    def test_eight_hours_if_nothing_else_is_said(self):
        self.pi.stopped = True
        self.pi.flush_klippy()
        with contextlib.redirect_stdout(io.StringIO()) as printed:
            rec.main(["--out", self.pi.out, "--klippy-log", self.pi.klippy_log],
                     root=self.pi.root, run=self.pi.run, clock=self.pi)
        self.assertIn("0.0 of 8 h recorded", printed.getvalue())

    def test_closed_terminal(self):
        with mock.patch("builtins.print", side_effect=OSError(5, "Input/output error")) as dead:
            result = self.record()
        self.assertResult(result, 0)
        self.assertGreater(dead.call_count, 0)

    def test_folder_with_older_results(self):
        self.record()
        before = self.read("samples.csv"), self.read("summary.txt")
        result = self.record()
        self.assertEqual(result.code, 2)
        self.assertRegex(result.printed, r"\d cannot save the results: .*samples\.csv")
        self.assertEqual((self.read("samples.csv"), self.read("summary.txt")), before)

    def test_default_folder(self):
        logs = os.path.join(self.home, "printer_data", "logs")
        os.makedirs(logs)
        self.pi.klippy_log = os.path.join(logs, "klippy.log")
        self.pi.flush_klippy()
        with mock.patch.object(rec, "INTERVAL", 600), contextlib.redirect_stdout(io.StringIO()):
            for options in ([], ["--out=~/results"]):       # a shell leaves this ~ as it is
                rec.main(["--hours", "0.2", *options],
                         root=self.pi.root, run=self.pi.run, clock=self.pi)
        self.assertEqual(sorted(os.listdir(self.home)),
                         ["mel007-record", "printer_data", "results"])
        records = os.path.join(self.home, "mel007-record")
        folder, = os.listdir(records)
        self.assertRegex(folder, r"^\d{4}-\d\d-\d\d_\d\d-\d\d-\d\d$")
        self.assertEqual(sorted(os.listdir(os.path.join(records, folder))),
                         ["samples.csv", "summary.txt"])


class CannotMeasureTest(RecordCase):
    def assertRefuses(self, text):
        result = self.record()
        self.assertEqual(result.code, 2)
        self.assertIn(text, result.printed)
        self.assertFalse(os.path.exists(self.pi.out))

    def test_no_proc(self):
        os.remove(self.pi.path("proc/stat"))
        self.assertRefuses("no /proc/stat")

    def test_no_systemctl(self):
        self.pi.programs["systemctl"] = mock.Mock(side_effect=FileNotFoundError("systemctl"))
        self.assertRefuses("systemctl does not work here")

    def test_service_not_installed(self):
        self.pi.programs["systemctl"] = lambda *_: (0, "MainPID=0\nLoadState=not-found\n", "")
        self.assertRefuses("service mel007-screen: not-found")

    def test_service_not_running(self):
        self.pi.pid = 0
        self.assertRefuses("service mel007-screen does not run")

    def test_wrong_options(self):
        for hours in ("0", "-1", "nan"):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as e:
                rec.main(["--hours=" + hours], root=self.pi.root, run=self.pi.run, clock=self.pi)
            self.assertEqual(e.exception.code, 2)


class RealPartsTest(unittest.TestCase):
    """What the simulated Pi replaces."""

    def setUp(self):
        self.signals = [getattr(signal, name) for name in ("SIGINT", "SIGTERM", "SIGHUP")
                        if hasattr(signal, name)]       # Windows has no SIGHUP
        for number in self.signals:
            self.addCleanup(signal.signal, number, signal.getsignal(number))

    def test_signals_end_the_test(self):
        for number in self.signals:
            with self.subTest(signal=number):
                signal.signal(number, signal.SIG_DFL)   # also if the tests run with nohup
                clock = rec.Clock()
                rec.stop_on_signals(clock)
                self.assertFalse(clock.stopped)
                signal.raise_signal(number)
                self.assertTrue(clock.stopped)

    def test_ignored_signal_stays_ignored(self):
        """nohup starts a program with SIGHUP ignored."""
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        rec.stop_on_signals(rec.Clock())
        self.assertEqual(signal.getsignal(signal.SIGTERM), signal.SIG_IGN)

    def test_waiting(self):
        clock = rec.Clock()
        begin = clock.monotonic()
        clock.wait_until(begin + 0.05)
        self.assertGreaterEqual(clock.monotonic(), begin + 0.05)
        clock.wait_until(begin)                     # already over
        threading.Timer(0.1, clock.stop).start()
        clock.wait_until(begin + 60)
        self.assertLess(clock.monotonic(), begin + 30)

    def test_run_command(self):
        # In English, because the recorder looks for some words of journalctl
        code = ("import os, sys; print(os.environ['LC_ALL']); print('err', file=sys.stderr); "
                "sys.exit(3)")
        exit_code, out, err = rec.run_command(sys.executable, "-c", code)
        self.assertEqual((exit_code, out.strip(), err.strip()), (3, "C", "err"))

    def test_output_on_a_full_disk(self):
        """nohup writes to a file. When there is space again, nothing is lost."""
        card = SdCard()
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "nohup.out")
            with card.open(path, "w", encoding="utf-8") as f, contextlib.redirect_stdout(f):
                for card.full, text in ((False, "one"), (True, "two"), (False, "three")):
                    rec.say(text)
            with open(path, encoding="utf-8") as f:
                self.assertEqual([line.split()[1] for line in f], ["one", "two", "three"])

    def test_exit_code_without_a_terminal(self):
        """Python turns it into 120 if the last output fails."""
        program = subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv[1])\n"
             "import mel007_record as rec; sys.stdin.read(); rec.say('x'); rec.leave(1)",
             os.path.join(ROOT, "pi")],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        program.stdout.close()                  # nobody listens any more
        program.stdin.close()
        self.assertEqual((program.wait(60), program.stderr.read()), (1, b""))
        program.stderr.close()

    @unittest.skipUnless(os.path.exists("/proc/self/stat"), "needs Linux")
    def test_real_proc(self):
        process = rec.read_process("/", os.getpid())
        self.assertAlmostEqual(process.ticks / rec.TICKS, sum(os.times()[:4]), delta=1)
        self.assertGreater(process.memory, 1)
        self.assertGreater(process.resident, 1)
        self.assertEqual(process.id, rec.read_process("/", os.getpid()).id)
        busy, total = rec.read_cores("/")
        self.assertTrue(0 < busy < total)


if __name__ == "__main__":
    unittest.main()
