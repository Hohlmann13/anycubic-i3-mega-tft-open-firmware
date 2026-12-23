# Guide: installing the open firmware on the MEL007 display

This guide takes an original Anycubic i3 Mega display (board MEL007,
NUC120LC1BN) from the stock firmware to the open firmware with a USB
bootloader. The SWD adapter is needed once; afterwards everything goes
over USB.

> [!CAUTION]
> Step 4 erases the whole chip. On a read-protected NUC120 (the normal
> case) **the Anycubic firmware is lost for good**: the protection exists
> precisely to prevent a backup. If you want to keep a working stock
> display, get a second one or stop after step 3.

All commands run from the repository root. OpenOCD scripts write their
logs into `logs/`. On Windows, either put `openocd.exe` on `PATH` or use a
variable:

```powershell
$oocd = "C:\path\to\xpack-openocd-0.12.0-7\bin\openocd.exe"
& $oocd -f interface/cmsis-dap.cfg -c "transport select swd" -f target/numicro.cfg -f tools/nuc120_readonly.cfg
```

The commands below are written as `openocd ...`. xPack OpenOCD's
`numicro.cfg` no longer selects SWD by itself, hence the
`-c "transport select swd"` in every call.

## 1. Identify the board

* Board marking **MEL007**, chip **U2 = NUC120LC1BN** (LQFP48), 12 MHz
  crystal Y1, SOIC-8 SPI flash U3, 4-pin UART connector J1
  (`VSS RX TX RST 5V`), Mini-USB socket J5, five unpopulated holes **J4**.
* With the stock firmware, J5 shows up as a USB drive
  (`2011:0221`, "M7-TFT") holding Anycubic's images. This drive is the
  SPI flash U3 and has nothing to do with the chip's own firmware.
* Displays with an STM32 instead of the NUC120 (i3 Mega S, "V0.0.2") are a
  different design and are not covered here.

## 2. SWD access through J4

J4 is Nuvoton's ICE header. Measured with a continuity tester:

| J4 hole | Signal | NUC120 pin |
|---|---|---|
| 1 (square pad) | **5 V supply**, do not connect | – |
| 2 | ICE_DAT (SWDIO) | 29 |
| 3 | ICE_CLK (SWCLK) | 30 |
| 4 | /RESET (optional) | 46 |
| 5 (smaller hole) | GND | – |

Solder a 4-pin header into holes 2–5, or three short wires into 2, 3 and
5. Insert the pins from the panel side and solder on the back, which keeps
the iron away from the panel. Cover panel and touch foil. Afterwards check
with the display unpowered that neighbouring holes do not beep against
each other.

> [!WARNING]
> **Hole 1 carries 5 V.** A 3.3 V adapter pin connected there can be
> destroyed. Leave hole 1 empty.

### Adapter

