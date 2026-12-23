# MEL007 open firmware protocol

Applies to the firmware ([firmware/main.c](../firmware/main.c)) from 0.3 to
0.5.0 and to the bootloader 0.3 / 0.3U in the LDROM
([firmware/boot.c](../firmware/boot.c)). The text describes 0.5.0 and says where
older versions differ; [compatibility](#compatibility) is about newer ones. This is
not the stock Anycubic `A`/`J` text protocol.

Host implementation: [tools/mel007_host.py](../tools/mel007_host.py)
(Python, pyserial).

## Links

* **J5, USB:** CDC-ACM serial port, `1209:0001` (pid.codes test ID,
  development only). Windows binds it without a driver (COMx), Linux as
  `/dev/ttyACM0`. The baud rate the host sets is ignored. Needs the
  crystal: USB runs from the 48 MHz PLL.
* **J1, UART1** (PB4 = RX, PB5 = TX): **1,000,000 baud, 8N1**, no flow
  control. The clock comes from the 12 MHz crystal, so the baud rate is
  exact.
* The firmware answers on the link the frame came in on. Use one link at a
  time.

If you use an Arduino Uno as USB-serial bridge on J1 (ATmega held in
reset), keep DTR and RTS low, otherwise the Uno resets. Its receive buffer
overruns on answers longer than about 200 bytes at 1 Mbaud, which is why
the host tool reads back in 128-byte blocks. A real USB-serial adapter,
the Pi's UART or USB do not have this problem.

## Frames

All numbers are little endian.

| Direction | Layout |
|---|---|
| host → display | `A5` · command (1) · length (2) · payload · CRC (1) |
| display → host | `5A` · command (1) · status (1) · length (2) · payload · CRC (1) |

CRC-8, polynomial 0x07, initial value 0, over everything after the sync
byte. Every frame that arrives completely gets exactly one answer, sent
after the command has been executed. The host waits for the answer before it
sends the next frame; that is the flow control. Between two frames the
display skips everything that is not `A5`. The payload of an answer has at most
256 bytes.

| Status | Meaning |
|---|---|
| 0 | ok |
| 1 | wrong CRC |
| 2 | unknown command |
| 3 | bad arguments: wrong length, outside the screen, and so on |
| 4, 5 | reserved, never sent |
| 6 | flash error (bootloader only) |
| 7–255 | not used yet |

What goes wrong is reported in this order:

1. **Timeout.** If the next byte of a frame does not come within 100 ms, the
   display drops the frame without an answer and waits for the next `A5`.
   The 100 ms start when it has worked off what it received before: drawing
   that can take another 60 ms (simulated), and the bootloader may wait for
   100 ms up to three times. So a host that has to give up in the middle of
   a frame, or gets no answer, sends nothing for at least 0.5 s; otherwise
   the display may take the next frame for the rest of the old one.
2. **Wrong CRC:** status 1, whatever else is wrong with the frame. The
   command is not executed, except for the pictures, see below.
3. **Unknown command or bad arguments:** status 2 or 3.

**Pictures** (BLIT, BLIT_RLE, BLIT_PAL) are drawn while they arrive, the
display has no memory for them. So when one is dropped, or gets another
status than 0, a part of its pixels may be on the panel already. If the wrong
bit was in the rectangle, they are even in another place: after a
wrong CRC or a missing answer the host has to draw the whole screen again.

**Large pictures over J1:** USB makes the host wait while the receive buffer
of the display is full, J1 does not. What arrives there while the display is
drawing has to fit into this buffer of 1023 bytes, the rest is lost. One large
plain area in a BLIT_RLE or BLIT_PAL is enough for that: 40 rows of one colour
(70 since firmware 0.5.0) can take as long as 1000 bytes on the line (simulated,
with a slow flash). The frame then stays
incomplete and gets no answer, and the next PING says so in bit 1. Sending the
same frame again does not help. So over J1

* a BLIT_RLE or BLIT_PAL should cover at most 14,000 pixels (480 × 29), or the
  whole frame should have at most 1000 bytes;
* without the crystal (PING bit 0 is 0) no frame should have more than 1000
  bytes: the chip runs at less than half the speed then.

## Firmware commands

| No. | Name | Payload to the display | Answer payload |
|---|---|---|---|
| 0x01 | PING | – | version string, 0 byte, flags (below) |
| 0x02 | FILL | x, y, w, h, colour (2 bytes each) | – |
| 0x03 | BLIT | x, y, w, h (2 each), then w·h pixels RGB565 (2 bytes each, row by row) | – |
| 0x04 | BLIT_RLE | x, y, w, h (2 each), then runs of 3 bytes: count−1 (1), colour (2); they must produce exactly w·h pixels | – |
| 0x05 | TOUCH | – | pressed (1), a (2), b (2): raw values 0–4095 |
| 0x06 | RAW | panel command (1), data bytes | – |
| 0x07 | BEEP | duration ms (2), frequency Hz (2) | – |
| 0x08 | TEXT | x, y (2 each), scale (1), foreground, background (2 each), text (ASCII, 1 to 51 characters) | x after the last character shown (2) |
| 0x09 | BOOTLOADER | – | – (then restart into the bootloader) |
| 0x0A | BLIT_PAL | x, y, w, h (2 each), palette size n (1, at most 128), n colours (2 each), then codes (below); firmware 0.3.3 and later | – |

PING flags, the last byte of the answer:

| Bit | Value | Meaning |
|---|---|---|
| 0 | 0x01 | the crystal is running |
| 1 | 0x02 | the receive buffer has overflowed since the last PING |
| 2 | 0x04 | the bootloader is answering |
| 3 | 0x08 | a USB host has configured the display |
| 4 | 0x10 | the bootloader is in rescue mode (finger at power-on) |
| 5 | 0x20 | the firmware knows BLIT_PAL; 0.3.3 and later |
| 6 | 0x40 | BEEP plays in the background; 0.5.0 and later |
| 7 | 0x80 | the firmware has restarted after a hang ([watchdog](#watchdog)), told once; 0.5.0 and later |

Bits 5 to 7 are about the firmware: ignore them if bit 2 is set.

BLIT_PAL codes, written one after the other until the payload ends; they
must produce exactly w·h pixels:

| Code | Meaning |
|---|---|
| 0x00–0x7F | one pixel of palette colour i |
| 0x80–0xBF | the last colour again, (code & 0x3F) + 1 times (1–64) |
| 0xC0–0xDF, b | the last colour again, ((code & 0x1F) << 8 \| b) + 1 times (1–8192) |
| 0xFF, lo, hi | one pixel of this colour |
| 0xE0–0xFE | invalid (status 3) |

Anti-aliased text consists mostly of single pixels in a few colours: one
byte each here, three with BLIT_RLE. A KlipperScreen page takes about
14 KB instead of 29 KB. `pal_encode()` in `pi/mel007_screen.py` builds the
palette from the colours that start the most runs; `mel007_sim.py` holds a
reference decoder.

* Coordinates: 480 × 320 landscape, (0,0) top left. Rectangles that cross
  the edge are rejected with status 3.
* A picture with too few pixels, too many, or an incomplete one at the end
  gets status 3; what does not fit into the rectangle is not drawn. Firmware
  up to 0.4.0 says status 0 to a BLIT_RLE with a wrong number of pixels.
* A frame carries at most 65,535 payload bytes, so one BLIT carries at most
  32,763 pixels. `mel007_host.py` splits larger images by rows.
* TOUCH: a is the position on layer PA0/PA2, b on layer PA1/PA3. The host
  does the calibration (see [hardware.md](hardware.md#touch)).
* RAW is for diagnosis: it passes a command with up to 63 data bytes to the
  panel unchanged, for example `0x36` (MADCTL) for another orientation or
  `0x21`/`0x20` to invert the colours. The display does not check it, and
  nothing takes it back: afterwards the picture may be mirrored, in wrong
  colours, in the wrong place or dark until the display is switched off and
  on. The bridge does not use it.
* PING and TOUCH ignore a payload. BOOTLOADER does too, but refuses one of
  more than 64 bytes with status 3.
* BEEP starts a tone and answers at once (PING bit 6). It plays in the
  background; pictures, touch and all other commands work meanwhile. Only one
  tone plays at a time: the next BEEP replaces it, also in the middle, and
  duration 0 only ends it. So a host that plays a tune has to wait until each
  tone is over. BOOTLOADER ends a tone, too. A tone lasts at most 2000 ms and
  has 100 to 5000 Hz. Values beyond that are not an error, the nearest one
  that is allowed sounds. Frequency 0 stands for 2700 Hz. A tone can be up to
  1 ms longer than asked. If it is shorter than its period, the display first
  makes it one period long, rounded up to whole milliseconds: 1 ms at 440 Hz
  (2.3 ms per period) lasts 3 to 4 ms.
* BEEP without PING bit 6 (firmware up to 0.4.0): the answer comes when the
  tone is over, and until then the display does nothing else. There are no
  limits, and every tone is about three times too low and three times too long
  (simulated).
* TEXT knows upper case letters, digits and punctuation (5×7 font,
  scale 1 = 6×8 pixels per character); lower case is shown as upper case,
  everything else as a question mark; a 0 byte ends the text. The scale is at
  least 1, x less than 480, and all 8 × scale pixel rows have to be on the
  screen, else status 3. Characters that do not fit into the line are left
  out; the answer tells where the text ended.
* BOOTLOADER answers first and then restarts the chip from the LDROM. Over
  USB the serial port disappears briefly and comes back; the host must
  reopen it.

## Watchdog

From version 0.5.0 on, the firmware starts again by itself when it hangs
(simulated, not tried on a display yet). The chip's watchdog has its own
oscillator for that. It is not accurate: the restart comes 6.6 s after the
firmware got stuck, but anything from 4.4 to 13.1 s is possible. The start
takes 0.6 s more.

* For the host this looks like a display that was unplugged for a moment. Over
  USB the serial port disappears and comes back, over J1 there is just no
  answer. The frame and the picture are lost; the start screen says
  `RESTARTED BY WATCHDOG`. A tone may go on until then.
* Normally an interrupt of the watchdog starts the firmware again directly. If
  that does not get through, for example because the stack has overflowed, the
  watchdog resets the chip 0.1 s later. If CONFIG0.CBS = 0, the bootloader then
  runs first, [as at power-on](#bootloader-ldrom), and **a finger on the screen
  keeps it in rescue mode**. So take the finger off a screen that hangs. RUN or
  a power cycle leaves the rescue mode.
* The first PING afterwards is answered with flag bit 7, the next one without.
  There may be an exception: if only the reset of the watchdog has helped and the
  bootloader ran first, the flag and the text on the start screen can be missing.
  The chip's manual does not say whether the register RSTSRC still names the
  watchdog then.
* A slow host does not trigger it: a frame may take any time, as long as no
  pause between two bytes is longer than 100 ms.
* The bootloaders run without it.
* If the oscillator does not start, the firmware works without a watchdog.

For tests there is the image `firmware/build/mel007_hangtest.bin`, which is not
part of a release. Its version string ends with `-hangtest`, and it has one more
command, 0x7F with one byte of payload. It answers with three bytes and then
hangs. They tell how the last restart came about: 1 if it was the watchdog's
interrupt, else 0; the lowest byte of the register RSTSRC at the start (bit 2 =
reset by the watchdog); and 1 if the chip has the bit 8 of NMI_SEL, else 0 (its
manual and Nuvoton's header disagree).

| Payload | How it hangs |
|---|---|
| 0 | not at all, only the answer |
| 1 | endless loop in the main program |
| 2 | the same with interrupts off |
| 3 | HardFault |
| 4 | endless loop inside the USB interrupt |
| 5 | like 1, but without the watchdog's interrupt, so that only its reset helps |

## Bootloader (LDROM)

Lives in the 4 KB LDROM and can only rewrite the APROM (the firmware),
never itself or the CONFIG words. Same frames, same links.

| No. | Name | Payload to the display | Answer payload |
|---|---|---|---|
| 0x01 | PING | – | `MEL007-BL 0.3U`, 0 byte, flags (bit 2 set, bit 4 in rescue mode) |
| 0x09 | BOOTLOADER | – | – (nothing to do, already running) |
| 0x20 | ERASE | address (4), length (4): 512-byte pages within 0–0x7FFF | – |
| 0x21 | WRITE | address (4), data: multiple of 4 bytes, at most 256 | – |
| 0x22 | READ | address (4), length (2): multiple of 4, at most 256 | the data |
| 0x23 | RUN | – | – (then starts the firmware; status 3 if the APROM holds no valid firmware) |

Update sequence (`mel007_host.py PORT flash file.bin`): PING → BOOTLOADER
→ PING until bit 2 → ERASE over the file size → WRITE everything from
address 8 on in blocks of 256 bytes → READ and compare → **WRITE the first
8 bytes last** → READ and compare them, and ERASE the first page again if
they are wrong → RUN → PING until the firmware answers.

The first 8 bytes are the start of the vector table, and the bootloader only
looks at these to tell whether there is a valid firmware. In this order an update
that breaks off, or finds an error when it compares, never leaves a bad firmware
that starts. Only a power failure can do that, in two short moments: while the first
page begins to be erased, and while the last of these 8 bytes are written (simulated).
Then the rescue mode helps: a finger on the screen at power-on.

When the bootloader runs:

* At every power-on and after a reset by the [watchdog](#watchdog), if
  CONFIG0.CBS = 0 ([jailbreak.md](jailbreak.md#7-bootloader-first-config0cbs)):
  * **finger on the screen:** beeps and stays in rescue mode without a
    time limit (PING bit 4), reachable over USB and J1;
  * **no valid firmware in the APROM** (for example power lost during an
    update): stays, reachable over USB and J1;
  * otherwise: listens on J1 for 300 ms (`mel007_host.py PORT rescue
    file.bin` uses this window), then starts the firmware.
* After firmware command 0x09: stays until RUN, or until 60 s pass without
  a frame and then a second without any byte (then starts the firmware if it
  is valid). The same goes for a bootloader that has heard something on J1 in
  its 300 ms.

A host that pings without a pause to catch those 300 ms has sent several PINGs
by the time the bootloader looks, and maybe a part of one. So after the first
answer with bit 2 it sends nothing for 0.5 s, and throws away what has arrived until
then.

Variants:

* `boot_usb.bin` (`MEL007-BL 0.3U`, J1 and USB, built with `-flto`, about
  4.0 KB): recommended. It only fits without screen output, so the picture
  freezes during an update. USB comes up only once the bootloader has
  decided to stay, so the 300 ms window exists on J1 only.
* `boot.bin` (`MEL007-BL 0.3`, J1 only): shows an orange bar and a
  progress bar that fills green while writing.

## Compatibility

Up to 1.0 and beyond, a host and a display of different versions work together,
because the protocol only grows in these ways:

* **New commands** get a number that was never used, and none that the bootloader (0x20 to
  0x23) or the test image (0x7F) has. An older display refuses them.
* **New flags** of PING tell what a display can do. A host ignores flags that it
  does not know, and does not use a new command without its flag. All eight bits of
  the flags byte are in use now.
* So there can be **more bytes in the answer to PING**, but only between the 0 byte and
  the last one. The flags byte always stays the last byte: a host takes it from
  there and not from behind the 0 byte. (All hosts of this project since 0.3.2 do that.)
* **New status codes** may come. For a host every status but 0 is an error.
* Commands, answers and flags that exist keep their layout and their meaning.

Pictures, touch and BEEP work in every combination of firmware, host tool and bridge of
0.3.3, 0.4.x and 0.5.0, only without what the older side does not know (simulated). Two
things to look out for:

* **Update with the host tool of 0.5.0.** The older ones keep the serial port open while the
  display restarts. If the port comes back under another name because of that, like
  `/dev/ttyACM1` instead of `/dev/ttyACM0` on Linux, their update over USB ends with
  `bootloader does not answer` before it has written anything (simulated). On the real
  display updates with 0.3 on Windows and with 0.3.3 on a Raspberry Pi worked. Over J1 there
  is no such problem.
* A BLIT_RLE with a wrong number of pixels gets status 3 instead of 0 since 0.5.0.

## Measurements

These are measured on the display, with the versions that they name. For 0.5.0 there are
only [simulated](#simulated-firmware-050) numbers yet.

Firmware 0.3.3 over USB on a Raspberry Pi 3 (Debian 13, dwc2 driver; the
display sits behind the Pi's internal USB hub):

| Operation | Time |
|---|---|
| PING or TOUCH, round trip | 1.1 ms |
| Payload throughput, any command | 109 KB/s |
| FILL whole screen | 43 ms |
| Full KlipperScreen page (BLIT_PAL, 14 KB, including encoding on the Pi) | 179 ms |
| Noise 480 × 320 (raw, 307 KB) | 2.8 s |

The Pi 3's USB host waits a whole 1 ms frame after each NAK. Up to 0.3.2
the firmware re-armed the bulk OUT endpoint only after copying a packet
into its ring, so the Pi met a NAK after almost every packet: 57 KB/s and
514 ms for the same page with BLIT_RLE. Since 0.3.3 the endpoint switches
between two packet buffers and is armed again before the copy.

Firmware 0.3 over USB (J5 directly on a Windows PC):

| Operation | Time |
|---|---|
| PING, round trip | 0.2 ms |
| TOUCH, round trip | 0.5 ms |
| BLIT 240 × 120 (57.6 KB) | 334 ms, 173 KB/s |
| Test pattern 480 × 320 through the bridge (RLE, 43 KB) | 0.29 s |
| Noise 480 × 320 (raw, worst case, 307 KB) | 1.78 s, 172 KB/s |
| Changed label 100 × 30 | 12 ms |
| Page change, flat UI with 6 buttons | 76 ms |
| Firmware update through the USB bootloader, end to end | 2.0 s (bootloader already active: 1.4 s) |

Firmware 0.3 over J1 through an Arduino Uno as USB bridge:

| Operation | Time |
|---|---|
| PING or TOUCH, round trip | 4.1 ms |
| FILL whole screen | 44 ms |
| BLIT 240 × 120 (57.6 KB) | 957 ms, 60 KB/s |
| Test pattern 480 × 320 through the bridge (RLE, 43 KB) | 0.73 s |
| Noise 480 × 320 (raw, 307 KB) | 5.1 s, 60 KB/s |
| Changed label 100 × 30 | 45 ms |
| Page change, flat UI with 6 buttons | 114 ms |

No receive overflow (PING bit 1) after 307 KB in one go. A direct UART
(for example the Pi's PL011) should reach about 100 KB/s at 1 Mbaud.

Endurance test over USB: port reopened 20 times, then 400 random commands
(including payloads of 56–129 bytes around the 64-byte packet
boundaries): no error. Updates over USB three times in a row without
error; an update deliberately interrupted after the erase leaves the
bootloader waiting and is repaired by the next run.

### Simulated, firmware 0.5.0

**Not measured on a display.** Pictures from
`python tools/chipsim/chipsim.py bench`, the other rows from the same
[simulator](../tools/chipsim/README.md), without the time that the computer needs to
encode the picture:

| Operation | USB, PC | USB, Pi 3 | J1, 1 Mbaud |
|---|---|---|---|
| PING, round trip | 0.1 ms | 1.1 ms | 0.3 ms |
| FILL whole screen | 25 ms | 26 ms | 25 ms |
| Noise 480 × 320 (raw, 307 KB) | 496 ms, 620 KB/s | 499 ms, 615 KB/s | 3.07 s, 100 KB/s |
| KlipperScreen page (BLIT_PAL, 15.5 KB) | 74 ms | 78 ms | 156 ms |
| The same page as BLIT_RLE (28.8 KB) | 74 ms | 79 ms | 289 ms |
| Changed label 100 × 30 | 3.9 ms | 4.8 ms | 11.4 ms |

Firmware 0.4.0 in the same simulator, to compare with: noise 1.73 s on a PC, 2.66 s on a
Pi 3 and 3.07 s over J1; the page as BLIT_PAL 168, 163 and 176 ms.

With raw pixels over USB, and with FILL, the simulator was at most 7 % away from what was
measured with 0.3 to 0.3.3. The speed over J1 cannot be compared: 60 KB/s were measured, but
through an Arduino Uno. The 100 KB/s are for a direct UART, which nobody has tried. Nobody
knows yet either whether a real computer sends as fast as the one in the simulator, and
whether the panel takes the pixels at that speed.
