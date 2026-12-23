# Hardware reference: board MEL007

Measured on one board marked "MEL007 20180321", the original touchscreen
of an Anycubic i3 Mega. Other batches may differ.

## Parts

| Ref. | Part | Role |
|---|---|---|
| U2 | Nuvoton NUC120LC1BN, Cortex-M0, LQFP48 | the display controller |
| U3 | SPI NOR flash, SOIC-8, 4 MB | Anycubic's images and fonts (USB drive with the stock firmware); not used by the open firmware |
| Y1 | 12 MHz crystal | clock source, PLL to 48 MHz (needed for USB) |
| U1 | AMS1117-3.3 | 3.3 V for chip and panel |
| F1, D1 | fuse, SS14 Schottky diode | 5 V input from J1; D1 probably separates the USB supply |
| Q1, J2 | transistor, buzzer | buzzer driven from PA12 |
| J1 | 5-pin JST-XH `VSS RX TX RST 5V` | printer connector, UART1 |
| J4 | 5 holes, unpopulated | ICE/SWD header |
| J5 | Mini-USB | USB device |
| K1 | push button | function unknown |
| – | 480×320 TFT, 45-pin flex | 16-bit 8080 parallel bus |
| – | 4-wire resistive touch | directly on the NUC120's ADC |

## NUC120LC1BN

From the NuMicro NUC100/NUC120 datasheet / TRM (rev. 2.02):

| | |
|---|---|
| Core | Cortex-M0, up to 50 MHz (here 48 MHz from the PLL) |
| APROM | 32 KB at `0x0000_0000` (firmware) |
| Data flash | 4 KB at `0x0001_F000` |
| LDROM | 4 KB at `0x0010_0000` (bootloader) |
| CONFIG0 | `0x0030_0000` (low density parts have only this one word) |
| SRAM | 4 KB at `0x2000_0000` |
| Device ID (PDID) | `0x1001_2008` |

### CONFIG0

| Bit | Name | Meaning |
|---|---|---|
| 1 | LOCK | 0 = locked (security lock), 1 = open |
| 7 | CBS | boot from 0 = LDROM, 1 = APROM |
| 20–23 | CBORST, CBOV, CBODEN | brown-out detector |
| 24–26 | CFOSC | clock after reset: 0 = crystal, 7 = internal 22 MHz RC |
| 28 | CKF | crystal clock filter |

* Stock board: `0xF8AFFFFC` (locked, boot from APROM, crystal).
* After the chip erase: `0xFFFFFFFF` (open, boot from APROM, internal RC).
* With the bootloader first: `0xFFFFFF7F`.

With LOCK = 0, the debug port reads everything except the device ID and
CONFIG as `0xFFFFFFFF`. Only a full chip erase clears the lock (Nuvoton
AN0001). ICE_DAT and ICE_CLK are dedicated pins, so no firmware can
disable SWD: the chip can always be recovered.

## Pin 1 and package sides

Pin 1 is at the white dot of U2. Seen from the back with J1 on the right:

| Side | Pins | Signals | Goes to |
|---|---|---|---|
| right, bottom to top | 1–12 | PB12, PA8–PA11, PB4, PB5, supply | panel connector, J1 |
| top, right to left | 13–24 | USB (13–16), UART0 (17–20), SPI0 (21–24) | J5, flash U3 |
| left, top to bottom | 25–36 | PA15–PA12, ICE_DAT (29), ICE_CLK (30), AVSS, PA0–PA4 | J4, panel, touch |
| bottom, left to right | 37–48 | PA5–PA7, AVDD, PC7, PC6, PB15, crystal (44/45), /RESET (46), PVSS, PB8 | panel, Y1 |

## Connectors

### J1 (printer connector)

| Label | Signal |
|---|---|
| `VSS` | GND |
| `RX` | PB4 = UART1 RXD (data into the display) |
| `TX` | PB5 = UART1 TXD (data from the display) |
| `RST` | not used, leave open |
| `5V` | 5 V supply |

The NUC120 runs at 3.3 V; the stock UART protocol runs at 115200 baud,
the open firmware at 1 Mbaud. The original printer board drives this line
with 5 V.

### J4 (ICE / SWD)

| Hole | Signal | NUC120 pin |
|---|---|---|
| 1 (square) | **5 V supply** | – |
| 2 | ICE_DAT (SWDIO) | 29 |
| 3 | ICE_CLK (SWCLK) | 30 |
| 4 | /RESET | 46 |
| 5 (small) | GND | – |

### J5 (USB)

USB 2.0 full speed device. J5 alone powers the whole display. With the
open firmware: CDC-ACM serial port, `1209:0001`, product string "MEL007".

## Panel

