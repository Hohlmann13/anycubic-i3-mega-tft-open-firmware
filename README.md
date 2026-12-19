# Anycubic i3 Mega TFT: open firmware (reverse engineered)

Open-source replacement firmware for the **original Anycubic i3 Mega TFT
touchscreen** (the older 3.5" display with the board marked **MEL007**,
built around a **Nuvoton NUC120LC1BN** microcontroller). The display was
reverse engineered (pinout, panel bus, touch, USB) and turned into a small
480×320 USB touchscreen, for example to run **KlipperScreen** on a
Raspberry Pi with Klipper.

Keywords: Anycubic i3 Mega touchscreen, TFT display, custom firmware,
reverse engineering, jailbreak, NUC120, Nuvoton, MEL007, Klipper,
KlipperScreen, USB display.

![The Anycubic i3 Mega TFT (MEL007) running the open firmware 0.3.2](docs/images/start_screen.jpg)

The same display as KlipperScreen screen on a Raspberry Pi 3, connected by
one USB cable, in landscape or portrait
([docs/klipperscreen.md](docs/klipperscreen.md)):

<p>
  <img src="docs/images/klipperscreen.jpg" alt="KlipperScreen in landscape on the MEL007 display, driven by a Raspberry Pi 3 over USB" height="300">
  <img src="docs/images/klipperscreen_portrait.jpg" alt="KlipperScreen in portrait on the MEL007 display, in a printed mount on the printer frame" height="300">
</p>

> [!WARNING]
> On the boards examined so far the NUC120 is **read-protected**. The only
> way in is a **full chip erase**, which **permanently deletes the Anycubic
> firmware**. No backup of it is possible and none is provided here. After
> the erase the display no longer works with a stock Marlin/Anycubic
> printer board. Read [docs/jailbreak.md](docs/jailbreak.md) completely
> before you start.

## What you get

* Firmware for the NUC120 (APROM, 32 KB): panel driver for the 16-bit
  parallel bus, resistive touch, buzzer, and a small framed command
  protocol ([docs/protocol.md](docs/protocol.md)) over **USB** (Mini-USB
  J5, CDC serial port, no driver needed) and over the original **UART**
  connector J1 (1 Mbaud).
* A bootloader for the 4 KB LDROM. After the one-time setup over SWD,
  every further update goes over USB in about 2 s, and a firmware that
  hangs can be recovered without a debugger (finger on the screen at
  power-on).
* OpenOCD scripts to check the read protection, back up an unlocked chip,
  erase a locked one, and write bootloader, firmware and boot selection.
* A screen bridge for the Raspberry Pi that runs KlipperScreen on a
  virtual X display and mirrors it to the panel, touches become mouse
  clicks ([docs/klipperscreen.md](docs/klipperscreen.md)).
* A hardware reference of the board: pinout, panel bus, touch, power
  ([docs/hardware.md](docs/hardware.md)).

## Status

Everything below was done on **one** display. Other production batches may
differ; please report what you find.

