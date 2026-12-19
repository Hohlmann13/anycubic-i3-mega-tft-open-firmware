# Roadmap to 1.0.0

1.0.0 means: the protocol and the installation are stable, the jailbreak
and the Pi setup can be repeated from the docs alone, and the display
has survived real printing. Until then, releases are 0.x.

Each item is a `feature/*` branch from `develop` (Gitflow, see
[CHANGELOG.md](CHANGELOG.md)). "Needs hardware" means a person at the
printer: touching the screen, plugging cables, starting a print or
typing the sudo password.

## 0.5.0: buzzer and robustness

### Buzzer from Klipper

The firmware has had BEEP (0x07: duration, frequency) since 0.3; nothing
on the Pi uses it yet.

- [ ] The bridge connects to Moonraker's websocket (`localhost:7125`)
      and registers the remote method `mel007_beep` (Moonraker's
      `connection.register_remote_method`). It reconnects when Moonraker
      restarts; without Moonraker the screen keeps working, only
      without sound.
- [ ] Klipper macro, to copy into `printer.cfg` (documented in
      `docs/klipperscreen.md`):
      ```
      [gcode_macro M300]
      gcode:
        {action_call_remote_method("mel007_beep",
                                   frequency=params.S|default(1000)|int,
                                   duration=params.P|default(100)|int)}
      ```
      With it, `M300 S2000 P200` in G-code or in `END_PRINT` beeps.
- [ ] Optional beeps without a macro, switched in `/etc/default/mel007`:
      a short click on every tap (`--beep-touch`), and a tune when a
      print finishes or fails (`--beep-print`; the bridge watches
      `print_stats.state` through Moonraker).
- [ ] Beeps are queued and never block screen updates; at most one tone
      at a time; frequency 100–5000 Hz and duration ≤ 2 s are clamped.
- [ ] Dependency: `python3-websocket` (Debian package), added to
      `install_mel007.sh`.
- [ ] Tests: simulated Moonraker (websocket server in the test) calls
      the method and the simulated display records the BEEP frames.
- [ ] Needs hardware: hear `M300`, the touch click and the end-of-print
      tune on the real display.

### Robustness

- [ ] Firmware watchdog: when the main loop hangs, the chip restarts by
      itself (the bridge reconnects within 2 s). A frame in progress
      must never trip it, since a full screen takes up to 3 s raw.
- [ ] CI on GitHub Actions for every push and pull request: build the
      firmware with arm-none-eabi-gcc, check the sizes (bootloader
      ≤ 4096 bytes), run `python -m unittest discover -s tests`.
- [ ] Moonraker `[update_manager mel007]` entry (type git_repo, managed
      services `mel007-screen`), so that Mainsail and Fluidd show
      updates of the bridge.
- [ ] `install_mel007.sh --uninstall` tested on the Pi: KlipperScreen
      returns to its own X server, no units or udev rule are left.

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

Run on the release candidate (`release/1.0.0` branch), results go into
`docs/protocol.md#measurements` and the README status table.

- [ ] **Endurance print** (needs hardware): at least 8 h of printing with
      the display in use, in landscape and portrait. Pass: no
      `Timer too close` or other MCU errors in `klippy.log`, the bridge
      stays below 15 % CPU on average on a Pi 3, its memory stays flat.
- [ ] **Failure cases** (needs hardware): unplug and replug the display
      during a print; restart Klipper, Moonraker and KlipperScreen; a
      Klipper shutdown; reboot the Pi; cut power to the printer with
      the Pi on USB power. Pass: the screen comes back by itself within
      10 s each time, the print is never affected by the display.
- [ ] **Touch** (needs hardware): run `calibrate` on the mounted
      display; tap the corners and the smallest buttons in landscape and
      portrait (90 and 270). Pass: every button hits on the first try.
- [ ] **Firmware update from the Pi** (needs hardware): `mel007_flash.sh`
      with the release binary; an update interrupted by unplugging;
      rescue mode (finger on the screen at power-on) and recovery with
      `mel007_flash.sh`.
- [ ] **Fresh install from the docs**: new SD card, follow
      `docs/klipperscreen.md` word for word, once with KIAUH and once
      with KlipperScreen's own installer. Every step that needs more
      than the docs is a doc bug.
- [ ] **J1 on the Pi's UART**: test with the 4-wire cable on GPIO 14/15,
      or mark it "experimental" in the docs for 1.0.
- [ ] **Release binaries**: download the release, check SHA256SUMS,
      flash `boot_usb.bin` and `mel007.bin` with the documented OpenOCD
      commands, as a new user would.

## 1.0.0

- [ ] Protocol freeze in `docs/protocol.md`: from 1.0 on, commands and
      answers only grow in a compatible way (new commands, new PING
      flags); anything else needs 2.0.
- [ ] Every item above done or moved to "after 1.0" with a reason.
- [ ] README: status table without "untested" for anything that 1.0
      promises.

## After 1.0 (ideas)

- Jailbreak repeated on a second MEL007 board, ideally by someone else.
- Brightness: the backlight is hard-wired today; a transistor on the
  backlight line and a PWM pin would allow dimming and screen blanking.
- Pi Zero 2 W and Pi 4/5 measurements (other USB hosts, see the Pi 3
  NAK story in protocol.md).
