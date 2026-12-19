# Changelog

Versions follow [semantic versioning](https://semver.org/). Development
happens on `develop` (Gitflow); `main` holds the released versions, each
tagged `vX.Y.Z` with binaries on the GitHub releases page.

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
