# Benchmark of the MEL007 display and of the bridge that feeds it: the command
# "bench" of mel007_screen.py. Works with every firmware since 0.3.
#
#   sudo systemctl stop mel007-screen
#   python3 mel007_screen.py bench --port /dev/mel007 --json before.json
#   (update something)
#   python3 mel007_screen.py bench --port /dev/mel007 --compare before.json
#   sudo systemctl start mel007-screen
#
# This file may be distributed under the terms of the GNU GPLv3 license.
import contextlib
import json
import os
import platform
import time

import mel007_screen as ms
import mel007_testpics as testpics
import numpy as np

MEASUREMENTS = {                # key in the JSON file -> text in the tables
    "ping": "PING",
    "touch": "TOUCH",
    "page_pal": "page, only BLIT_PAL",
    "page_rle": "page, only BLIT_RLE",
    "page": "page, whole bridge",
    "page_one_thread": "same, --one-thread",
    "label": "changed label 100x30",
    "button": "pressed button 120x80",
    "idle": "no change",
    "noise": "noise, only BLIT",
}


# ---- measuring ----

def measure(send, items):
    """Times send(item), which returns the bytes it sent, for each item but
    the first: that one is for all that numpy, the caches and the threads do
    only once."""
    send(items[0])
    times, size = [], 0
    cpu = time.process_time()           # of all threads
    for item in items[1:]:
        start = time.monotonic()
        size += send(item)
        times.append(time.monotonic() - start)
    cpu = time.process_time() - cpu
    total = max(sum(times), 1e-9)
    return {"count": len(times), "bytes": round(size / len(times)),
            "ms": round(1000 * total / len(times), 3), "max_ms": round(1000 * max(times), 3),
            "kb_s": round(size / total / 1000, 1),
            "cpu_ms": round(1000 * cpu / len(times), 3), "cpu_percent": round(100 * cpu / total, 1)}


def repeated(items, times):
    """All items several times; what comes last is also sent before the first."""
    return items[-1:] + items * times


def pressed_button(page):
    """Another colour for every pixel of an area of 120 x 80."""
    page = page.copy()
    page[60:140, 60:180] ^= 0x0841
    return page


def bench(dev, quick=False):
    """Measures everything with an open display; {key: result of measure()}."""
    def send(blocks):
        for cmd, payload in blocks:
            dev.request(cmd, payload)
        return sum(len(payload) for _, payload in blocks)

    def encoded(page, use_pal):
        return [ms.encode_block(page, block, use_pal) for block in blocks]

    def new_bridge(ahead):
        """Compares, encodes, sends and asks for touches, like the service."""
        return ms.Bridge(dev, source, ms.TouchFilter(ms.Calibration()), ms.NoPointer(),
                         ahead=ahead)

    def update(picture):
        source.picture = picture
        before = bridge.stats.bytes
        bridge.update()
        return bridge.stats.bytes - before

    blocks = ms.split_rect(0, 0, ms.WIDTH, ms.HEIGHT, ms.frame_pixels(dev))
    pages = [testpics.page(n) for n in range(4)]
    labels = [testpics.label_change(pages[0], n) for n in range(4)]
    rounds = 1 if quick else 2
    results = {
        "ping": measure(lambda _: dev.ping_raw() and 0, range(31 if quick else 101)),
        "touch": measure(lambda _: dev.touch() and 0, range(31 if quick else 101))}
    # encoded beforehand: only the link and the display
    if dev.pal:
        results["page_pal"] = measure(send, repeated([encoded(p, True) for p in pages], rounds))
    results["page_rle"] = measure(send, repeated([encoded(p, False) for p in pages], rounds))
    source = ms.ArraySource(None)
    with contextlib.closing(new_bridge(ahead=False)) as bridge:
        results["page_one_thread"] = measure(update, repeated(pages, rounds))
    with contextlib.closing(new_bridge(ahead=True)) as bridge:
        results["page"] = measure(update, repeated(pages, rounds))
        results["label"] = measure(update, repeated(labels, 2 * rounds))
        results["button"] = measure(
            update, repeated([pressed_button(pages[0]), pages[0]], 4 * rounds))
        results["idle"] = measure(update, pages[:1] * (21 if quick else 51))
    noise = encoded(testpics.noise(), False)
    results["noise"] = measure(send, [noise[:1]] + [noise] * (1 if quick else 3))
    return results


