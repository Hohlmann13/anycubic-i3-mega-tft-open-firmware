#!/usr/bin/env python3
# Endurance test: watches the screen bridge (service mel007-screen) during a
# long print and says at the end whether the test passed. Runs on the Pi, only
# reads and needs no sudo:
#
#   python3 pi/mel007_record.py --hours 8
#   nohup python3 pi/mel007_record.py --hours 8 &     (SSH may be closed)
#
# Passed means: a file was printed nearly all the time, the bridge needs less
# than 15 % of one core on average, its memory does not grow, the service runs
# without a restart or a hang, and neither its journal nor klippy.log get new
# errors. Ctrl-C, SIGTERM and SIGHUP end the test early, with the same summary.
# Exit code: 0 passed, 1 failed, 2 not or not completely measured.
#
# Results in ~/mel007-record/<date-time>/: summary.txt, and samples.csv with a
# line every 10 s. There memory_mb is what the bridge needs for itself (this
# is judged), resident_mb includes the program files that are in memory.
#
# Do not restart Klipper during the test, and end the test before you switch
# the printer off: Klipper then loses the mainboard. Both count as errors.
#
# This file may be distributed under the terms of the GNU GPLv3 license.
import argparse
import collections
import glob
import json
import os
import re
import signal
import subprocess
import sys
import time
import traceback

SERVICE = "mel007-screen"
INTERVAL = 10               # seconds from sample to sample
REPORT = 600                # seconds from status line to status line
WARM_UP = 1800              # seconds until the memory of a new process counts
TREND_TIME = 3600           # seconds of memory samples that a trend needs
HUNG = 30                   # seconds without a sign of life
PRINT_SHARE = 0.95          # part of the test in which a file must be printed
STATS_INTERVAL = 1          # seconds from "Stats" line to line in klippy.log
MAX_QUOTED = 20             # log lines in the summary
# CPU times in /proc count in ticks, this many per second (no sysconf: Windows,
# where only the tests run)
TICKS = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100

# Errors in the journal, besides everything that systemd marks as a warning or
# worse. The bridge ends each of its error lines with "retrying every 2 s".
BRIDGE_ERROR = re.compile(r"retrying every|Traceback \(most recent|(?:Error|Exception)\b"
                          r"|after a hang")
# Only the sounds are missing then, and Moonraker restarts with every update of
# itself: that is no error of the bridge, whatever the reason in the line is.
NO_MOONRAKER = "no connection to Moonraker at "

# Errors in klippy.log (texts from Klipper 0.11 to 0.13 and its master branch).
# Every shutdown writes "Transition to shutdown state"; the line with the
# reason ("Timer too close", "Move queue overflow", ...) belongs to the MCU that
# stopped, the others get an empty one. Up to 0.12 it can also be "is_shutdown",
# if the first message of the MCU got lost. "Start printer" means that Klipper
# was started again: a crash leaves no other trace. "identify_response" is only
# a slow start.
KLIPPER_ERROR = re.compile(r"^Transition to shutdown state: "
                           r"|^MCU '[^']*' (?:is_)?shutdown: \S"
                           r"|^Start printer at "
                           r"|Unable to obtain '(?!identify_response')[^']*' response"
                           r"|Communication timeout during homing")
MCU_COUNTERS = re.compile(r"(\S+): mcu_awake=.*?bytes_retransmit=(\d+) bytes_invalid=(\d+)")

THROTTLED = ("under-voltage", "frequency capped", "throttled", "temperature limit")
RESULTS = {True: "passed", False: "FAILED", None: "not measured"}


class CannotMeasure(Exception):
    """Something the test needs is missing; the text says what."""


def cell(form, value):
    """A field of samples.csv, empty if there is no value."""
    return "" if value is None else form % value


class Clock:
    """Time and waiting. The tests replace it to run through hours in a second."""

    def __init__(self):
        self.stopped = False

    def stop(self, *_signal):
        self.stopped = True

    def time(self):
        return time.time()

    def monotonic(self):            # for intervals: never jumps when the Pi sets its clock
        return time.monotonic()

    def wait_until(self, moment):
        while not self.stopped and time.monotonic() < moment:
            # short naps, because a signal does not wake time.sleep()
            time.sleep(min(1, max(0, moment - time.monotonic())))


