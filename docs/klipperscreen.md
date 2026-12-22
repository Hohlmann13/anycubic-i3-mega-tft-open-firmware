# The MEL007 display as KlipperScreen screen

With the open firmware ([jailbreak.md](jailbreak.md)) the display becomes
a small USB screen. On the Raspberry Pi, KlipperScreen draws into an
invisible X display; a small service sends every change to the panel and
turns touches into mouse clicks.

![KlipperScreen on the MEL007 display, driven by a Raspberry Pi 3 over USB](images/klipperscreen.jpg)

> [!NOTE]
> Runs on a Raspberry Pi 3 (Debian 13 "trixie", KlipperScreen with the X11
> backend) over USB: KlipperScreen shows up, touch works, a full page takes
> about 0.18 s with firmware 0.3.3. Use 0.3.3 or later on a Pi: up to
> 0.3.2 the same page took about 0.5 s (see
> [protocol.md](protocol.md#measurements)). J1 on the Pi's own UART is
> still untested; reports are welcome.

```
KlipperScreen ──> Xvfb :99 (480×320, 16 bit) ──> /run/mel007/Xvfb_screen0
                                                      │ read by
                                           pi/mel007_screen.py
                                  changed areas ↓          ↑ touch (every 20 ms)
                                       display (USB on J5, or J1)
                  clicks via XTEST into Xvfb <─────────┘
```

## Connection

| Link | Port on the Pi | Status |
|---|---|---|
| USB on J5 | `/dev/mel007` (udev rule, ID `1209:0001`) | tested on a Pi 3: 109 KB/s (a PC: 173 KB/s), updates over USB |
| J1 through a USB-serial adapter | `/dev/ttyUSB0` / `/dev/ttyACM0` | tested from a PC (Arduino Uno as bridge): 60 KB/s |
| J1 on the Pi's UART pins (GPIO 14/15), **no USB** | `/dev/serial0` | prepared, untested |

Measured on the real display (details in [protocol.md](protocol.md)):

| | J1 (Uno bridge, PC) | USB (PC) | USB (Pi 3, 0.3.3) |
|---|---|---|---|
| Changed label 100 × 30 | 45 ms | 12 ms | |
| Page change, flat UI | 114 ms | 76 ms | |
| Full KlipperScreen page | | | 0.18 s |
| Full test pattern | 0.73 s | 0.29 s | |
| Touch query | 4 ms | 0.5 ms | 1.1 ms |

A page still builds up visibly from top to bottom: the panel has no
second frame buffer, so the new picture appears as it arrives.

USB is the fastest link and also powers the display: one cable is enough.

## Installation on the Pi

1. Install KlipperScreen as usual (for example with KIAUH). Without KIAUH,
   from a clone of KlipperScreen, as the Klipper user (asks for sudo):
   ```
   BACKEND=X NETWORK=n SERVICE=Y START=0 ./KlipperScreen/scripts/KlipperScreen-install.sh
   ```
   (X11 backend, no NetworkManager, service not started yet.) Its warning
   that no screen was found does not matter: the bridge provides one.
2. Clone this repository on the Pi, then:
   ```
   ./pi/install_mel007.sh              # USB (J5)
   ./pi/install_mel007.sh /dev/serial0 # or any other port
   ```
   The script installs `xvfb python3-numpy python3-serial python3-xlib
   xdotool`, creates `mel007-xvfb.service` and `mel007-screen.service`,
   redirects the existing `KlipperScreen.service` to display `:99` with a
   drop-in (Moonraker can still restart it), installs the udev rule and
   adds the user to the `dialout` group. It expects KlipperScreen in
   `~/KlipperScreen` with its environment in `~/.KlipperScreen-env`;
   override with `KLIPPERSCREEN_DIR` and `KLIPPERSCREEN_VENV`.
3. Port and extra options live in `/etc/default/mel007`, for example
   `MEL007_ARGS="--fps 15"`.
4. Uninstall: `./pi/install_mel007.sh --uninstall`.

Logs: `journalctl -u mel007-screen -f`. If the display is missing, the
service waits and retries every 2 s. If the display waits in the
bootloader, the service starts the firmware; if there is no valid
firmware, or the display is in rescue mode, it logs that and leaves the
display alone for `mel007_flash.sh`.

## Using J1 instead of USB

The display can also hang on the Pi's UART through the 4-wire cable on
J1, like it used to on the printer board. Firmware, bootloader and bridge
speak the same protocol there (1 Mbaud, 8N1).

| J1 | Raspberry Pi header |
|---|---|
| `5V` | pin 2 or 4 (5 V) |
| `VSS` | pin 6 (GND) |
| `TX` (display sends) | pin 10, GPIO15 / RXD |
| `RX` (display receives) | pin 8, GPIO14 / TXD |
| `RST` | leave open |

No level shifter is needed: the NUC120 runs at 3.3 V like the Pi. Use a
proper power supply, the Pi powers the display.

Enable the Pi's full UART (the mini UART of the Pi 3 cannot do 1 Mbaud
reliably):

```bash
sudo raspi-config     # Interface Options -> Serial Port:
                      # login shell over serial: No, hardware enabled: Yes
echo -e "enable_uart=1\ndtoverlay=disable-bt" | sudo tee -a /boot/firmware/config.txt
sudo systemctl disable hciuart
sudo reboot
```

(On older Raspberry Pi OS releases the file is `/boot/config.txt`.)
Afterwards `ls -l /dev/serial0` must point to `ttyAMA0`. Then
`./pi/install_mel007.sh /dev/serial0`.

With "bootloader first" the bootloader listens on J1 for 300 ms after
power-on. If a stray byte arrives then, it stays in the bootloader; the
bridge notices and starts the firmware.

## Portrait

```
./pi/install_mel007.sh --rotate 90     # or 270 for the other way round
./pi/install_mel007.sh --rotate 0      # back to landscape
```

<img src="images/klipperscreen_portrait.jpg" alt="KlipperScreen in portrait on the MEL007 display, in a printed mount on the printer frame" width="320">

The X screen becomes 320 × 480, KlipperScreen switches to its vertical
layout by itself, and the bridge turns the picture and the touch
positions. Choose 90 or 270 so that the picture is upright the way the
display is mounted; 180 turns landscape upside down. No firmware change,
and the touch calibration stays valid (it works in panel coordinates).
The setting lives in `/etc/default/mel007` (`MEL007_ROTATE` and
`MEL007_SIZE`).

320 pixels are narrow for KlipperScreen: buttons get small and long
names are cut off sooner, so landscape remains the better choice unless
the mounting calls for portrait. Pages build up from one side instead of
from the top, since the panel still writes its own rows.

## Touch calibration

Without a usable calibration file the bridge uses values measured on one
display (about 10 px accuracy). A calibration made on a PC
(`~/.config/mel007/calibration.json`, on Windows under the user profile)
can be copied to the Pi. To calibrate on the Pi:

```
sudo systemctl stop mel007-screen
python3 pi/mel007_screen.py calibrate --port /dev/mel007
sudo systemctl start mel007-screen
```

The display shows five yellow crosses one after another; tap each
briefly. The bridge fits an affine transform (which also handles swapped
and mirrored axes), saves it to `~/.config/mel007/calibration.json` and
then lets you draw for 15 s to check.

## Test pattern without X

```
sudo systemctl stop mel007-screen
python3 pi/mel007_screen.py pattern --port /dev/mel007
sudo systemctl start mel007-screen
```

Sends a test pattern and measures the transfer (on Windows only the middle
line, with `--port COMx`). Only one program at a time can use the port:
while the service runs, others get "Could not exclusively lock port".

## Firmware updates from the Pi

```
./pi/mel007_flash.sh firmware/build/mel007.bin
```

Stops the service, writes the firmware through the bootloader (verified
and started) and starts the service again. Rescue for a hanging firmware
is described in [jailbreak.md](jailbreak.md#9-rescue-without-a-debugger).

## How the bridge works

* Reads the Xvfb screen straight from its file (`-fbdir`, XWD format, via
  mmap). 16 bit is RGB565 like the panel, so no conversion is needed.
* Compares it with what the display shows, in 16-row stripes, and merges
  neighbouring areas. Each area goes out as BLIT_PAL (as BLIT_RLE to
  firmware before 0.3.3), or as plain BLIT where that is not longer; frames
  up to 64 KB.
* At most 20 updates per second (`--fps`); touch is also polled between
  the pieces of a large update.
* Touch: a press counts after 2 readings in a row, a release after 2
  readings without pressure; the position is the median of the last 3
  readings, so single outliers do not jump.
* Clicks go to Xvfb through the XTEST extension (python3-xlib), or through
  `xdotool` without python3-xlib. `--pointer uinput` creates a real Linux
  touch device instead (for Xorg instead of Xvfb, untested).
* If the display takes no data for 5 s, gives no answer for 3 s or is
  unplugged, or if Xvfb is gone, the bridge closes everything and tries
  again every 2 s. It logs each error once, and as soon as everything works
  it sends the whole picture.
* A touch that is going on at that moment ends there, so that no button
  stays pressed. A finger that is still on the screen when the bridge is
  back counts only after it was lifted.

Offline tests against the simulated display
([tools/mel007_sim.py](../tools/mel007_sim.py)):
`python -m unittest discover -s tests -v`. `test_mel007_screen.py` covers
XWD variants, encodings, area detection, touch filter, calibration and the
update through the bootloader; `test_reconnect.py` covers what happens when
the display hangs, restarts or is unplugged and when the X server goes away.
