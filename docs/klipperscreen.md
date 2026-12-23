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
2. Clone this repository on the Pi as the same user and run the installer:
   ```
   git clone https://github.com/Hohlmann13/anycubic-i3-mega-tft-open-firmware.git
   cd anycubic-i3-mega-tft-open-firmware
   ./pi/install_mel007.sh
   ```
   This is for a display on USB (J5). For any other port, name it in the
   last line: `./pi/install_mel007.sh /dev/serial0`.

   The script installs `xvfb python3-numpy python3-serial python3-xlib
   xdotool`, creates `mel007-xvfb.service` and `mel007-screen.service`,
   redirects the existing `KlipperScreen.service` to display `:99` with a
   drop-in (Moonraker can still restart it), installs the udev rule and
   adds the user to the `dialout` group. It expects KlipperScreen in
   `~/KlipperScreen` with its environment in `~/.KlipperScreen-env`. For
   other places set `KLIPPERSCREEN_DIR` and `KLIPPERSCREEN_VENV`, every
   time you run it: the script does not store them.
3. If it says that you are new in the group `dialout`, reboot before you
   use the port yourself (calibration, test pattern, `mel007_flash.sh`).
   The screen works without that.
4. Port and extra options live in `/etc/default/mel007`, for example
   `MEL007_ARGS="--fps 15"`. After a change by hand:
   `sudo systemctl restart mel007-screen`.