def stop_on_signals(clock):
    for name in ("SIGINT", "SIGTERM", "SIGHUP"):
        number = getattr(signal, name, None)
        # nohup works by ignoring SIGHUP: that has to stay
        if number is not None and signal.getsignal(number) != signal.SIG_IGN:
            signal.signal(number, clock.stop)


def run_command(*command):
    """Runs a program and returns (exit code, output, error output)."""
    done = subprocess.run(
        command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        encoding="utf-8", errors="replace", timeout=60, env=dict(os.environ, LC_ALL="C"),
        start_new_session=True)     # Ctrl-C is meant for us, not for journalctl
    return done.returncode, done.stdout, done.stderr


def say(text):
    """Prints a line. The test goes on without a terminal (SSH was closed) and
    with a full disk (nohup writes to a file)."""
    try:
        print(time.strftime("%H:%M:%S"), text, flush=True)
    except (OSError, ValueError):
        pass


def leave(code):
    """Ends the program. If the last lines cannot be printed, Python would try
    it once more and then end with 120, whatever the result is."""
    try:
        print(end="", flush=True)
    except OSError:             # so the rest goes nowhere
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
    sys.exit(code)


# ---- what the Pi says about itself ----

def read_text(*path):
    with open(os.path.join(*path), encoding="utf-8", errors="replace") as f:
        return f.read()


def main_pid(run):
    """Process number of the service, 0 if it does not run at the moment."""
    try:
        _code, out, err = run("systemctl", "show", SERVICE, "-p", "LoadState", "-p", "MainPID")
    except (OSError, subprocess.SubprocessError) as e:
        raise CannotMeasure("systemctl does not work here: %s" % e) from e
    state = dict(line.split("=", 1) for line in out.split("\n") if "=" in line)
    if state.get("LoadState") != "loaded":
        raise CannotMeasure("service %s: %s; is the bridge installed?"
                            % (SERVICE, state.get("LoadState") or err.strip()))
    return int(state.get("MainPID", 0))


Process = collections.namedtuple("Process", "id ticks memory resident")


def read_process(root, pid):
    """CPU ticks and memory (MB) of a process, None if it does not run."""
    try:
        # behind the name, which may contain spaces and brackets
        stat = read_text(root, "proc", str(pid), "stat").rpartition(")")[2].split()
        status = read_text(root, "proc", str(pid), "status")
    except OSError:
        return None
    kb = dict(re.findall(r"^(\w+):\s+(\d+) kB$", status, re.MULTILINE))
    if "VmRSS" not in kb or len(stat) < 20:     # has just ended
        return None
    resident, files, swapped = (int(kb.get(key, 0)) / 1024
                                for key in ("VmRSS", "RssFile", "VmSwap"))
    return Process(
        id=(pid, stat[19]),         # with its start time, because numbers are used again
        # user and system time of all threads, then of finished children (xdotool)
        ticks=sum(int(v) for v in stat[11:15]),
        # Pages of files (Python, numpy) come and go with the free memory of
        # the Pi; swapped memory still belongs to the bridge.
        memory=resident - files + swapped,
        resident=resident)


def read_cores(root):
    """(busy, all) ticks of all cores together."""
    ticks = [int(v) for v in read_text(root, "proc", "stat").split("\n")[0].split()[1:9]]
    return sum(ticks) - ticks[3] - ticks[4], sum(ticks)     # idle, waiting for the disk


def read_temperature(root):
    try:
        return int(read_text(root, "sys", "class", "thermal", "thermal_zone0", "temp")) / 1000
    except (OSError, ValueError):
        return None


def read_throttled(run):
    """Bits 0-3: now (names in THROTTLED), bits 16-19: at some time since the
    Pi was started. None without vcgencmd."""
    try:
        return int(run("vcgencmd", "get_throttled")[1].strip().split("=")[1], 16)
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return None


# ---- the logs ----

