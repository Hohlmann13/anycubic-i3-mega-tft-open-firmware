# Changelog

Versions follow [semantic versioning](https://semver.org/). Development
happens on `develop` (Gitflow); `main` holds the released versions, each
tagged `vX.Y.Z` with binaries on the GitHub releases page.

## 0.5.0 (unreleased)

Sounds from Klipper, faster pictures, and a display that restarts by itself when it
hangs. **Nothing of this version has run on a real display or a Raspberry Pi yet.**
All its times and speeds are simulated or, where it says so, measured on a PC;
[docs/testing.md](docs/testing.md#what-was-tested-how) lists what is still to be tested.

### Update from 0.4.x

* On the Pi: `git pull`, then **run `./pi/install_mel007.sh` once**, because the systemd
  units have changed. Port, rotation and options stay as they are.
* Then write the firmware: `./pi/mel007_flash.sh firmware/build/mel007.bin`, see
  [docs/klipperscreen.md](docs/klipperscreen.md#firmware-updates-from-the-pi). If the first
  try says `bootloader does not answer`, run it again: once in a while 0.4.x misses the way
  into the bootloader (nothing is written then).
* Keep this order: over USB the host tool of 0.4.1 and older can lose the display when it
  restarts for the update, and then it writes nothing
  ([why](docs/protocol.md#compatibility)).
* The bridge and the firmware also work with an older version of the other (simulated). Old
  bridge with new firmware: the pictures are faster, but there are no sounds. New bridge
  with old firmware: works as before, without sounds.
* The bootloaders are the same as in 0.3.2 to 0.4.x, so no SWD adapter is needed. The touch
  calibration stays valid.
* Your own program sends BLIT_RLE? A wrong number of pixels gets an error (status 3) now.
* [Going back to an older version](docs/klipperscreen.md#going-back-to-an-older-version)
  needs a few steps, because it does not know the new options and the macro.

### Firmware

* **Faster over USB:** the display takes about 5 times as many raw pixels from a Raspberry
  Pi 3 (115 → 615 KB/s, simulated). A KlipperScreen page needs 78 instead of 163 ms, filling
  the whole screen 26 instead of 43 ms. The panel gets its pixels faster, too; whether it
  takes them has to be seen on the real display.
* **BEEP plays in the background** and answers at once (PING flag 0x40). Pictures and touch
  go on meanwhile. The pitch should be right now: in the simulator 0.4.x plays 147 Hz for
  440 Hz, three times too long. Nobody has checked the pitch on a display yet, neither the
  old nor the new one. 100 to 5000 Hz, at most 2 s; a new tone replaces the old one, and
  0 ms stops it.
* **Watchdog:** a firmware that hangs starts again by itself, usually after 7 s, at the
  latest after about 14 s. The start screen says `RESTARTED BY WATCHDOG`, and the next PING
  has the flag 0x80 ([with one possible exception](docs/protocol.md#watchdog)).
* An interrupt at the wrong moment can no longer prevent the restart into the bootloader.
* Errors in frames: a picture with too few or too many pixels, or text below the screen, is
  refused with status 3, and pixels that are too many are not drawn. A frame that breaks off
  is always dropped after 100 ms, before it could take 300 ms.
* The first data after the computer has set up USB no longer get lost.
* The image has 12.2 KB instead of 8.0 KB (of 32 KB): it is optimized for speed.

### Bridge for the Raspberry Pi

* **Sounds** ([docs/klipperscreen.md](docs/klipperscreen.md#sounds)): `M300` from the
  G-code with the macro in `pi/mel007_macros.cfg`, a tune when a print is finished or has
  failed (`--beep-print`), a click on each touch (`--beep-touch`). Needs firmware 0.5.0 and
  Moonraker 0.9 or later, no additional package.
* **Less work for the Pi:** encoding a page takes less than half the time, a changed label a
  third (measured on a PC, not on a Pi), and a second thread encodes the next part of a
  picture while one is sent (`--one-thread` turns it off).
* It survives a display that hangs, restarts or is unplugged, and an X server that goes
  away: it connects again and sends the whole picture. A button that was pressed is
  released, and each error is logged once.
* The services start again however often they crash. Before, systemd gave up after five
  starts within 10 s, and they stayed down (not tried on a Pi yet).
* J1: smaller pieces, so that the buffer of the display does not overflow, and the whole
  picture again after a short power dip. J1 on the Pi's own UART stays experimental.
* Calibration: ignores short taps by accident, lets you draw up to the edge, and never
  leaves half a file. All its texts are in English.
* A line with statistics in the log every hour (`--stats`), more with `--debug`, and a
  benchmark: `mel007_screen.py bench`.
* `install_mel007.sh` has `--help`, checks its arguments, can run again after an error, and
  `--uninstall` takes back the services, the drop-in of KlipperScreen and the udev rule. The
  window of KlipperScreen no longer opens on a desktop that runs on HDMI.
* `mel007_flash.sh` checks the file first and starts the service again whatever happens.
* An entry for Moonraker's update manager is described in
  [docs/klipperscreen.md](docs/klipperscreen.md#updates-through-moonraker) (not tried yet).

### Tools and CI

* `mel007_host.py flash` compares everything, and writes the vector table last: after an
  update that has failed the display waits in its bootloader for the next try. Only a power
  failure in [two very short moments](docs/protocol.md#bootloader-ldrom) can still leave a
  damaged firmware that starts: then hold a finger on the screen at power-on.
* `rescue` over J1 works at the first try (simulated). A second program cannot use the port
  at the same time.
* `mel007_host.py PORT beep [HZ [MS]]`; `ping` tells about background tones and hangs.
* New `tools/mel007_check.py`: guided check of a real display, with a report.
* New `pi/mel007_record.py`: watches the Pi during a long print and says whether it passed.
* New [chip simulator](tools/chipsim/README.md): runs the real images of the firmware and
  the bootloaders on a PC, with whole updates, power cuts and hangs.
* GitHub builds the firmware and runs all tests on every push, and prepares the files of a
  release.

### Docs

* New [docs/testing.md](docs/testing.md): how to test, and what was tested with which
  version.
* [docs/protocol.md](docs/protocol.md): what happens with wrong frames, the watchdog, limits
  for J1, simulated speed, and the rules for
  [compatibility](docs/protocol.md#compatibility) up to 1.0.
* [docs/klipperscreen.md](docs/klipperscreen.md): sounds, all settings in one table,
  troubleshooting, updates through Moonraker, going back.
* [docs/jailbreak.md](docs/jailbreak.md): what a first installation stumbles over.

## 0.4.1

Docs only; firmware, bootloaders and bridge are the same as 0.4.0 (the
display still reports `MEL007-FW 0.4.0`).

* README: photos of KlipperScreen in landscape and portrait side by side.
* New [ROADMAP.md](ROADMAP.md): the plan up to 1.0.0 (buzzer from
  Klipper, robustness, own USB ID, test campaign).

## 0.4.0

* **Portrait mode:** `./pi/install_mel007.sh --rotate 90` (or 270) runs
  KlipperScreen at 320 × 480 in its vertical layout; the bridge turns the
  picture and the touch positions. No firmware change needed, the touch
  calibration stays valid. Back to landscape with `--rotate 0`.
* `install_mel007.sh` keeps the configured port when it is run again
  without one; port, rotation and X screen size live in
  `/etc/default/mel007`.
* Firmware: version string only (`MEL007-FW 0.4.0`), otherwise the same
  as 0.3.3. Bootloaders unchanged.
* Docs: photos of KlipperScreen in landscape and portrait.

## 0.3.3

* Firmware: USB bulk OUT alternates between two packet buffers, so a
  Raspberry Pi 3 no longer meets a NAK after almost every packet
  (57 → 109 KB/s on the Pi).
* Firmware: new command BLIT_PAL (0x0A, PING flag bit 5), palette plus
  one-byte codes; a KlipperScreen page shrinks from 29 KB to 14 KB.
  Faster runs of one colour, table-driven CRC-8.
* Bridge: uses BLIT_PAL when the display reports it, BLIT_RLE otherwise.
  A full KlipperScreen page on a Pi 3: 0.51 s → 0.18 s.
* First tested run on a Raspberry Pi 3 (Debian 13, KlipperScreen with the
  X11 backend).

## 0.3.2

* First public release: open firmware for the MEL007 board (NUC120),
  USB and J1 bootloader with rescue mode, host tool, KlipperScreen
  bridge, jailbreak guide.