Any 3.3 V SWD adapter that OpenOCD supports should work. This project used
a **Seeeduino XIAO (SAMD21)** with Seeed's DAPLink firmware
(`simple_daplink_xiao.uf2` from the
[Seeed wiki](https://wiki.seeedstudio.com/Seeeduino-XIAO-DAPLink/)): double-tap
the RST pads, copy the UF2 file onto the drive that appears, and the XIAO
becomes a CMSIS-DAP probe. Any Arduino sketch can be put back later.

| XIAO | Signal | J4 hole |
|---|---|---|
| D9 | SWDIO | 2 |
| D10 | SWCLK | 3 |
| D8 | nRESET (optional, the scripts reset over SWD) | 4 |
| GND | GND | 5 |
| 3V3, 5V | **not connected** | – |

Keep the wires short (below 15 cm). If OpenOCD reports
`SWD ack not OK` or `cannot read IDR`, SWDIO and SWCLK are most likely
swapped: on the XIAO, counted from the USB socket down the right-hand
side, the pins are 5V, GND, 3V3, D10, D9, D8, D7. Swapping them does no
harm.

An ST-Link V2 clone (`-f interface/stlink.cfg`) should also work but was
not tested.

### Power

Power the display from its own Mini-USB socket J5 (or from `5V`/`VSS` on
J1). Connect the adapter's GND to J4 hole 5 in any case. The SWD adapter
does not power the display.

## 3. Check the read protection (read-only)

```
openocd -f interface/cmsis-dap.cfg -c "transport select swd" -f target/numicro.cfg -f tools/nuc120_readonly.cfg -l logs/nuc120_check.txt
```

The script halts the CPU briefly, reads the device ID and the
configuration word CONFIG0 through the ISP interface (the only flash
command it ever issues is ISP READ) and lets the firmware run on. A
stock display looked like this:

```
SWD DPIDR 0x0bb11477
Cortex-M0 r0p0 processor detected
Device ID (PDID) = 0x10012008 (expected 0x10012008 for NUC120LC1BN)
CONFIG0 = 0xf8affffc
  LOCK  (bit 1) = 0  -> LOCKED
  CBS   (bit 7) = 1  -> boots from APROM
```

Do not trust OpenOCD's own "Flash is (not) locked" message from
`flash info`: the `numicro` driver reads the wrong address for it.

### If the chip is NOT locked (LOCK = 1)

Make a backup before anything else, twice, and compare:

```
openocd -f interface/cmsis-dap.cfg -c "transport select swd" -f target/numicro.cfg -c "set NUC_MODE backup" -c "set NUC_OUT backups/nuc120/run1" -f tools/nuc120_readonly.cfg -l logs/nuc120_backup1.txt
openocd -f interface/cmsis-dap.cfg -c "transport select swd" -f target/numicro.cfg -c "set NUC_MODE backup" -c "set NUC_OUT backups/nuc120/run2" -f tools/nuc120_readonly.cfg -l logs/nuc120_backup2.txt
python tools/nuc120_dump.py convert backups/nuc120/run1
python tools/nuc120_dump.py convert backups/nuc120/run2
python tools/nuc120_dump.py compare backups/nuc120/run1 backups/nuc120/run2
```

Each run yields `aprom.bin` (32 KB), `ldrom.bin`, `dataflash.bin`,
`config.bin` and `aprom_ahb.bin` (APROM read a second way, directly over
the debug bus). Keep a copy somewhere else. With this backup the stock
firmware can be written back later. Then skip step 4: an unlocked chip
does not need the erase, and `tools/nuc120_erase.cfg` refuses to run on
one. Please open an issue if you find an unlocked board.

### If the chip is locked (LOCK = 0)

Nothing but the device ID and CONFIG can be read. The only way forward is
step 4.

## 4. Erase the chip (irreversible)

[tools/nuc120_erase.cfg](../tools/nuc120_erase.cfg) uses OpenOCD's
`numicro chip_erase` (ISP command 0x26: APROM, LDROM, data flash and
CONFIG in one go). Without a confirmation word it only does a dry run:

```
openocd -f interface/cmsis-dap.cfg -c "transport select swd" -f target/numicro.cfg -f tools/nuc120_erase.cfg -l logs/nuc120_erase_dryrun.txt
```

It refuses if the device ID is not 0x10012008 or if the chip is not
locked. The real erase:

```
openocd -f interface/cmsis-dap.cfg -c "transport select swd" -f target/numicro.cfg -c "set NUC_ERASE_CONFIRM ERASE-NUC120" -f tools/nuc120_erase.cfg -l logs/nuc120_erase.txt
```

Expected output:

```
Before: CONFIG0 = 0xf8affffc  CONFIG1 = 0x00018000
Erasing the whole chip (APROM, LDROM, data flash, config) ...
After:  CONFIG0 = 0xffffffff  CONFIG1 = 0xffffffff
```

Unplug the display's power once so that the chip loads the new
configuration, then run step 3 again. Expected: `CONFIG0 = 0xffffffff`,
`LOCK = 1`. The screen stays white until the new firmware runs. The
erased chip boots from APROM on its internal 22 MHz oscillator; the
firmware switches to the crystal and the PLL itself.

## 5. Build

Windows (PowerShell), with `arm-none-eabi-gcc` on `PATH` or in
`ARM_GCC_BIN`:

```powershell
powershell -ExecutionPolicy Bypass -File firmware\build.ps1
```

Linux, macOS, WSL:

```
make -C firmware
```

Results in `firmware/build/`:

| File | Size | Where it goes |
|---|---|---|
| `mel007.elf` / `mel007.bin` | about 7.5 KB | firmware, APROM |
| `boot_usb.bin` | about 4.0 KB of 4 KB | bootloader for J1 and USB, LDROM (**recommended**) |
| `boot.bin` | about 2.8 KB | bootloader for J1 only, with a progress bar on screen |
| `ramtest.elf` | 0.5 KB | colour bar test that runs from SRAM, optional |

Without a toolchain, take the same files from a release, put them into
`firmware/build/` and check them against `SHA256SUMS`.

Optional first test without touching the flash: load the colour bar
program into SRAM and run it:

```
openocd -f interface/cmsis-dap.cfg -c "transport select swd" -f target/numicro.cfg -c "set RAM_ELF firmware/build/ramtest.elf" -f tools/nuc120_ram_run.tcl
```

![Colour bars drawn by the SRAM test program](images/ramtest_colorbars.jpg)

## 6. Write bootloader and firmware over SWD

Bootloader into the LDROM (read back word by word through ISP):

```
openocd -f interface/cmsis-dap.cfg -c "transport select swd" -f target/numicro.cfg -c "set BOOT_BIN firmware/build/boot_usb.bin" -f tools/nuc120_flash_ldrom.tcl -l logs/nuc120_flash_ldrom.txt
```

Firmware into the APROM (only the pages the ELF covers, verified, then
started):

```
openocd -f interface/cmsis-dap.cfg -c "transport select swd" -f target/numicro.cfg -c "set FW_ELF firmware/build/mel007.elf" -f tools/nuc120_flash.tcl -l logs/nuc120_flash.txt
```

The start screen appears: a blue title bar "MEL007 OPEN FIRMWARE",
version, clock source, a colour strip (photo in the [README](../README.md)). Touching the screen paints red
dots and shows the raw touch values.

## 7. Bootloader first (CONFIG0.CBS)

So far the chip boots straight into the firmware. If a future firmware
hangs, only SWD would help. With CBS = 0 the bootloader starts first at
every power-on and offers the rescue paths described below.

Show what the script would do (changes nothing):

```
openocd -f interface/cmsis-dap.cfg -c "transport select swd" -f target/numicro.cfg -f tools/nuc120_config_cbs.tcl
```

Write it:

```
openocd -f interface/cmsis-dap.cfg -c "transport select swd" -f target/numicro.cfg -c "set CBS_TARGET ldrom" -c "set CBS_WRITE 1" -f tools/nuc120_config_cbs.tcl -l logs/nuc120_cbs_write.txt
```

The script changes only bit 7, refuses if the lock bit would change or if
the LDROM holds no plausible bootloader, and reads the word back
(0xFFFFFFFF → 0xFFFFFF7F on the tested board). An interruption leaves
CONFIG0 at 0xFFFFFFFF, the state before. `CBS_TARGET aprom` undoes it. The
new boot source applies from the next power-on.

You can now remove the SWD adapter.

## 8. Use and update over USB

Connect J5 to the PC or Pi. The display appears as a serial port without
any driver (Windows: "USB Serial Device (COMx)", Linux: `/dev/ttyACM0`, or
`/dev/mel007` with the udev rule from `pi/`).

```
pip install pyserial
python tools/mel007_host.py COMx ping           # Linux: /dev/ttyACM0
python tools/mel007_host.py COMx demo
python tools/mel007_host.py COMx touch 10
python tools/mel007_host.py COMx beep
python tools/mel007_host.py COMx flash firmware/build/mel007.bin
```

`flash` switches the firmware into the bootloader, erases, writes and reads
back everything but the first 8 bytes, then writes and reads back these, and
starts the new firmware. Without them the bootloader starts nothing, so an
update that fails can simply be repeated. About 2 s over USB. The serial port
disappears and comes back in between; the tool reopens it.

## 9. Rescue without a debugger

Requires step 7 (bootloader first) and `boot_usb.bin` in the LDROM.

* **Firmware hangs:** unplug the display, put a finger on the screen and
  plug it in again. The bootloader beeps and stays in rescue mode without
  a time limit (PING flag bit 4). Then run
  `python tools/mel007_host.py <port> flash firmware/build/mel007.bin`.
* **Update interrupted** (power lost while writing): the bootloader finds
  no valid firmware and stays by itself. Flash again as above.
* Over J1 the bootloader also listens for 300 ms after every power-on;
  `mel007_host.py <port> rescue <file>` uses that window.

SWD is only needed again to replace the bootloader itself.

## How the pinout was found

The erased chip has no firmware to analyse, so the pins were found by
measurement. The scripts are kept in `tools/` for anyone porting this to
a different board revision:

* [tools/nuc120_pin_trace.tcl](../tools/nuc120_pin_trace.tcl) puts every
  GPIO into its weak pull-up reset state and logs each pin that goes low.
  Touching the pads of the panel's flex cable one after another with a
  probe that goes to GND **through a 1 kΩ resistor** gives the order of
  the pins on the cable.
* [tools/nuc120_panel_probe.tcl](../tools/nuc120_panel_probe.tcl) drives
  the panel bus directly over SWD with a given CS/RS/WR assignment and
  fills a small square, enough to identify the control lines.
* J1 was identified as UART1 by sending bytes from a USB-serial adapter
  and watching PB4 over SWD.

The results are in [hardware.md](hardware.md).