class ErrorLines:
    """Counts error lines and keeps the first different ones for the summary."""

    def __init__(self):
        self.total = 0
        self.quotes = {}            # text: [seconds since the start, how often]

    def add(self, seconds, line):
        self.total += 1
        # a summary for the public: no user name, no control characters
        text = re.sub(r"[^ -~]", "?", re.sub(r"/home/[^/\s]+", "~", line.strip()))[:200]
        if text in self.quotes:
            self.quotes[text][1] += 1
        elif len(self.quotes) < MAX_QUOTED:
            self.quotes[text] = [seconds, 1]


class LogFollower:
    """Reads what is appended to a log file. Klipper renames its log at
    midnight (klippy.log.2026-12-31) and starts a new one."""

    TAIL = 200

    def __init__(self, path):
        self.path = path
        with open(path, "rb") as f:
            st = os.fstat(f.fileno())
            self.inode, self.pos = st.st_ino, st.st_size
            self.tail = self.text_before(f)
        self.gap = False            # the end of a file was not found

    def text_before(self, f):
        """The last bytes before our position."""
        size = min(self.pos, self.TAIL)
        f.seek(self.pos - size)
        return f.read(size)

    def is_ours(self, f):
        """The file we have read so far? The inode alone does not tell: a new
        file can get the one of a deleted file. The "Stats" in the last lines
        are different every second."""
        return os.fstat(f.fileno()).st_ino == self.inode and self.text_before(f) == self.tail

    def lines(self):
        """The new complete lines."""
        with open(self.path, "rb") as f:
            if not self.is_ours(f):             # renamed, deleted or emptied
                yield from self.rest_of_renamed()
                self.inode, self.pos, self.tail = os.fstat(f.fileno()).st_ino, 0, b""
            yield from self.read(f)

    def rest_of_renamed(self):
        for name in glob.glob(glob.escape(self.path) + "*"):
            try:
                with open(name, "rb") as f:
                    if self.is_ours(f):
                        yield from self.read(f)
                        return
            except OSError:         # a folder, or a file that only root may read
                pass
        self.gap = True

    def read(self, f):
        f.seek(self.pos)
        rest = b""
        while True:
            block = f.read(1 << 16)
            if not block:
                return
            lines = (rest + block).split(b"\n")
            rest = lines.pop()                  # not complete yet
            for line in lines:
                self.pos += len(line) + 1
                self.tail = (self.tail + line + b"\n")[-self.TAIL:]
                yield line.decode("utf-8", "replace")


class KlipperLog:
    """MCU errors and the counters of the serial links from klippy.log."""

    def __init__(self, path):
        try:
            self.log = LogFollower(path)
        except OSError as e:
            raise CannotMeasure("cannot read %s, use --klippy-log" % path) from e
        self.total = 0                          # new lines
        self.errors = ErrorLines()
        self.now = 0                            # time of the last look into the log
        self.readable = True                    # ... and whether it worked
        self.last_stats = None                  # time of the last "Stats" line
        self.in_print = False                   # ... and whether a file was printed then
        self.printing = 0                       # seconds
        self.last, self.grown = {}, {}          # MCU: [bytes_retransmit, bytes_invalid]

    @property
    def missing(self):
        """Why the check is not complete, None if it is."""
        if not self.readable:
            return "could not be read at the end"
        if self.log.gap:
            return "some lines are gone with a deleted file"
        if self.last_stats is None:
            return "nothing from a working Klipper (idle printer, or another log file?)"
        # After a print there are always some "Stats" without a file
        if self.in_print and self.now - self.last_stats >= HUNG:
            return "then silence in the middle of the print"
        return None

    def read(self, seconds):
        self.now = seconds
        try:
            for line in self.log.lines():
                self.total += 1
                if line.startswith("Stats "):   # every second, unless the printer is idle
                    self.last_stats = seconds
                    self.read_stats(line)
                elif KLIPPER_ERROR.search(line):
                    self.errors.add(seconds, line)
            self.readable = True
        except OSError:                         # just being renamed: works next time
            self.readable = False

    def read_stats(self, line):
        self.in_print = " sd_pos=" in line      # only while a file is printed
        self.printing += STATS_INTERVAL * self.in_print
        for mcu, *values in MCU_COUNTERS.findall(line):
            values = [int(v) for v in values]
            last = self.last.get(mcu, values)
            # they start at 0 again when Klipper connects anew
            new = [v - old if v >= old else v for v, old in zip(values, last)]
            self.grown[mcu] = [a + b for a, b in zip(self.grown.get(mcu, [0, 0]), new)]
            self.last[mcu] = values