480×320 TFT on a 16-bit 8080-style bus. RD is not connected to the
NUC120 (probably tied high), so nothing can be read back from the panel,
including its controller ID. The controller accepts the standard MIPI DCS
command set; the firmware uses

| Command | Value | Purpose |
|---|---|---|
| `0x01` | – | software reset |
| `0x11` | – | sleep out (then 120 ms or more) |
| `0x3A` | `0x55` | 16 bit per pixel (RGB565) |
| `0x36` | `0x28` | MADCTL: landscape, BGR order, origin top left |
| `0x29` | – | display on |
| `0x2A`, `0x2B`, `0x2C` | | column/page address, memory write |

### Bus

Bit n of the data bus is bit n of port A, except D0–D3 and D12, which are
on port B (PA12 drives the buzzer):

| Signal | NUC120 | Package pin |
|---|---|---|
| D0–D3 | PB0–PB3 | 17–20 |
| D4–D7 | PA4–PA7 | 36–39 |
| D8–D11 | PA8–PA11 | 7, 6, 5, 4 |
| D12 | PB12 | 1 |
| D13–D15 | PA13–PA15 | 27, 26, 25 |
| CS | PC7 | 41 |
| RS (D/C) | PC6 | 42 |
| WR | PB15 | 43 |
| RD | not connected to the MCU | – |
| RST | not controllable from the MCU (pulsing PB8 changes nothing) | – |

One pixel costs three port writes: port A with the data, port B with WR
low, port B with WR high. In a run of one colour the data stay, and only WR
moves.

| | Firmware 0.3 to 0.4.x | Firmware 0.5.0 |
|---|---|---|
| FILL of the whole screen | 43 to 44 ms, measured with 0.3 and 0.3.3 | 25 to 26 ms, simulated |
| One pixel in a run of one colour, on average | 270 ns in FILL, 375 ns in BLIT_PAL (0.3.3 and later), simulated | 165 ns in both, simulated |
| WR low, at least | 42 ns, calculated | 62 ns, calculated |
| WR high, at least | 146 ns, calculated | 42 ns, calculated |
| WR period, at least | 188 ns, calculated | 104 ns, calculated |

"Calculated" are the CPU cycles between the port writes (20.8 ns each) as if the chip
never had to wait for its memory and its ports. It does wait: with the wait states that fit
the measured speed, 0.5.0 has WR low for at least 83 ns, high for 62 ns, and a period of
146 ns. RS and CS are stable for at least 83 ns before WR falls and 62 ns after it rises, the
data lines for at least 62 ns before it rises and 104 ns after (calculated, 0.5.0).

The controller of the panel is unknown, so no data sheet tells its limits, and **nobody has
seen yet whether it takes the pixels at the speed of 0.5.0**. `tests/test_firmware.py`
checks the times in the [simulator](../tools/chipsim/README.md). `WR_HOLD` in
[panel.h](../firmware/panel.h) makes WR low longer, but not WR high, and that is the time
that has become shorter. How to make both longer:
[a firmware with a slower bus](testing.md#a-firmware-with-a-slower-bus).

Order on the flex cable as found with the pin tracer: PC7, PB15, (no
hit), PC6, (several pads without a hit), PA15, PA14, PA13, PB12, PA11 …
PA4, PB3 … PB0.

The backlight is always on (hard-wired). PB8 has an unknown function and
is not a panel signal.

## Touch

4-wire resistive, directly on the ADC:

* Layer A: PA0/PA2 (ADC0/ADC2), layer B: PA1/PA3 (ADC1/ADC3). Layer B has
  a pull-up, used for touch detection.
* On the tested board layer A gives x (about 596 at x = 40, 3188 at
  x = 440) and layer B gives y mirrored (about 2870 at y = 40, 827 at
  y = 280). An affine calibration reaches about 5 px mean and 9 px
  maximum error; the foil is slightly non-linear in the middle.

## Buzzer

PA12 drives Q1. PA12 has a pull-down (the base resistor). The bootloader
toggles it in software, and so did the firmware up to 0.4.0. Since 0.5.0 the
firmware connects it to PWM channel 0 while a tone plays; the rest of the time
it is a GPIO that drives low.

## Clocks

* 48 MHz for the CPU and USB: the PLL with the 12 MHz crystal. Without the crystal the
  chip runs from its internal 22 MHz RC oscillator, and only J1 works.
* 10 kHz for the watchdog (firmware 0.5.0 and later): another RC oscillator inside the
  chip, which goes on when the CPU and the crystal do not. It is inaccurate, between about
  5 and 15 kHz. So the [restart after a hang](protocol.md#watchdog) comes after 4.4 to
  13.1 s instead of 6.6 s.

## Other pins

* SPI flash U3: most likely on SPI0 (PC0–PC3), not verified and not used.
* UART0 (PB0–PB3) shares its pins with the panel bus D0–D3.