def about():
    """What runs the benchmark. Nothing that tells whose computer it is."""
    try:
        with open("/proc/device-tree/model") as f:
            model = f.read().strip("\0\n")
    except OSError:                     # not a Raspberry Pi
        model = None
    return {"python": platform.python_version(), "numpy": np.__version__,
            "machine": platform.machine(), "model": model}


# ---- showing ----

def number(value, digits=2):
    return "%.*f" % (digits, value) if value else "-"


def print_results(report):
    print("%s, flags 0x%02x; %s, Python %s, numpy %s"
          % (report["firmware"], report["flags"], report["model"] or report["machine"],
             report["python"], report["numpy"]))
    print("%-22s %8s %9s %9s %7s %8s %6s"
          % ("", "bytes", "mean ms", "max ms", "KB/s", "CPU ms", "CPU %"))
    for key, text in MEASUREMENTS.items():
        r = report["results"].get(key)
        if r:
            print("%-22s %8s %9.2f %9.2f %7s %8.2f %6.1f"
                  % (text, number(r["bytes"], 0), r["ms"], r["max_ms"], number(r["kb_s"], 0),
                     r["cpu_ms"], r["cpu_percent"]))
    if report["memory_mb"]:
        print("memory of this program: %.1f MB" % report["memory_mb"])


def print_comparison(before, now):
    """Mean times and CPU times; the factor says how many times faster."""
    print("\nbefore: %s, now: %s" % (before["firmware"], now["firmware"]))
    print("%-22s %9s %9s %7s   %9s %9s %7s"
          % ("mean in ms", "before", "now", "factor", "CPU bef.", "now", "factor"))
    for key, text in MEASUREMENTS.items():
        line = "%-22s" % text
        old, new = before["results"].get(key), now["results"].get(key)
        for field in ("ms", "cpu_ms"):
            a, b = (r[field] if r else 0 for r in (old, new))
            line += " %9s %9s %7s  " % (number(a), number(b), number(a / b if b else 0))
        if old or new:
            print(line.rstrip())


def load(path):
    """A report from --json."""
    with open(path, encoding="utf-8") as f:
        text = f.read()
    try:
        report = json.loads(text)
        report["firmware"] + ""
        for r in report["results"].values():
            r["ms"] + r["cpu_ms"]
    except (ValueError, AttributeError, KeyError, TypeError):
        raise ValueError("%s is not a file from bench --json" % path) from None
    return report


def check_writable(path):
    """Raises the OSError that open() would raise. Leaves no new file behind: the
    benchmark can still fail."""
    new = not os.path.exists(path)
    open(path, "a").close()
    if new:
        os.remove(path)


def main(args):
    """The command "bench"; returns the exit code."""
    try:
        # both files before all the work
        before = load(args.compare) if args.compare else None
        if args.json:
            check_writable(args.json)
        dev, name = ms.open_display(args.port)
        try:
            print("%s: this takes %s" % (name, "about 15 s" if args.quick else "up to a minute"),
                  flush=True)
            flags = dev.flags           # the PINGs of the benchmark can change them
            results = bench(dev, args.quick)
            dev.fill(0, 0, ms.WIDTH, ms.HEIGHT, 0x0000)
            dev.text(60, 130, "BENCHMARK DONE", 4, 0x07E0)
            dev.text(60, 180, "PAGE: %.0f MS" % results["page"]["ms"], 2, 0xFFFF)
        finally:
            dev.close()
        report = dict(about(), firmware=name, flags=flags, results=results,
                      memory_mb=round(ms.memory_mb(), 1))
        print_results(report)
        if before:
            print_comparison(before, report)
        if args.json:
            with open(args.json, "w", encoding="utf-8") as f:
                json.dump(report, f, indent=1)
                f.write("\n")
    except ms.PORT_ERRORS + (ValueError,) as e:
        print("bench: %s: %s" % (type(e).__name__, e))
        if "exclusively lock" in str(e):        # from pyserial
            print("Another program uses the port: sudo systemctl stop mel007-screen")
        return 1
    except KeyboardInterrupt:
        print("bench: stopped")
        return 1
    return 0