class Journal:
    """What the service writes to the journal from now on."""

    def __init__(self, run, start):
        self.run, self.start = run, start
        self.cursor = None                      # the last line that was read
        self.total = 0                          # new lines
        self.errors = ErrorLines()
        self.missing = None                     # why the check is not complete
        self.hidden = False                     # sees only the lines of the bridge itself
        recent = self.ask("-n", "1000")         # goes back for days
        allowed = "; allowed after 'sudo usermod -aG systemd-journal $USER' and a new login"
        if recent is None:
            raise CannotMeasure("cannot read the journal of " + SERVICE + allowed)
        if self.hidden:
            say("warning: cannot read what systemd writes about " + SERVICE + allowed)
        # The bridge reports a problem only once. If it lost the display before
        # the start, 8 hours without a new line would look like a pass.
        self.problem = self.display = None
        for entry in recent:
            text = self.text(entry)
            if "retrying every" in text:
                self.problem = text
            elif text.startswith("display: "):
                self.display = text.split(" on ")[0]    # with its version, without the port
            elif text.startswith("framebuffer: "):
                # Works (again). The line of the display is no proof: bridges
                # up to 0.4 repeat it all the time while Xvfb is missing.
                self.problem = None

    def ask(self, *options):
        """New entries of the service from journalctl, None if that failed."""
        try:
            code, out, err = self.run("journalctl", "-u", SERVICE, "-o", "json",
                                      "--output-fields=MESSAGE,PRIORITY", *options)
            entries = [json.loads(line) for line in out.split("\n") if line.startswith("{")]
        except (OSError, subprocess.SubprocessError, ValueError):
            return None
        if code or (err.strip() and not entries and not self.cursor):   # no rights
            return None
        # Everybody may see the lines of his own programs, and so those of the
        # bridge, but not everybody may see what systemd writes about it.
        self.hidden = "not seeing messages" in err
        # --cursor starts with the line that was read last. --after-cursor would
        # leave it out, but systemd before 256 skips one line without looking at
        # it: the first new one, if the old one was deleted in the meantime.
        if entries and entries[0]["__CURSOR"] == self.cursor:
            del entries[0]
        if entries:
            self.cursor = entries[-1]["__CURSOR"]
        return entries

    @staticmethod
    def text(entry):
        message = entry.get("MESSAGE") or ""    # null if it is very long
        if isinstance(message, list):           # bytes, if it is no clean text
            message = bytes(message).decode("utf-8", "replace")
        return re.sub(r"^\d\d:\d\d:\d\d ", "", message)      # the time of the bridge's log()

    def read(self):
        entries = self.ask(*(["--cursor", self.cursor] if self.cursor else []))
        # after a failure the next call gets everything
        self.missing = ("journalctl failed at the end" if entries is None else
                        "those of systemd are not readable" if self.hidden else None)
        for entry in entries or []:
            self.total += 1
            text = self.text(entry)
            if int(entry.get("PRIORITY", 6)) <= 4 or (
                    BRIDGE_ERROR.search(text) and not text.startswith(NO_MOONRAKER)):
                self.errors.add(int(entry["__MONOTONIC_TIMESTAMP"]) / 1e6 - self.start, text)


# ---- the test ----

def slope(points):
    """Slope of the straight line that fits (x, y) points best (least squares)."""
    mean_x = sum(x for x, _ in points) / len(points)
    mean_y = sum(y for _, y in points) / len(points)
    return (sum((x - mean_x) * (y - mean_y) for x, y in points)
            / sum((x - mean_x) ** 2 for x, _ in points))


