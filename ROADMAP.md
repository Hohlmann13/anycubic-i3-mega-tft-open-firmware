# Roadmap to 1.0.0

1.0.0 means: the protocol and the installation are stable, the jailbreak
and the Pi setup can be repeated from the docs alone, and the display
has survived real printing. Until then, releases are 0.x.

Each item is a `feature/*` branch from `develop` (Gitflow, see
[CHANGELOG.md](CHANGELOG.md)). "Needs hardware" means a person at the
printer: touching the screen, plugging cables, starting a print or
typing the sudo password.

## 0.5.0: buzzer, speed and robustness

A tick means: written, and tested without a display (simulated, or against a simulated
Moonraker). What needs the real display or the Raspberry Pi is in the second list.

### Done, simulated

- [x] Firmware: BEEP plays in the background with the right pitch, 100 to 5000 Hz and at
      most 2 s, one tone at a time.
- [x] The bridge connects to Moonraker over its **Unix socket**
      (`~/printer_data/comms/moonraker.sock`) and registers the remote method
      `mel007_beep` (`connection.register_remote_method`). It reconnects when Moonraker
      restarts; without Moonraker the screen keeps working, only without sound. It
      needs nothing but Python's standard library.
- [x] Klipper macro `M300` as a file to include, `pi/mel007_macros.cfg`
      ([klipperscreen.md](docs/klipperscreen.md#m300)).
- [x] Optional sounds without a macro, switched in `/etc/default/mel007`: a short click on
      every tap (`--beep-touch`), and a tune when a print finishes or fails
      (`--beep-print`).
- [x] Tones wait in a queue and never hold up the picture.
- [x] Faster USB and panel bus: a KlipperScreen page in half the time.
- [x] Firmware watchdog: when the firmware hangs, the display restarts by itself, usually
      after 7 s and at the latest after about 14 s. The bridge connects again within about
      2 s after that and sends the whole picture. A slow frame does not trip it.
- [x] Update: the vector table is written last, after the rest was compared, so an
      update that breaks off leaves nothing that starts, except after a power failure in
      [two very short moments](docs/protocol.md#bootloader-ldrom).
- [x] CI on GitHub Actions for every push: build, sizes, static analysis, all tests, with
      a simulator that runs the real firmware and bootloaders. Releases are prepared as a
      draft; a person publishes them.
- [x] Installer that can run again after an error, and takes back the services, the
      drop-in of KlipperScreen and the udev rule with `--uninstall`.
- [x] Tools for the tests below: `tools/mel007_check.py` and `pi/mel007_record.py`.

### Needs hardware

How to do it is in [testing.md](docs/testing.md); after a test its row moves up in the
[table there](docs/testing.md#what-was-tested-how).

- [ ] A whole round of `tools/mel007_check.py` with the new firmware: update, answers,
      speed, pictures (does the panel take the pixels that fast?), sound with a tuner
      app, touch, watchdog.
- [ ] Bridge on the Pi: speed with the new encoder and its second thread, unplugging the
      display, [a hang under the running service](docs/testing.md#a-hang-under-the-running-bridge),
      Xvfb that restarts, calibration.
- [ ] Sounds from Klipper: `M300`, the click, the tunes at the end of a print.
- [ ] `install_mel007.sh` over an existing installation, `--uninstall` (KlipperScreen
      returns to its own X server, no units or udev rule are left), and
      `mel007_flash.sh`.
- [ ] J1, if a cable is at hand: smaller pieces, a power dip, `rescue`.

### After the release

- [ ] Moonraker entry `[update_manager mel007-screen]` (it has to have the name of the
      service), so that Mainsail and Fluidd show updates of the bridge. It is documented
      in [klipperscreen.md](docs/klipperscreen.md#updates-through-moonraker) and can only be
      tried when `main` has 0.5.0.

## 0.6.0: own USB ID

- [ ] pid.codes assigns 1209:7007 (request:
      pidcodes/pidcodes.github.com#1443). Then merge `feature/pid-7007`.
- [ ] Needs hardware: flash `boot_usb.bin` with the new ID over SWD
      (the bootloader still reports 1209:0001), then the firmware over
      USB. `/dev/mel007` must appear for both IDs; the udev rule keeps
      matching 0001 for displays that were never updated.
- [ ] Docs: jailbreak.md and klipperscreen.md show 1209:7007; the
      README note about the test ID is removed.

## 1.0.0-rc: test campaign

Run on the release candidate (`release/1.0.0` branch). Results go into the table in
[testing.md](docs/testing.md#what-was-tested-how), numbers into
[protocol.md](docs/protocol.md#measurements), and the README status table follows.

- [ ] **Check of the display** (needs hardware): a whole round of
      `tools/mel007_check.py` with the release candidate, nothing failed.
- [ ] **Endurance print** (needs hardware): at least 8 h of printing with
      the display in use, once in landscape and once in portrait, each recorded with
      `pi/mel007_record.py --hours 8`. Pass: it says so. It checks for
      `Timer too close` and other errors in `klippy.log`, that the bridge
      stays below 15 % CPU on average on a Pi 3, and that its memory stays flat.
- [ ] **Failure cases** (needs hardware): unplug and replug the display
      during a print; restart Klipper, Moonraker and KlipperScreen; a
      Klipper shutdown; reboot the Pi; cut power to the printer with
      the Pi on USB power. Pass: the screen comes back by itself within
      10 s each time, the print is never affected by the display.
- [ ] **Touch** (needs hardware): run `calibrate` on the mounted
      display; tap the corners and the smallest buttons in landscape and
      portrait (90 and 270). Pass: every button hits on the first try.
- [ ] **Firmware update from the Pi** (needs hardware): `mel007_flash.sh`
      with the release binary; an update interrupted by unplugging in the middle;
      rescue mode (finger on the screen at power-on) and recovery with
      `mel007_flash.sh`.
- [ ] **Fresh install from the docs**: new SD card, follow
      `docs/klipperscreen.md` word for word, once with KIAUH and once
      with KlipperScreen's own installer. Every step that needs more
      than the docs is a doc bug.
- [ ] **J1 on the Pi's UART**: test with the 4-wire cable on GPIO 14/15,
      or keep it marked "experimental" in the docs for 1.0.
- [ ] **Release binaries**: download the release, check SHA256SUMS,
      flash `boot_usb.bin` and `mel007.bin` with the documented OpenOCD
      commands, as a new user would.

## 1.0.0

- [ ] Protocol freeze: from 1.0 on, commands and answers only grow in a compatible way.
      The rules are in [protocol.md](docs/protocol.md#compatibility) already; anything else
      needs 2.0.
- [ ] Every item above done or moved to "after 1.0" with a reason.
- [ ] README: status table without "untested" for anything that 1.0
      promises.

## After 1.0 (ideas)

- Jailbreak repeated on a second MEL007 board, ideally by someone else.
- Brightness: the backlight is hard-wired today; a transistor on the
  backlight line and a PWM pin would allow dimming and screen blanking.
- Pi Zero 2 W and Pi 4/5 measurements (other USB hosts, see the Pi 3
  NAK story in protocol.md).
