# Testing

Three kinds of tests, from the desk to the printer:

1. [Offline tests](#offline-tests): need no display.
2. [Check of a display](#check-of-a-display): about 10 minutes at the real
   display, for new firmware and for a board you have just set up.
3. [Endurance test](#endurance-test): watches the Raspberry Pi during a long
   print.

[What was tested how](#what-was-tested-how) has the list. The rule for
it, and for everything else that is written in this project: **a function is
only called tested on hardware after it was**, with that version of the
firmware or the bridge. Everything else is called simulated or untested.

## Offline tests

```
python -m pip install -r tests/requirements.txt
python -m unittest discover -s tests
python -m unittest tests.test_check -v          # one file
```

numpy and pyserial are enough for most of them; what needs more is skipped.

Two models take the place of the display:

* [tools/mel007_sim.py](../tools/mel007_sim.py) knows the protocol and answers
  like the display. It is used to test the bridge and the tools.
* The [chip simulator](../tools/chipsim/README.md) runs the real images of the firmware
  and of both bootloaders, and looks at every signal between the chip and the panel.
  `tests/test_firmware.py` and `test_j1.py` send commands and pictures,
  `test_update.py` lets the real host tool and the whole bridge work with it: updates,
  power cuts, rescue mode, hangs. These tests need a C# compiler (Windows has one,
  elsewhere the .NET SDK) and images that you have [built](jailbreak.md#5-build) from the
  same source. Without them they are skipped, or fail if `MEL007_REQUIRE_FW=1` is set.
  The updates from release 0.4.0 and back to it also need the `mel007.bin` of that release:
  put its path into `MEL007_FW_OLD`.

GitHub does the following on every push (`.github/workflows/ci.yml`), and again
before a release: it builds the firmware and both bootloaders with warnings as
errors, lets the compiler analyze the C code, checks the Python code with ruff
and the shell scripts with shellcheck, and runs all tests on Linux without
skipping one. The run shows the simulated speed and has the images as a
download.

## Check of a display

[tools/mel007_check.py](../tools/mel007_check.py) sends pictures and tones to the
display, asks short questions, and writes a report. It runs on the Pi (over SSH)
or on a PC and works with every firmware since 0.3.2. You sit in front of the
display and answer with `y` (yes) or `n` (no) and Enter. Do not run it during a
print. In the folder of this repository:

```
python3 tools/mel007_check.py /dev/mel007                       # all steps
python3 tools/mel007_check.py /dev/mel007 --steps link,touch    # only these
```

| Step | What happens | Your part |
|---|---|---|
| `link` | 200 short questions, 300 random frames, wrong frames, frames that break off | – |
| `speed` | the [benchmark](klipperscreen.md#how-fast-is-it); fails if a page takes more than 1 s, and with `--compare OLD.json` if the display is more than 25 % slower than in that report | – |
| `picture` | five groups of pictures | look for wrong pixels, stripes, shifted lines, wrong colours |
| `sound` | tones while the picture changes; firmware 0.5.0 or later | listen, and type what a tuner app shows for 440 Hz |
| `touch` | five yellow crosses; one that you miss comes a second time | tap them; more than 15 pixels away means: calibrate |
| `watchdog` | the display hangs in five ways and has to come back within 20 s; needs the image `mel007_hangtest.bin`, which is built with the firmware and in no release | do not touch it |

* If the service `mel007-screen` runs, the program asks whether it may stop it
  (with `sudo`), and starts it again at the end, whatever happens.
* Ctrl-C stops the check at any time. Only while a firmware is written, it waits
  until that is done.
* The report is in `~/mel007-check/`, once as text and once as JSON. It has the
  versions, numbers and answers, the type of the computer, and what you typed
  about a wrong picture, but no names and no paths.
* A step that could not be done is `skipped`, with the reason.
* The last step, `display at the end`, always comes: the firmware that has to stay
  on the display must run. If it says `FAILED`, the last lines tell the command that
  writes it.
* The exit code is 0 if nothing failed, and 1 if something did or if the check was
  stopped.

**In `picture`** the display first says `THIS SIDE UP`. If it is mounted in portrait,
tilt your head until you can read that: left, right, top and bottom are meant that way,
in the texts of the program and in your answers. Most groups are divided into standing
parts, each drawn with another command: from left to right FILL (only plain colours),
BLIT, BLIT_RLE, BLIT_PAL. So tell the program where you see something wrong. If the panel
cannot take its pixels as fast as they come, a
[firmware with a slower bus](#a-firmware-with-a-slower-bus) helps. Give it with
`--slow SLOW.bin`, and the program offers it when it is needed.

**In `sound`** nobody hears whether a tone has the right pitch. Without a number from a
tuner app the report says `THE PITCH WAS NOT CHECKED`, and then it was not tested.

**In `watchdog`** the report shows how the display came back: `cause 01…` is the
interrupt of the watchdog, `cause 00…` its reset. It has to be the reset for hang 5
and the interrupt for the others, else the step fails. If only hang 5 fails, and with
`the PINGs do not tell of it properly (False, False)`, the display has restarted as it
should, and an [open question about the chip](protocol.md#watchdog) has its answer.

### Writing a firmware

```
python3 tools/mel007_check.py /dev/mel007 --flash mel007.bin
```

shows version, size and SHA256 of the file and asks before it writes. No option
skips this question. More about updates:
[klipperscreen.md](klipperscreen.md#firmware-updates-from-the-pi).

A file that was damaged on its way to the Pi still looks like a firmware, but the
display does not start with it. So put a file `SHA256SUMS` next to it: the program
compares, and refuses a file that does not fit. Releases have one. For images that you
have built, make it on the computer that built them, and copy it together with **all**
images:

```
sha256sum *.bin > SHA256SUMS
```

(On Windows in Git Bash; PowerShell usually does not have this command.) Without the
file the program says `SHA256 NOT COMPARED`. Then compare the number yourself.

The test image must not stay on the display, so a check that ends with it counts as
failed. After `--flash mel007_hangtest.bin --steps watchdog` write `mel007.bin` again.

### A whole round for a new firmware

```
python3 tools/mel007_check.py /dev/mel007 --round NEW.bin \
    --hangtest mel007_hangtest.bin --slow SLOW.bin --back OLD.bin
```

measures the speed of the firmware that is on the display, writes NEW, does all
steps with it and compares the speed, writes the test image for the step
`watchdog`, and at the end NEW again. Each write is a question. The other three
files are optional:

* Without the test image there is no step `watchdog`.
* SLOW ([a slower bus](#a-firmware-with-a-slower-bus)) is offered if a picture is wrong.
  If it helps, it is the one that stays: `link` and `speed` are repeated with it, and the
  other steps go on with it.
* OLD is offered at the end if something has failed that neither SLOW nor a calibration
  of the touch solves. A display that came back after every hang, only not in the way that
  `watchdog` expects, is no reason for OLD either: firmware before 0.5.0 has no watchdog.

### A firmware with a slower bus

No release has a `SLOW.bin`. Build it from the source of NEW, with two changes:

* in `firmware/panel.h`, seven `nop` instead of one in `WR_HOLD()`:
  `__asm__ volatile ("nop\n nop\n nop\n nop\n nop\n nop\n nop")`. That makes WR low longer;
* one more line `WR_HOLD();` right behind `GPIO_DOUT(PORTB) = b;` in `panel_pixel()`
  (`panel.h`), `bus_write()` and `wr_pulse()` (`panel.c`). That makes WR high longer.

WR is then low and high for at least 188 ns each, instead of 62 and 42 ns (calculated, see
[hardware.md](hardware.md#bus)), and a page on a Pi 3 takes 120 instead of 78 ms
(simulated). It needs a version of its own, or the check cannot tell it from NEW:

```
make -C firmware VERSION="MEL007-FW 0.5.0-slow"
```

or on Windows

```powershell
powershell -ExecutionPolicy Bypass -File firmware\build.ps1 -Version "MEL007-FW 0.5.0-slow"
```

Copy `firmware/build/mel007.bin` to another folder as `SLOW.bin`. Then take the changes back
and build again without a version: `mel007.bin` and the test image in `firmware/build/` are
slow ones now. Use `SLOW.bin` over USB only: over J1 it can be too slow for large plain
areas (simulated).

## Endurance test

[pi/mel007_record.py](../pi/mel007_record.py) runs on the Pi during a long print.
It only reads, and needs no `sudo`. First a short try, with a heater switched on:

```
python3 pi/mel007_record.py --hours 0.1
```

It ends with `NOT COMPLETE`, because nothing was printed and the memory needs
1.5 hours; everything else should say `passed`. Then start a print of more than 8
hours. As soon as it prints, start the test:

```
nohup python3 pi/mel007_record.py --hours 8 > ~/mel007-record.log 2>&1 &
```

You can close SSH now. The results are in `~/mel007-record/<date-time>/`:
`summary.txt`, and `samples.csv` with the CPU time and the memory every 10 s.

* Passed means: a file was printed at least 95 % of the time, the bridge needed less
  than 15 % of one core on average, its memory did not grow, the service neither
  restarted nor hung, and no new errors are in its log or in `klippy.log`.
* Exit code: 0 passed, 1 failed, 2 not completely measured.
* Do not restart Klipper or the bridge during the test, and end it (Ctrl-C, or
  `pkill -TERM -f mel007_record.py`) before you switch the printer off: that would
  count as an error.
* The summary quotes lines from the logs. Read them before you publish it.

## A hang under the running bridge

The step `watchdog` hangs the display while the service is stopped. That the service
recovers by itself is a test by hand. It needs the test image on the display
(`--flash mel007_hangtest.bin`; that this check ends with `FAILED` is right) and the
service running again. In a second terminal follow its log with
`journalctl -u mel007-screen -f`, and then, in bash:

```
printf '\xa5\x7f\x01\x00\x01\x8c' > /dev/mel007
```

This is the command 0x7F as raw bytes. No tool of this project can send it here,
because each asks for the lock of the port that the service holds. The shell does not
ask (read in the code of pyserial, not tried yet). The last two bytes choose the
[hang](protocol.md#watchdog):

| Hang | 1 | 2 | 3 | 4 | 5 |
|---|---|---|---|---|---|
| Last two bytes | `\x01\x8c` | `\x02\x85` | `\x03\x82` | `\x04\x97` | `\x05\x90` |

Right is (simulated over USB and J1):

* at once a line with `answer to 0x7f, expected 0x05`, then one or two other errors
  while the display hangs;
* one line `the display restarted by itself after a hang (watchdog)`: simulated 7 to 9 s
  after the command, on a real display up to about 20 s;
* then the whole picture, also with what KlipperScreen has changed meanwhile. The
  service itself does not restart.

If the log says `display says: crc` instead, the bytes met a picture on its way and the
display does not hang (simulated, too): send them again. **Do not touch the screen during
hang 5**: with CONFIG0.CBS = 0 the bootloader runs after it, and a finger keeps it in
rescue mode. At the end write `mel007.bin` again.

## What was tested how

All of it was done on **one** display, so far. The date is the one of the release
whose documents first say so; the test itself was a little earlier. "NUC120" is the
real display, connected to a PC. Only the version in the table was tested, later
changes are in the second table. "Simulated" is about the code of today. For the
updates and the rescue mode that means: the real host tool against the real images of the
firmware and the bootloader in the chip simulator. Its flash is ideal, except for power
cuts and one bad word.

| Function | Simulated | On the real NUC120 | On a Raspberry Pi |
|---|---|---|---|
| Lock check, chip erase, writing over SWD | – | 0.3.2, 2026-12-09 | – |
| Panel: FILL, BLIT, BLIT_RLE | yes | 0.3.2, 2026-12-09 | Pi 3, 0.3.3, 2026-12-16 |
| BLIT_PAL | yes | – | Pi 3, 0.3.3, 2026-12-16 |
| Touch with calibration | yes, without noise | 0.3.2, 2026-12-09: about 5 px mean error | Pi 3, 0.3.3, 2026-12-16 |
| Buzzer: it sounds; nobody has checked the pitch | yes | 0.3.2, 2026-12-09 | – |
| Cold start from USB power alone | – | 0.3.2, 2026-12-09 | – |
| USB on J5 | yes | 0.3, 2026-12-09: 173 KB/s on Windows | Pi 3, 0.3.3, 2026-12-16: 109 KB/s |
| UART on J1 | yes | 0.3, 2026-12-09, through a USB-serial adapter: 60 KB/s | **untested** on GPIO 14/15 |
| Update over USB, also after an interrupted one | yes | 0.3, 2026-12-09: 2.0 s | Pi 3, 0.3.3, 2026-12-16, without an interruption |
| Update over J1 | yes | 0.3.2, 2026-12-09 | – |
| Rescue mode (finger on the screen at power-on) | yes | 0.3.2, 2026-12-09 | – |
| 400 random commands, port opened 20 times | yes | 0.3, 2026-12-09, over USB | – |
| Frames with a wrong CRC, frames that break off | yes | **no record**, `link` checks both | – |
| Bridge for KlipperScreen | yes | 0.3.2, 2026-12-09, from a PC | Pi 3, 0.3.3, 2026-12-16: 0.18 s for a page |
| Portrait mode | yes | – | Pi 3, 0.4.0, 2026-12-19 |
| Installer, with `--rotate 90` and `270` | yes, without systemd | – | Pi 3, 0.4.0, 2026-12-19 |
| Long print | – | – | **untested** |

New since 0.4.1. **None of it was tested on hardware yet**, at most simulated:

| Function | Simulated | On the real NUC120 | On a Raspberry Pi | Will be tested with |
|---|---|---|---|---|
| Faster USB and panel bus (`-O2`, tighter loops) | yes, but not what the panel makes of it | pending | pending | `link`, `speed`, `picture` |
| Right pitch | yes, on the pin | pending | pending | `sound`, with a tuner app |
| Tones in the background, at most 2 s | yes, on the pin | pending | pending | `sound` |
| Refused frames: text outside, too many pixels | yes | pending | pending | `link` |
| Watchdog | yes | pending | pending | `watchdog` |
| Update that writes the vectors last | yes, also from 0.4.0, back to it, and with power cuts | pending | pending | `--flash` |
| Faster encoder and second thread of the bridge | yes | – | pending | `speed` |
| Smaller pieces of a picture over J1, whole picture after a short power dip | yes | pending | pending | by hand |
| Rescue over J1 (`rescue`): waits for silence before it writes | yes | pending | – | by hand, needs J1 and CONFIG0.CBS = 0 |
| Bridge: unplugged, hanging or restarted display, Xvfb that restarts | yes | – | pending | by hand, [the hang](#a-hang-under-the-running-bridge) |
| Lock of the port against a second program | yes | – | pending | by hand: `ping` while the service runs is refused |
| Calibration: ignores short taps, drawing up to the edge, English texts | yes | – | pending | by hand |
| Sounds from Klipper: M300, melodies, click | yes, with a simulated Moonraker | – | pending | by hand |
| New installer, uninstalling, `mel007_flash.sh` | yes, without systemd | – | pending | by hand |
| Update entry for Moonraker | no, only read in Moonraker's source | – | pending | by hand, after the release of 0.5.0 |
| Statistics and benchmark of the bridge | yes | – | pending | `speed`, by hand |
| `mel007_record.py` | yes | – | pending | a long print |
| `mel007_check.py` | yes | pending | pending | itself |

After a test, move the row up with version and date. The numbers go into
[protocol.md](protocol.md#measurements).