class Recorder:
    """Takes the samples, judges them and writes the results."""

    def __init__(self, args, root, run, clock):
        self.args, self.root, self.run_command, self.clock = args, root, run, clock
        try:
            self.cores = self.first_cores = read_cores(root)
        except (OSError, IndexError) as e:
            raise CannotMeasure("no /proc/stat; this program runs on the Pi") from e
        self.pid = main_pid(run)
        self.process = read_process(root, self.pid)
        if self.process is None:
            raise CannotMeasure("service %s does not run" % SERVICE)

        self.start = clock.monotonic()
        self.elapsed = 0                        # time of the last sample
        self.samples = self.down = self.restarts = 0
        self.ticks = self.highest = 0
        self.idle = self.hung = 0               # seconds without CPU time: now, longest
        self.memory = [[]]                      # (seconds, MB), a list for each process
        self.settled = WARM_UP
        self.temperatures = []
        self.first_throttled = read_throttled(run)
        self.throttled = 0
        self.journal = self.optional(Journal, run, self.start)
        self.klipper = self.optional(KlipperLog, os.path.expanduser(args.klippy_log))
        if self.journal and self.journal.problem:
            raise CannotMeasure("the bridge has a problem: %s" % self.journal.problem)

    @staticmethod
    def optional(log, *args):
        """A log, or None with a warning: the rest is still worth recording."""
        try:
            return log(*args)
        except CannotMeasure as e:
            say("warning: %s" % e)
            return None

    def find_process(self):
        """The bridge's process, None if it does not run. Asks systemd only if
        the known one is gone: a program costs much more than two files."""
        process = read_process(self.root, self.pid)
        if process is None or process.id != self.process.id:
            try:
                self.pid = main_pid(self.run_command)
            except CannotMeasure:
                return None
            process = read_process(self.root, self.pid)
        return process

    def sample(self):
        now = self.clock.monotonic() - self.start
        seconds, self.elapsed = now - self.elapsed, now
        self.samples += 1
        process = self.find_process()
        share = None
        if process is None:
            self.down += 1
        else:
            used = process.ticks
            if process.id == self.process.id:
                used -= self.process.ticks
            else:                               # restarted, counts from 0
                self.restarts += 1
                self.memory.append([])
                self.settled = now + WARM_UP
            self.process = process
            self.ticks += used
            share = 100 * used / TICKS / seconds
            self.highest = max(self.highest, share)
            # The bridge asks for touches many times a second. If it needs no
            # CPU time at all, it hangs, and nothing else would tell.
            self.idle = 0 if used else self.idle + seconds
            self.hung = max(self.hung, self.idle)
            if now >= self.settled:
                self.memory[-1].append((now, process.memory))

        (busy, total), self.cores = self.cores, read_cores(self.root)
        load = 100 * (self.cores[0] - busy) / max(1, self.cores[1] - total)
        temperature = read_temperature(self.root)
        if temperature is not None:
            self.temperatures.append(temperature)
        throttled = None
        if self.first_throttled is not None:    # else vcgencmd does not work here
            throttled = read_throttled(self.run_command)
        if throttled is not None:
            self.throttled |= throttled | (throttled & ~self.first_throttled) >> 16
        if self.klipper:
            self.klipper.read(now)

        self.keep(self.write_row, ",".join((
            self.wall_time(), "%.0f" % now, cell("%d", process and process.id[0]),
            cell("%.1f", share), cell("%.2f", process and process.memory),
            cell("%.2f", process and process.resident), "%.1f" % load,
            cell("%.1f", temperature), cell("0x%x", throttled))))

    def wall_time(self):
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.clock.time()))

    # Each check returns (passed, text); passed is None if it was not measured.

    def check_cpu(self):
        if not self.samples:
            return None, "CPU"
        average = 100 * self.ticks / TICKS / self.elapsed
        return average < self.args.max_cpu, (
            "CPU: %.1f %% of one core on average (limit %g), highest %.1f %%"
            % (average, self.args.max_cpu, self.highest))

    def check_memory(self):
        now = "memory: %.1f MB" % self.process.memory
        trends = [slope(points) * 3600 for points in self.memory
                  if len(points) * INTERVAL >= TREND_TIME]
        if not trends:
            return None, now + ", a trend needs %.1f h" % ((WARM_UP + TREND_TIME) / 3600)
        return max(trends) < self.args.max_growth, (
            now + ", trend %+.2f MB per hour (limit %g)" % (max(trends), self.args.max_growth))

    def check_service(self):
        text = ("service: %d restarts, not running in %d of %d samples"
                % (self.restarts, self.down, self.samples))
        if self.hung >= HUNG:
            return False, text + ", hung for %.0f s (no CPU time)" % self.hung
        return not (self.restarts or self.down), text

    def check_print(self):
        """The other checks say little if nothing was printed meanwhile."""
        if self.klipper is None:
            return None, "print: unknown without klippy.log"
        hours, needed = self.klipper.printing / 3600, PRINT_SHARE * self.args.hours
        return hours >= needed or None, "print: %.2f h, at least %.2f h needed" % (hours, needed)

    @staticmethod
    def check_log(name, log):
        if log is None:
            return None, name + ": not readable"
        text = "%s: %d errors in %d new lines" % (name, log.errors.total, log.total)
        if log.errors.total:
            return False, text
        return (None, text + ", " + log.missing) if log.missing else (True, text)

    def checks(self):
        return [self.check_print(), self.check_cpu(), self.check_memory(), self.check_service(),
                self.check_log("journal", self.journal),
                self.check_log("klippy.log", self.klipper)]

    def information(self):
        """What helps to understand the result but does not decide it."""
        try:
            yield "computer: " + read_text(self.root, "proc", "device-tree", "model").strip("\0")
        except OSError:
            pass
        if self.journal and self.journal.display:
            yield self.journal.display
        if self.klipper:
            for mcu, (again, invalid) in sorted(self.klipper.grown.items()):
                yield "link to %s: %d bytes sent again, %d invalid" % (mcu, again, invalid)
        busy, total = (b - a for a, b in zip(self.first_cores, self.cores))
        yield "load of all cores: %.1f %%" % (100 * busy / max(1, total))
        if self.temperatures:
            yield "highest temperature: %.1f C" % max(self.temperatures)
        if self.first_throttled is None:
            yield "power supply and throttling: unknown, no answer from vcgencmd"
        else:
            names = [name for bit, name in enumerate(THROTTLED) if self.throttled >> bit & 1]
            yield "power supply and throttling: %s%s" % (
                ", ".join(names) or "no problem seen",
                " (there were problems before the test)" if self.first_throttled >> 16 else "")
        if self.elapsed:
            yield "this program: %.2f %% of one core" % (100 * sum(os.times()[:4]) / self.elapsed)

    def summary(self, state):
        lines = ["MEL007 endurance test: " + state,
                 "%.1f of %g h recorded until %s"
                 % (self.elapsed / 3600, self.args.hours, self.wall_time()), ""]
        lines += ["%-14s%s" % (RESULTS[passed], text) for passed, text in self.checks()]
        lines += [""] + list(self.information())
        logs = [log.errors for log in (self.journal, self.klipper) if log]
        quotes = sorted(((seconds, text, times) for errors in logs
                         for text, (seconds, times) in errors.quotes.items()),
                        key=lambda quote: quote[0])[:MAX_QUOTED]
        if quotes:
            lines += ["", "Log lines that count as errors (look for private data in them before "
                          "you publish this):"]
            lines += ["%6.2f h  %s%s" % (seconds / 3600, text, " (%d times)" % n if n > 1 else "")
                      for seconds, text, n in quotes]
            more = sum(errors.total for errors in logs) - sum(n for _, _, n in quotes)
            if more:
                lines.append("... and %d more" % more)
        return "\n".join(lines) + "\n"

    def keep(self, write, *args):
        """Writes to the disk. If it is full, the test goes on: the result is
        still worth something on the terminal, and the next time may work."""
        try:
            write(*args)
            self.unsaved = False
        except OSError as e:
            if not self.unsaved:                # not with every sample
                say("warning: cannot save the results: %s" % e)
            self.unsaved = True

    def write_row(self, row):
        self.csv.write(row + "\n")
        self.csv.flush()

    def write_summary(self, text):
        path = os.path.join(self.folder, "summary.txt")
        with open(path + ".new", "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(path + ".new", path)         # in one step: a power cut leaves a whole file

    def save(self, state):
        """Puts everything so far on the disk for good. Not with every sample:
        waiting for the SD card so often could disturb the print."""
        text = self.summary(state)
        self.keep(os.fsync, self.csv.fileno())
        self.keep(self.write_summary, text)
        return text

    def report(self):
        """Every 10 minutes: a line for the terminal, the state for the disk."""
        if self.journal:
            self.journal.read()
        self.save("still running")
        errors = ["?" if self.check_log("", log)[0] is None else log.errors.total
                  for log in (self.journal, self.klipper)]
        printed = "%.1f" % (self.klipper.printing / 3600) if self.klipper else "?"
        say("%.1f h: %s h printed, CPU %.1f %%, memory %.1f MB, %d restarts, errors: "
            "%s in the journal, %s in klippy.log"
            % (self.elapsed / 3600, printed, 100 * self.ticks / TICKS / self.elapsed,
               self.process.memory, self.restarts, *errors))

    def record(self, folder):
        """The whole test. Returns the exit code."""
        self.folder, self.unsaved = folder, False
        os.makedirs(folder, exist_ok=True)
        self.csv = open(os.path.join(folder, "samples.csv"), "x", encoding="utf-8")
        try:
            # not with keep(): if the disk is full already, better say so now
            self.write_row("time,elapsed_s,pid,cpu_percent,memory_mb,resident_mb,"
                           "all_cores_percent,temperature_c,throttled")
            say("recording %g h, results in %s" % (self.args.hours, folder))
            self.measure()
            results = [passed for passed, _ in self.checks()]
            state, code = (("FAILED", 1) if False in results else
                           ("NOT COMPLETE", 2) if None in results else ("PASSED", 0))
            if self.clock.stopped:
                state += ", ended early"
            text = self.save(state)
        finally:
            self.keep(self.csv.close)
        say("results in %s\n\n%s" % (folder, text))
        return code

    def measure(self):
        end = self.args.hours * 3600
        due, report = 0, INTERVAL               # the first status line comes at once
        while due < end:
            due = min(max(due + INTERVAL, self.clock.monotonic() - self.start), end)
            self.clock.wait_until(self.start + due)
            if self.clock.stopped:
                break
            self.sample()
            if due >= report:
                self.report()
                report += REPORT
        if self.journal:
            self.journal.read()
        if self.klipper:
            self.klipper.read(self.clock.monotonic() - self.start)


def main(argv=None, root="/", run=run_command, clock=None):
    p = argparse.ArgumentParser(description="Endurance test of the MEL007 screen bridge: "
                                "run it on the Pi during a long print")
    p.add_argument("--hours", type=float, default=8,
                   help="length of the test, the print must take as long (default 8)")
    p.add_argument("--out", metavar="DIR",
                   help="folder for the results (default ~/mel007-record/<date-time>)")
    p.add_argument("--max-cpu", type=float, default=15, metavar="PERCENT",
                   help="the bridge needs less than this of one core on average (default 15)")
    p.add_argument("--max-growth", type=float, default=2, metavar="MB",
                   help="its memory grows by less than this per hour (default 2)")
    p.add_argument("--klippy-log", default="~/printer_data/logs/klippy.log", metavar="FILE",
                   help="Klipper's log (default ~/printer_data/logs/klippy.log)")
    args = p.parse_args(argv)
    if not args.hours > 0:
        p.error("--hours must be more than 0")
    if clock is None:
        clock = Clock()
        stop_on_signals(clock)
    folder = os.path.expanduser(args.out or time.strftime(
        "~/mel007-record/%Y-%m-%d_%H-%M-%S", time.localtime(clock.time())))
    try:
        return Recorder(args, root, run, clock).record(folder)
    except CannotMeasure as e:
        say("cannot measure: %s" % e)
    except OSError as e:                        # disk full, folder in use
        say("cannot save the results: %s" % e)
    except Exception:                           # Python would end with 1, and that is "failed"
        say("mistake in this program:\n" + traceback.format_exc())
    return 2


if __name__ == "__main__":
    leave(main())