| Part | Status |
|---|---|
| Lock check, chip erase, writing over SWD | tested |
| Panel (480×320, RGB565, 16-bit bus) | tested |
| Touch with calibration | tested, about 5 px mean error |
| Buzzer, cold start from USB power alone | tested |
| USB serial port (J5) | tested on Windows (about 173 KB/s) and a Raspberry Pi 3 (about 109 KB/s), no driver needed |
| UART on J1, 1 Mbaud | tested through a USB-serial bridge: about 60 KB/s |
| Bootloader: update over USB and J1, rescue mode, recovery after an interrupted update | tested |
| Screen bridge for KlipperScreen | tested on a Raspberry Pi 3 over USB: about 0.18 s per full page with firmware 0.3.3 or later |
| Portrait mode (KlipperScreen's vertical layout) | tested on a Raspberry Pi 3 (`install_mel007.sh --rotate 90/270`) |
| Offline tests (bridge, host tool, simulated display) | `python -m unittest discover -s tests` |

Changes per version: [CHANGELOG.md](CHANGELOG.md). What is planned up to
1.0.0: [ROADMAP.md](ROADMAP.md).

## What you need

* The display itself (board MEL007, chip U2 = NUC120LC1BN). Check the chip
  marking first: the newer i3 Mega S display uses an STM32 and is **not**
  supported.
* A 3.3 V SWD adapter for the one-time setup, for example any CMSIS-DAP
  probe. A **Seeeduino XIAO (SAMD21)** with Seeed's DAPLink firmware works
  and is what this project was developed with.
* A soldering iron: four pins (or three wires) into the unpopulated header
  **J4**.
* [OpenOCD](https://openocd.org/) (tested with xPack OpenOCD 0.12.0-7) and
  [Arm GNU Toolchain](https://developer.arm.com/downloads/-/arm-gnu-toolchain-downloads)
  (`arm-none-eabi-gcc`, tested with 15.2.1), or the prebuilt images from
  the releases page.
* Python 3 with `pyserial` on the PC or Pi; the Pi bridge also needs
  `numpy` and `python3-xlib`.

## Quick overview

1. Solder pins into J4 and wire the SWD adapter (hole 1 carries **5 V**,
   leave it free).
2. Check the read protection with `tools/nuc120_readonly.cfg`.
   * Not locked: make a backup first (twice, compare).
   * Locked: decide. Erasing with `tools/nuc120_erase.cfg` is
     **irreversible**.
3. Build the firmware (`firmware/build.ps1` or `make -C firmware`).
4. Write bootloader and firmware over SWD, then set "bootloader first"
   (CONFIG0.CBS).
5. Unplug the SWD adapter. From now on: USB cable to J5,
   `python tools/mel007_host.py <port> ping`.

The full guide with all commands is in [docs/jailbreak.md](docs/jailbreak.md).

## Repository layout

| Path | Contents |
|---|---|
| [firmware/](firmware/) | Firmware (`main.c`, `panel.c`, `usb_cdc.c`, ...), bootloader (`boot.c`), SRAM test (`ramtest.c`), linker scripts, `Makefile`, `build.ps1` |
| [tools/](tools/) | OpenOCD scripts (`nuc120_*.cfg`, `nuc120_*.tcl`), host tool `mel007_host.py`, backup converter `nuc120_dump.py`, simulated display `mel007_sim.py` |
| [pi/](pi/) | Screen bridge `mel007_screen.py`, installer, systemd units, udev rule, update script |
| [tests/](tests/) | Offline tests |
| [docs/](docs/) | Guide, hardware reference, protocol, KlipperScreen setup |

## Known limitations

* The USB ID is `1209:0001`, the **test PID of pid.codes**. It is not
  universally unique and is meant for testing only. A dedicated PID
  (`1209:7007`) has been requested
  ([pidcodes/pidcodes.github.com#1443](https://github.com/pidcodes/pidcodes.github.com/pull/1443));
  the firmware will switch to it once it is allocated.
* The panel's read line is not connected, so the controller ID cannot be
  read back. It accepts standard MIPI DCS commands (see
  [docs/hardware.md](docs/hardware.md)).
* The SPI flash U3 with Anycubic's images and fonts is not used and not
  touched.
* The Pi bridge works with Xvfb; a direct framebuffer or DRM backend does
  not exist yet.

## Disclaimer

This is an independent community project. It is not affiliated with,
endorsed by or supported by Anycubic or Nuvoton. "Anycubic" and "i3 Mega"
are trademarks of their owners and are used here only to describe the
hardware.

This repository contains no Anycubic or Nuvoton code, firmware, images or
fonts. The stock firmware was never read out or decompiled (the chip was
read-protected and was erased); everything here was written from the
public NUC100/NUC120 datasheet and from measurements on the board.

You modify your hardware at your own risk: erasing the chip
destroys the original firmware for good, and a wiring mistake (5 V on J4
hole 1) can damage your SWD adapter.

## License

GPL-3.0, see [LICENSE](LICENSE).