Run the script again after a `git pull` and after moving the folder, since
the services run from there. It renews everything it has installed and
keeps the settings. If it stops half-way (no network, for example), it
says so and can simply run again; KlipperScreen moves to the display only
in its last step. It does not touch the link for [M300](#m300): after moving
the folder, renew that one yourself.

Uninstall: `./pi/install_mel007.sh --uninstall`. KlipperScreen then runs
on its own X server again. The settings, the calibration, the packages, the
group and what you have added to Moonraker and Klipper stay; the script
prints how to remove them. Do that before you delete the folder.

Logs: `journalctl -u mel007-screen -f`, see also
[Troubleshooting](#troubleshooting). If the display is missing, the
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

J1 has no flow control: what arrives while the display draws a large area has
to fit into its buffer of 1 KB. So the bridge sends pictures in smaller pieces
there, of at most 13,000 pixels. That is safe with every firmware since 0.3.2
and costs about 5 ms for a page (both simulated). The bridge takes the link for
J1 if no USB host has set up the display (PING says so), so do not connect J5 to
a computer at the same time.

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

## Sounds

The buzzer of the display plays the beeps of `M300` in the G-code and, if you
like, a tune at the end of a print and a click on each touch. That needs

* firmware 0.5.0 or later on the display, which plays in the background. With an
  older one everything stays silent, and the log says `no sounds: they need
  firmware 0.5.0 or later on the display`;
* the service `mel007-screen`, and for all but the click Moonraker 0.9 or later
  on the same computer.

### M300

In the folder of this repository:

```
ln -s "$PWD/pi/mel007_macros.cfg" ~/printer_data/config/
```

Then add the line `[include mel007_macros.cfg]` near the top of `printer.cfg` and
restart Klipper. Do not put it at the end, below the `SAVE_CONFIG` block: Klipper
would ignore the whole block, with the PID values, the Z offset and the bed mesh.

| G-code | Sound |
|---|---|
| `M300 S440 P200` | 440 Hz for 200 ms (100 to 5000 Hz, up to 2000 ms) |
| `M300` | 1000 Hz for 100 ms |
| `M300 S0 P200` | a pause of 200 ms between two tones |

The print does not wait for the tones. They play one after the other; up to 64
can wait, more are dropped. Klipper reads ahead of the print head: put `M400`
in front of `M300` if the moves before it have to be finished first.

* **Your configuration has an `M300` macro already:** keep only one of the two.
  Klipper merges them without a message, and the one that is read last wins. If
  the name of yours is written `m300`, there is a configuration error instead.
  To beep in both ways, leave this file out and copy the lines below `gcode:`
  into your own macro.
* **The service does not run:** there is no sound, but the print goes on.
  Klipper writes `Remote Call Error` to `klippy.log`, or Moonraker writes
  `Unknown method received` to `moonraker.log`.
* **Do not change the file in Mainsail or Fluidd.** It belongs to this repository,
  and Moonraker does not [update](#updates-through-moonraker) a repository with
  changed files. For a macro of your own, copy it into `printer.cfg` and leave out
  the `[include]` line.
* **Klipper does not start if the file is missing.** So take the `[include]` line
  out of `printer.cfg` before you delete this folder or go back to a version
  without the file. After moving the folder, run this in the new one before
  Klipper starts again:
  `ln -sf "$PWD/pi/mel007_macros.cfg" ~/printer_data/config/`

### Click and tunes

These are options in `/etc/default/mel007`, for example
`MEL007_ARGS="--beep-touch --beep-print"`. Afterwards:
`sudo systemctl restart mel007-screen`.

| Option | Meaning |
|---|---|
| `--beep-touch` | a click of 10 ms on each touch, but not while something else plays |
| `--beep-print` | a rising tune when a print is finished, a falling one when it has failed: after an error in the file, or if Klipper shuts down, restarts or goes away during the print. None if you cancel it, unless there was an error message in the 30 s before. Klipper itself has to read the file, as with prints from Mainsail, Fluidd or KlipperScreen |
| `--moonraker PATH` | the Unix socket of Moonraker, if it is not `~/printer_data/comms/moonraker.sock` |
| `--moonraker=` | with nothing after the equals sign: no connection to Moonraker, so no `M300` and no tunes |

The click comes about 30 ms after the touch, and up to 80 ms while a page
builds up (simulated).

Moonraker may restart at any time. The log says `no connection to Moonraker at
...` once, and the sounds are back within about half a minute. If two bridges
use the same Moonraker, only the first one gets sounds.

### Testing the sounds

First the display alone, then everything together:

```
sudo systemctl stop mel007-screen
python3 tools/mel007_host.py /dev/mel007 beep 440 500      # Hz, ms
sudo systemctl start mel007-screen
```

and `M300 S440 P500` in the console of Mainsail or Fluidd.

## Test pattern without X

```
sudo systemctl stop mel007-screen
python3 pi/mel007_screen.py pattern --port /dev/mel007
sudo systemctl start mel007-screen
```

Sends a test pattern and measures the transfer (on Windows only the middle
line, with `--port COMx`). Only one program at a time can use the port:
while the service runs, others get "Could not exclusively lock port".

## How fast is it?

```
sudo systemctl stop mel007-screen
python3 pi/mel007_screen.py bench --port /dev/mel007 --json before.json
# ... update the firmware or the bridge ...
python3 pi/mel007_screen.py bench --port /dev/mel007 --compare before.json
sudo systemctl start mel007-screen
```

The benchmark takes up to a minute, with `--quick` about 15 s, and works with
every firmware since 0.3. It prints mean and maximum time, KB/s and the
time the Pi computes (100 % is one core) for

* PING and TOUCH: the shortest round trips;
* a page as BLIT_PAL and as BLIT_RLE, encoded beforehand: only the link and
  the display;
* the same pages through the whole bridge, which also compares, encodes and
  asks for touches, with and without its second thread;
* a changed label, a pressed button, and a screen on which nothing changes;
* noise as plain BLIT: the raw speed of the link.

`--compare` puts the results next to those of an earlier `--json` file. That
file has the versions and the type of the computer, but no names.

## Statistics and debugging

Every 60 minutes, and when the connection to the display ends, the service
writes a line like this into its log, if anything happened in this time:

```
stats minutes=60.00 updates=742 kb=2210.5 update_ms=24.1 update_max_ms=171.9 polls=171240 poll_ms=1.13 taps=6 errors=0 reconnects=0 cpu=9.2 rss_mb=41.3
```

| Name | Meaning |
|---|---|
| `minutes` | the time this line is about, like everything else in it. An interval in which nothing happened has no line and counts nowhere |
| `updates`, `kb` | changes of the picture and their size (KB = 1000 bytes) |
| `update_ms`, `update_max_ms` | time for one, from reading the X screen to the last answer of the display: mean and longest |
| `polls`, `poll_ms` | how often the display was asked for touches, and the mean time until it answered |
| `taps` | touches that became a click |
| `errors` | errors in the log that ended the connection or prevented a new one; each counts once per outage |
| `reconnects` | how often the display worked again after that, or after a restart of Xvfb |
| `cpu` | time the bridge computed, in percent of one core |
| `rss_mb` | memory of the bridge in MB |

The lines are made for programs, too: always these names in this order, with
a number behind each. `--stats MINUTES` changes the interval, `--stats 0` turns the
lines off. `--debug` logs every touch and the areas of every update; that is a
lot, so only use it while looking for a problem. Both go into `MEL007_ARGS` in
`/etc/default/mel007`.

## Firmware updates from the Pi

Take the newest version on the
[releases page](https://github.com/Hohlmann13/anycubic-i3-mega-tft-open-firmware/releases)
that has a `mel007.bin`, and check the download:

```
version=v0.5.0      # the one you have picked
url=https://github.com/Hohlmann13/anycubic-i3-mega-tft-open-firmware/releases/download/$version
mkdir -p firmware/build
cd firmware/build
rm -f mel007.bin SHA256SUMS      # or a failed download would leave the old ones
curl -fL -O "$url/mel007.bin" -O "$url/SHA256SUMS"
grep mel007.bin SHA256SUMS | sha256sum -c      # must say: mel007.bin: OK
cd ../..
```

Then write it to the display (a firmware you have built yourself is in the
same place):

```
./pi/mel007_flash.sh firmware/build/mel007.bin
```

Stops the service, writes the firmware through the bootloader (verified
and started) and starts the service again, also if the update fails or the
connection to the Pi breaks off. After an interrupted update the display
waits in the bootloader and usually keeps its last picture: run the
command again. Rescue for a hanging firmware is described in
[jailbreak.md](jailbreak.md#9-rescue-without-a-debugger).

## Updates through Moonraker

> [!NOTE]
> Read in Moonraker's documentation and source, not tried yet. It is for version
> 0.5.0 or later on `main`. Older versions have no `pi/mel007_macros.cfg` and do not
> know the new options: do not switch to `main` for this before it has 0.5.0.

Mainsail and Fluidd can show new versions of this repository next to those
of Klipper and KlipperScreen, and install them. The clone on the Pi has to
be on `main` and without changes: `git status` says `On branch main` and
`nothing to commit`. Firmware in `firmware/build/`, logs and backups are
ignored by git and do not count.

1. Add this to `~/printer_data/config/moonraker.conf`:
   ```ini
   [update_manager mel007-screen]
   type: git_repo
   channel: stable
   path: ~/anycubic-i3-mega-tft-open-firmware
   origin: https://github.com/Hohlmann13/anycubic-i3-mega-tft-open-firmware.git
   primary_branch: main
   managed_services: mel007-screen
   ```
   The section has to have the name of the service. `stable` offers
   released versions only, the default (`dev`) every commit on `main`.
2. Allow Moonraker to restart the service, then restart Moonraker itself:
   ```
   printf '\nmel007-screen\n' >> ~/printer_data/moonraker.asvc
   sudo systemctl restart moonraker
   ```

Nothing is installed before you press the button. An update fetches the
files of the new version and restarts `mel007-screen`. It leaves alone:

* **the firmware of the display**: always a step of its own, see above;
* the units, the udev rule and the packages: run
  `./pi/install_mel007.sh` again if the changelog asks for it.

Moonraker's "hard recovery" deletes the folder and clones it again. What
git ignores is lost then, also `backups/`: keep a copy of the original
firmware somewhere else.

To take the entry out, delete the section from `moonraker.conf` and the
line from `moonraker.asvc`, then restart Moonraker.

## Going back to an older version

For example from 0.5.0 to 0.4.1, in this order, in the folder of this repository:

1. **The firmware**, only if you want the old one back as well: the old bridge also
   works with the new firmware (simulated). Do it while the newer tools are still
   here, as described [above](#firmware-updates-from-the-pi), with `version=v0.4.0`.
   The release v0.4.1 has no files, its firmware is the one of 0.4.0.
2. **The options**: take `--beep-touch`, `--beep-print`, `--moonraker`, `--stats`,
   `--debug` and `--one-thread` out of `MEL007_ARGS` in `/etc/default/mel007`. The
   bridge of 0.4.1 does not know them and ends at once, systemd starts it again and
   again, and the display keeps its last picture.
3. **The macro**: take the line `[include mel007_macros.cfg]` out of `printer.cfg` and
   restart Klipper, then `rm ~/printer_data/config/mel007_macros.cfg`. The older
   version does not have this file, and Klipper does not start without it.
4. **The bridge**:
   ```
   git checkout v0.4.1
   ./pi/install_mel007.sh
   ```

Port, rotation and calibration stay. `git checkout main`, or the branch you were on,
and the installer bring the newer version back.

## Troubleshooting

First look at the log: `journalctl -u mel007-screen -n 30`. The commands
below are for the folder of this repository.

| Symptom | Cause | What to do |
|---|---|---|
| The last picture stays, touch does nothing | A firmware update was interrupted and the display waits in the bootloader (log: `no valid firmware`), or the service is stopped | `./pi/mel007_flash.sh firmware/build/mel007.bin`, or `sudo systemctl start mel007-screen` |
| White screen, or an orange bar on black | The display waits in its bootloader: `boot_usb.bin` shows nothing after power-on, `boot.bin` shows the bar. The log says `no valid firmware` or `rescue mode` | The same flash command; for rescue mode see below |
| Black screen | KlipperScreen switches to black after a while without a touch (one hour, unless you change it), or it does not run | Tap the screen. If it stays black: `systemctl status KlipperScreen` and `~/printer_data/logs/KlipperScreen.log` |
| Start screen "MEL007 OPEN FIRMWARE" stays | The display is fine but gets nothing: the service does not run, or it uses another port | `systemctl status mel007-screen`, `sudo systemctl start mel007-screen`; set the port with `./pi/install_mel007.sh /dev/...` |
| Log: `could not open port /dev/mel007` ... `No such file or directory` | The Pi does not see the display, or the udev rule is missing | `lsusb -d 1209:` lists the display. If not: cable, connector J5. If it does: `./pi/install_mel007.sh` |
| `Permission denied` on `/dev/mel007` | The user is not in the group `dialout`, or was added after this login (`groups` shows what counts) | If the service logs it: `./pi/install_mel007.sh`. If only your own commands say it: reboot |
| `Could not exclusively lock port` | Two programs want the port: your own command while the service runs, or the service during a calibration | Stop the service before your command, `sudo systemctl stop mel007-screen`, and start it afterwards |
| Picture but no touch | The calibration is missing or wrong, and the taps land somewhere else | [Calibrate](#touch-calibration). If that says `no touch at point 1`, the touch panel reports nothing: check its cable |
| No sound | The firmware is older than 0.5.0, or there is no connection to Moonraker; the log has a line about either. If Klipper says `Unknown command:"M300"`, it does not know the macro | [Sounds](#sounds), and there [Testing the sounds](#testing-the-sounds) |
| Touch mirrored or swapped, also after rotating | The calibration does not fit this display. The rotation is not the cause: it turns picture and touch together | [Calibrate](#touch-calibration), and rotate only with `./pi/install_mel007.sh --rotate` |
| KlipperScreen is on HDMI again | The drop-in is gone; `systemctl cat KlipperScreen` must show `mel007.conf`. An update of KlipperScreen keeps it, `systemctl revert` does not | `./pi/install_mel007.sh` |
| Service restarts all the time (`activating (auto-restart)`) | It ends right away: a wrong option in `/etc/default/mel007`, a missing package, or the clone was moved | `journalctl -u mel007-screen -u mel007-xvfb -n 30` has the reason. Correct the file, or run `./pi/install_mel007.sh` again |
| Log: `rescue mode, waiting for a firmware update` | Something touched the screen at power-on: a finger, or a frame that presses on it | Switch the display off and on without touching it, or write a firmware with `./pi/mel007_flash.sh` |

## How the bridge works

* Reads the Xvfb screen straight from its file (`-fbdir`, XWD format, via
  mmap). 16 bit is RGB565 like the panel, so no conversion is needed.
* Compares it with what the display shows, in 16-row stripes, and merges
  neighbouring areas. Each area goes out as BLIT_PAL (as BLIT_RLE to
  firmware before 0.3.3), or as plain BLIT where that is not longer; frames
  up to 64 KB, over J1 up to 26 KB. While one frame is on its way, a second
  thread encodes the next ones (`--one-thread` turns that off).
* At most 20 updates per second (`--fps`); touch is also polled between
  the pieces of a large update.
* Touch: a press counts after 2 readings in a row, a release after 2
  readings without pressure; the position is the median of the last 3
  readings, so single outliers do not jump.
* Clicks go to Xvfb through the XTEST extension (python3-xlib), or through
  `xdotool` without python3-xlib. `--pointer uinput` creates a real Linux
  touch device instead (for Xorg instead of Xvfb, untested).
* Tones: a thread of its own is connected to Moonraker's Unix socket, where it
  offers the remote method `mel007_beep` and follows the state of the print.
  Only the thread that owns the port sends the tones, one at a time: while it
  waits for the next change, or between the pieces of a large update. The
  display answers at once and plays in the background.
* If the display takes no data for 5 s, gives no answer for 3 s or is
  unplugged, or if Xvfb is gone, the bridge closes everything and tries
  again every 2 s. It does so, too, if a touch reading over J1 takes more than
  0.3 s: then the display has probably started again after a short power dip. It
  logs each error once, and as soon as everything works it sends the whole
  picture.
* A touch that is going on at that moment ends there, so that no button
  stays pressed. A finger that is still on the screen when the bridge is
  back counts only after it was lifted.

Offline tests against the simulated display
([tools/mel007_sim.py](../tools/mel007_sim.py)):
`python -m unittest discover -s tests -v`. `test_mel007_screen.py` covers
XWD variants, encodings, area detection, touch filter, calibration and the
update through the bootloader; `test_reconnect.py` covers what happens when
the display hangs, restarts or is unplugged and when the X server goes away;
`test_moonraker.py` and `test_sounds.py` cover the sounds with a simulated
Moonraker; `test_encoding.py` compares the bytes on the wire with those of
simple encoders; `test_bench.py` covers the benchmark; `test_j1.py` sends
pictures over J1 to the real firmware in the
[chip simulator](../tools/chipsim/README.md).
