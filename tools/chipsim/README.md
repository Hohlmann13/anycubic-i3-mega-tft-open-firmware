# Chip simulator

Runs the real firmware image `mel007.bin` on a PC, without the display, and the
bootloaders as well. It models the NUC120LC1BN (Cortex-M0 with its cycle counts
and the peripherals the firmware uses), what is wired to it on the MEL007 board
(panel, touch foil, buzzer), and a computer that sends commands over USB or the
UART and collects the answers.

It is a model. **Its results are simulated and are never called a test on
hardware**, neither in documents nor in commit messages or release notes.

## Use

Needs Python 3 with numpy and pyserial, and a C# compiler: every Windows has
one, elsewhere the [.NET SDK](https://dotnet.microsoft.com/) 8 or newer. The
simulator is built on first use into `tools/chipsim/build/`, and again when
its source has changed (on Windows, if that path is too long for the compiler,
into `mel007-chipsim` in the folder for temporary files). That folder can be
deleted at any time.

```
python tools/chipsim/chipsim.py bench                 # speed of firmware/build/mel007.bin
python tools/chipsim/chipsim.py bench other.bin       # without a row for BLIT_PAL before 0.3.3
python -m unittest tests.test_firmware -v             # the firmware's tests
python -m unittest tests.test_update -v               # updates, rescue mode, the bridge
```

The tests that update from release 0.4.0 and go back to it need the `mel007.bin`
of that release. Set the variable `MEL007_FW_OLD` to its path, else they are skipped.

From Python (`tools/chipsim` and `tools` on the module path):

```python
import chipsim, mel007_testpics

frames = [frame for frame, _ in chipsim.bridge_frames([mel007_testpics.page(0)])[0]]
result = chipsim.run("firmware/build/mel007.bin", frames, model="pi")
result.error                    # why the run ended early, or None
result.answers[0].status, result.answers[0].ms
result.picture                  # what the panel shows, uint16 (320, 480)
```

`model` is the computer at the other end: `pc` and `pi` (a Raspberry Pi 3)
over USB, `uart` over J1. The options of the class `Options` in `ChipSim.cs`
can be given as well, for example `crystal=0` for a board whose crystal does
not start, or `slow_clock=15000` for a watchdog that is 50 % too fast.
`chipsim.Request` puts a finger on the screen or sets another timeout,
`chipsim.profile()` tells which functions the time goes to.

## A display to talk to

`live.py` runs the simulator as a child process and gives a program a serial
port to it that looks like the one of pyserial. So the project's own tools work
with the real firmware, here the host tool:

```python
import live, mel007_host
from unittest import mock

with live.Display("firmware/build/mel007.bin", "firmware/build/boot_usb.bin", cbs=0) as display:
    with mock.patch.object(mel007_host, "time", display):
        display.power(True)
        display.sleep(1)
        device = mel007_host.Mel007(None, ser=display.serial(open=True))
        device.flash_firmware(open("other.bin", "rb").read())
        display.state().aprom           # the same fields as from chipsim.run()
```

Time is simulated: it moves on only while the program waits, sends or receives,
and `display` takes the place of the module `time`. What the program itself
needs for its work costs no time. Waiting is cheap, a minute in the bootloader
takes a fraction of a second: the simulator leaves out rounds of a loop that
only waits, which changes nothing in the result (`every_round=1` turns that
off).

`display.power()` switches the display on and off, on request in the middle of
what the program does next, `display.touch()` puts a finger on the screen,
`display.set()` changes an option. As on Linux, the port is gone when the
display restarts, and if the program still holds the old one then, the new one
gets another name and cannot be opened until the display has restarted once more.
On J1 the port refuses every other baud rate than that of the display.

## What it is strict about

The run ends with an error that names the address and the program counter at

* an access to an address where nothing is, a write to the flash, an unaligned
  access, an undefined instruction, a jump to where no code is;
* a peripheral used without its clock or held in reset, a clock source that
  does not run, a wrong baud rate, an ADC channel whose pin is not analog, an
  operation of the flash without the ISB that the manual wants right behind it;
* everything the chip has but the model does not (yet), down to single bits of
  a register: better an error than a value the real chip would never deliver.

Some things do not end the run but are in the result: writes to
write-protected registers, which the chip ignores (`ignored_writes`), or would
have ignored if an interrupt had come while the firmware unlocked them
(`risky_writes`), what must not happen on the panel bus, like data lines that
change while WR is low (`violations`), windows for pixels that do not lie on the
panel (`bad_windows`), and bytes that the UART lost (`uart_overruns`). The SRAM
starts with random content, as after power-on, `stack_low` is the lowest stack
pointer of the run, `blocked` is the longest time in which an interrupt had to
wait, in cycles, and `ports` tells how the pins are set up at the end.

`tones` lists what the buzzer plays, from the level at its pin: start, length,
frequency and duty cycle, whether the program toggles the pin or the PWM does.
`buzzer_edges` are the single edges, `buzzer_on` is the level at the end. Where
the manual does not say what the PWM does (started again in the middle of a
period, or started before it knows its period), the run ends with an error.

The option `tick_after_read` is for changes of a register that the SysTick
interrupt changes as well: it is the address of the register, and an additional
interrupt comes right after each time it was read, before the program can write
it back. `tick_after_write` does the same after each write to a register (not of
the GPIO ports), for example between the three writes that unlock the protected
registers.

For the panel bus the result has the shortest times in CPU cycles (48 MHz, so
20.8 ns each), for commands and pixels separately and for each request: WR
low, WR high, WR period, data lines stable before the rising edge (`setup`) and
after it (`hold`), RS and CS stable before the falling edge (`select_setup`) and
after the rising one (`select_hold`).

A HardFault ends the run as well. With `hard_fault=1` it starts its handler, as
in the chip, and is noted in `faults`; another one in there locks the CPU up
until the NMI or a reset.

## Resets and the bootloader

The firmware and the watchdog can reset the chip. Then all peripherals and the
CPU start again, the SRAM keeps its content, and a host on USB notices that the
display is gone, sets it up again and goes on with its next request; the one
before is lost. `resets` lists when it happened, who it was, what starts, and
whether the watchdog was still counting.

What starts is the firmware in the APROM or the bootloader in the LDROM: after a
reset by a program its bit ISPCON.BS decides, after power-on and after a reset by
the watchdog CONFIG0.CBS (option `cbs`; the displays have 0, bootloader first).
`run()` and `Display()` take the image of the bootloader as well. Without one the
firmware starts at power-on, and a run ends where the bootloader would start.

The bootloader can read the flash, erase pages of the firmware and write words.
`flash_changes` lists all of that, `aprom` is the content at the end. A page takes
20 ms and a word 40 us (`erase_ms`, `write_us`), and the CPU stands still
meanwhile. Writing only turns ones into zeros. If the power fails or a reset
comes in the middle of it, each bit has changed with the probability that
corresponds to the time that has passed; that is a guess, see below. The flash
keeps its content without power, the SRAM comes back with random values.
Everything that is not cut short succeeds, unless `bad_word` is the address of a
word: one of its bits then stays 1 when it is written.

The manual leaves two things open, so there are options for both answers:

* `keep_sources`: does RSTSRC still name the watchdog after the bootloader has
  started the firmware with another reset (1, the default) or not (0)?
* `watchdog_stays=1` is the worst case for a bootloader that knows nothing about
  a watchdog: nothing stops it once it runs, no program and no restart by one.

`slow_clock` is the frequency of the watchdog's oscillator in Hz. A higher one
makes tests shorter, with 0 it never starts.

The register NMI_SEL makes an interrupt the NMI, as the chip's manual says. A
header for the whole chip family also has a write-protected enable bit in there.
With `nmi=2` the NMI only works if that is set; with `nmi=0` it never works, so
that only the ordinary interrupt and the reset are left.

## Timing

Instructions take the cycles of the Cortex-M0 manual. On top come wait states,
which the chip's manual only hints at (without the bit HPE in the register
CPR, which the firmware does not set, only sequential reads from the flash run
without wait). They were chosen so that the model fits what was measured on
the display. `timing=` selects one of three sets:

| Extra cycles for | `calibrated` (default) | `no waits` | `pessimistic` |
|---|---:|---:|---:|
| code, each word in a row | 0 | 0 | 1 |
| code, first word after a jump | 2 | 0 | 2 |
| data read from the flash | 2 | 0 | 2 |
| SRAM | 0 | 0 | 1 |
| GPIO | 1 | 0 | 1 |
| other peripherals (APB) | 1 | 0 | 1 |

* `calibrated` estimates speed.
* `no waits` is faster than the chip can be. Lower limits, like the shortest
  WR pulse, are checked with it.
* `pessimistic` tells whether something still holds on a slower chip.

The measured numbers are from [docs/protocol.md](../../docs/protocol.md#measurements);
simulated were the release images 0.3.2 (for the rows with 0.3) and 0.3.3:

| Firmware, link | | Measured on the display | Simulated |
|---|---|---:|---:|
| 0.3, USB on a PC | BLIT 240 × 120 | 334 ms | 336 ms |
| | noise 480 × 320, raw | 1.78 s | 1.80 s |
| | test pattern as BLIT_RLE | 0.29 s | 0.29 s |
| | PING | 0.2 ms | 0.13 ms |
| | TOUCH | 0.5 ms | 0.40 ms |
| 0.3.2, USB on a Pi 3 | raw pixels | 57 KB/s | 61 KB/s |
| 0.3.3, USB on a Pi 3 | raw pixels | 109 KB/s | 115 KB/s |
| | FILL whole screen | 43 ms | 42.8 ms |
| | PING | 1.1 ms | 1.1 ms |
| | TOUCH | 1.1 ms | 1.38 ms |

TOUCH on a Pi 3 fits worst. The model always waits 1 ms for an answer, counted
from the moment the display has it ready, while a real computer asks once in
every USB frame of 1 ms. So for short commands that take the display a while the
model is up to that time too slow.

## What it does not cover

* **The electrical side of the panel.** The model takes every pulse, however
  short. Whether the panel's controller, which is unknown, accepts it can only
  be seen on the display. The same goes for colours, orientation on the glass
  and brightness.
* **Real USB hosts.** Host controllers and drivers schedule in their own way,
  hubs and other devices share the bus, packets get lost. The model has three
  delays (pause between packets, retry after a NAK, fetching the answer). It
  can also send small, empty and repeated packets, reset the bus or configure
  the display again in the middle of a frame, and make control transfers or
  send bytes over the UART at the same time. Suspend and resume are missing, and
  a display on USB is always powered by its plug.
* **The analog side of the touch foil**: settling, noise, pressure. The model
  has ideal voltages. It also does not check that the ADC gets the pause it
  needs between two conversions.
* **How the buzzer sounds.** The result only has the tones at its pin.
* **How the flash behaves.** On the display it has its own times, it can fail in
  more ways than the one word of the option `bad_word`, a page or word that was
  cut short may read differently each time or fade later, and a supply
  that goes down slowly can do more harm than one that is gone at once. An
  update that survives everything here can still fail there.
* **Everything else about the flash**: CONFIG, the data flash, writing the
  LDROM. A program that tries it gets the error of the chip or ends the run.
* Timers, power-down, code in the SRAM; of the PWM all but channel 0 in
  auto-reload mode.
* Tolerances: oscillators, temperature, supply voltage, start-up times.

## Files

`ChipSim.cs` options, input, output · `Chip.cs` memory map and time ·
`Cpu.cs` instructions · `Core.cs` SysTick and interrupts · `Units.cs`
peripherals · `Usb.cs` USB controller · `Board.cs` panel, touch, buzzer ·
`Hosts.cs` the computer at the other end · `Live.cs` its serial port for a
program outside · `chipsim.py` builds and runs it · `live.py` a display to talk to.

The C# code has to compile with the C# 5 compiler of Windows: no `$""`, no
`=>` members, no `out var`, no tuples, no `nameof`, no `?.`. The tests in
`tests/test_chipsim.py` compare the instructions with an independent
description and check that the simulator stops where it has to.
