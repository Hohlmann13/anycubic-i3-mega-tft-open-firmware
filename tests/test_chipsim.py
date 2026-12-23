# Tests of the chip simulator itself (tools/chipsim) with tiny hand-made
# programs: it has to calculate like a Cortex-M0, and it has to stop at
# everything the real chip would not do. The firmware runs in it in
# test_firmware.py.
import itertools
import os
import struct
import sys
import unittest

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools", "chipsim"))

import chipsim  # noqa: E402
import live     # noqa: E402

SRAM, SRAM_END = 0x20000000, 0x20001000
CODE = 0xC0                         # the program starts after the vectors
STOP = [0xDE00]                     # an undefined instruction ends the run
FOREVER = [0xE7FE]


def setUpModule():
    if not chipsim.find_compiler():
        reason = "no C# compiler for the chip simulator"
        if os.environ.get("MEL007_REQUIRE_FW") == "1":
            raise RuntimeError(reason)
        raise unittest.SkipTest(reason)


def image(code, vectors=None):
    addresses = [SRAM_END, CODE | 1] + [0] * 46
    for number, index in (vectors or {}).items():
        addresses[number] = CODE + 2 * index | 1
    return struct.pack("<48I", *addresses) + struct.pack("<%dH" % len(code), *code)


def run(code, table=b"", timing="no waits", vectors=None, requests=(), **options):
    """Runs halfwords of Thumb code from the reset on. table comes after it;
    vectors are {number: index of the first halfword of a handler}."""
    return chipsim.run(image(code, vectors) + table, requests, timing=timing, **options)


def logged(result, count):
    """The first words in the SRAM."""
    return list(struct.unpack_from("<%dI" % count, result.sram))


def halves(word):
    return [word & 0xFFFF, word >> 16]


def load(register, value):          # ldr rX; b over the word
    return [0x4800 | register << 8, 0xE001] + halves(value)


def write(address, value):          # ldr r0; ldr r1; str r1, [r0]; b over the two words
    return [0x4801, 0x4902, 0x6001, 0xE003] + halves(address) + halves(value)


def read(address, load=0x6800):     # ldr r0; ldr r0, [r0]; nop; b over the word
    return [0x4801, load, 0xBF00, 0xE001] + halves(address)


UNLOCK = sum((write(0x50000100, key) for key in (0x59, 0x16, 0x88)), [])
CLKSEL0 = 0x50000210
RSTSRC, WTCR = 0x50000004, 0x40004000
RESET_BY_WATCHDOG, RESET_BY_FIRMWARE = 2, 5     # bits of RSTSRC


class StrictnessTest(unittest.TestCase):
    def assertStops(self, code, message, **options):
        error = run(code, **options).error
        self.assertRegex(error or "no error", message + r".*\(PC 0x[0-9a-f]+\)$")

    def test_memory_map(self):
        self.assertStops(write(0, 1), "HardFault: write to the flash at 0x00000000")
        self.assertStops(write(SRAM_END, 1), "HardFault: write to 0x20001000, where nothing is")
        self.assertStops(read(SRAM_END), "HardFault: read from 0x20001000, where nothing is")
        self.assertStops(read(0x8000), "HardFault: read from 0x00008000, where nothing is")
        self.assertStops(read(0x40020000), "HardFault: read from 0x40020000, where nothing is")

    def test_alignment(self):
        self.assertStops(read(SRAM + 2), "HardFault: unaligned read of 4 bytes at 0x20000002")
        self.assertStops(read(SRAM + 1, load=0x8800), "HardFault: unaligned read of 2 bytes")
        self.assertStops([0x4800, 0xE001] + halves(SRAM + 1) + [0x8000],    # strh r0, [r0]
                         "HardFault: unaligned write of 2 bytes at 0x20000001")

    def test_code(self):
        self.assertStops([0xDE00], "HardFault: instruction 0xde00 is undefined")
        self.assertStops([0x20C0, 0x4700], "without the Thumb bit")         # movs r0; bx r0
        self.assertStops([0x4800, 0x4700] + halves(0x10000001), "jump to 0x10000000")

    def test_registers(self):
        self.assertStops(read(0x40010000), "timer 0/1: register 0x40010000 is not modelled")
        self.assertStops(read(0x50000FFC), "register 0x50000ffc is not modelled")
        self.assertStops(read(0x50004008, load=0x7800), "access of the wrong size to GPIO")
        self.assertStops(read(0x40150018), "UART1 is used without its clock")
        self.assertStops(read(0x40040000), "the PWM is used without its clock")
        self.assertStops(write(0x50004048, 0x7FFF) + write(0x50004048, 0xFFFF),
                         "WR pulse before all panel pins are push-pull outputs")

    def test_bits_that_are_not_modelled(self):
        for address, value, bits in (
                (0x50000220, 0x0008C22E, 0x00080000),       # PLL from the internal oscillator
                (0x50000220, 0x0002C22E, 0x00020000),       # PLL bypassed
                (0x5000000C, 0x08000002, 0x00000002),       # reset of USB and GPIO
                (0x50000030, 0x00010001, 0x00010000),       # PA0: function and Schmitt trigger
                (0x50000050, 0x00000800, 0x00000800)):      # external bus on the pins
            self.assertStops(write(address, value),
                             "bits 0x%08x of register 0x%08x are not modelled" % (bits, address))
        self.assertStops(UNLOCK + write(0x50000200, 0x9C), "bits 0x00000080 of register 0x50000200")
        usb_and_adc = write(0x50000208, 1 << 28 | 1 << 27)
        self.assertStops(usb_and_adc + write(0x40060010, 0x7F0), "bits 0x00000020")  # wake-up
        analog = usb_and_adc + write(0x50000030, 3) + write(0x400E0024, 1)
        self.assertStops(analog + write(0x400E0020, 0x801) + write(0x400E0020, 1),
                         "the ADC gets other settings during a conversion")
        # the clock that the CPU runs from is switched off
        self.assertStops(UNLOCK + write(0x50000200, 0x18), "the CPU gets its clock from source 7")

    def test_write_protection(self):
        locked = run(write(CLKSEL0, 0) + STOP)
        self.assertEqual(len(locked.ignored_writes), 1)
        self.assertRegex(locked.error, "0xde00")            # nothing changed, it went on
        # another write between the keys: still locked
        disturbed = UNLOCK[:16] + write(SRAM, 0) + UNLOCK[16:]
        self.assertEqual(len(run(disturbed + write(CLKSEL0, 0) + STOP).ignored_writes), 1)
        # unlocked: the CPU changes to the crystal, which nobody started
        unlocked = run(UNLOCK + write(CLKSEL0, 0) + STOP)
        self.assertEqual(unlocked.ignored_writes, [])
        self.assertRegex(unlocked.error, "the CPU gets its clock from source 0")

    def test_interrupts_while_unlocking(self):
        """One between the keys would void them, so it is noted if it could come."""
        tick = write(0xE000E014, 0xFFFFFF) + write(0xE000E010, 7)       # not before the end
        off, on, target = [0xB672, 0xBF00], [0xB662, 0xBF00], 0x50000208    # cpsid, cpsie
        for code, risky in (
                (UNLOCK, 0), (tick + UNLOCK, 1), (tick + off + UNLOCK, 0),
                (tick + off + UNLOCK + on, 0), (tick + UNLOCK[:8] + off + UNLOCK[8:], 1),
                (tick + off + UNLOCK[:16] + on + UNLOCK[16:], 1),
                (tick + UNLOCK + off + UNLOCK, 0)):
            result = run(code + write(target, 1) + STOP)
            self.assertEqual((len(result.risky_writes), result.ignored_writes), (risky, []))
        # nothing that needs it
        self.assertEqual(run(tick + UNLOCK + write(target, 1 << 17) + STOP).risky_writes, [])

    def test_time_limit(self):
        self.assertStops(FOREVER, "still running after 5 ms", limit_ms=5)

    def test_sram_at_power_on(self):
        first, second = run(STOP).sram, run(STOP, seed=2).sram
        self.assertEqual(len(first), SRAM_END - SRAM)
        self.assertNotEqual(first, second)
        self.assertLess(first.count(0), 100)

    def test_lowest_stack_pointer(self):
        self.assertEqual(run(STOP).stack_low, SRAM_END)
        push_and_pop = run([0xB5FF, 0xBCFF] + STOP)         # r0-r7 and lr
        self.assertEqual(push_and_pop.stack_low, SRAM_END - 36)

    def test_time_without_interrupts(self):
        self.assertEqual(run(STOP).blocked, 0)
        nops = [0xBF00] * 10
        code = [0xB672] + nops + [0xB662] + nops + [0xB672, 0xB662]     # cpsid, cpsie
        self.assertEqual(run(code + STOP).blocked, 11)

    def test_times_on_the_panel_bus(self):
        ports = [0x50004008, 0x50004048, 0x50004088]                    # what they drive
        code = sum((write(port - 8, 0x55555555) for port in ports), [])     # all are outputs
        for register, value in enumerate([0, 0xFFFF, 0x7FFF, 0x40, *ports]):
            code += [0x4800 | register << 8, 0xE001] + halves(value)    # ldr; b over the word
        low, high, wr_low, rs_high, data, wr, select = range(7)

        def store(port, value, cycles):     # and so long until the next one
            return [0x6000 | port << 3 | value] + [0xBF00] * (cycles - 2)

        code += store(select, low, 3) + store(data, low, 5)
        code += store(wr, wr_low, 4) + store(wr, high, 6)               # a command
        code += store(select, rs_high, 5) + store(data, high, 9)
        code += store(wr, wr_low, 3) + store(wr, high, 7) + store(select, high, 2)  # and its data
        result = run(code + STOP)
        self.assertRegex(result.error, "0xde00")
        self.assertEqual(result.violations, [])
        times = result.start_commands
        self.assertEqual((times.low, times.high, times.period), (3, 20, 23))
        self.assertEqual((times.setup, times.hold), (9, 11))
        self.assertEqual((times.select_setup, times.select_hold), (8, 6))


class UnitTest(unittest.TestCase):
    """What the firmware does not need today and the next one may rely on."""

    def test_pending_interrupts(self):
        """An interrupt stays pending when the peripheral drops its request,
        and comes again as long as the peripheral keeps it up."""
        log = [0xC601]                          # stmia r6!, {r0}
        log_pending = [0x6820] + log            # ldr r0, [r4]
        log_calls = [0xC680]                    # stmia r6!, {r7}
        wait = [0x6820, 0x2800, 0xD0FC]         # until an interrupt is pending
        read_byte, clear = [0x682A], [0x6008]   # ldr r2, [r5]; str r0, [r1]
        let_it_in = [0xB662, 0xBF00, 0xB672]    # cpsie i; nop; cpsid i
        handler = [0x3701, 0x2F03, 0xD100, 0x6828, 0x4770]  # reads a byte at the third call

        code = write(0x50000034, 0x30) + write(0x50000208, 1 << 17)         # UART1 on its pins
        code += write(0x4015000C, 3) + write(0x40150024, 0x30000014)        # 8N1, 1 Mbaud
        code += write(0x40150004, 1) + write(0xE000E100, 1 << 13)           # its interrupt
        code += load(4, 0xE000E200) + load(1, 0xE000E280)                   # ISPR, ICPR
        code += load(5, 0x40150000) + load(6, SRAM) + [0x2700, 0xB672]      # calls = 0; cpsid i
        # the byte is gone before the handler may run
        code += wait + log + read_byte + log_pending + let_it_in + log_calls + log_pending
        # the first call leaves the byte where it is
        code += wait + let_it_in + log_calls + log_pending
        # only without a request it can be cleared
        code += wait + clear + log_pending + read_byte + clear + log_pending + let_it_in + log_calls
        # a reset of the UART takes the request back
        code += wait
        code += [0xBF00] * (len(code) % 2)      # write() has to start at a whole word
        code += write(0x5000000C, 1 << 17) + write(0x5000000C, 0) + load(1, 0xE000E280)
        code += [0x6820] + clear + log_pending + STOP
        bytes_one_by_one = [chipsim.Request(b"x", timeout_ms=1)] * 4
        result = run(code + handler, vectors={16 + 13: len(code)}, requests=bytes_one_by_one,
                     model="uart", start_ms=1)
        self.assertRegex(result.error, "0xde00")
        uart1 = 1 << 13
        self.assertEqual(logged(result, 10), [uart1, uart1, 1, 0, 3, 0, uart1, 0, 3, 0])

    def test_adc_status(self):
        log_status = [0x6B20, 0xC601]           # ldr r0, [r4, #48]; stmia r6!, {r0}
        start = [0x6225]                        # str r5, [r4, #32]
        wait = [0x6B20, 0x07C0, 0xD0FC]         # ldr r0, [r4, #48]; lsls r0, r0, #31; beq
        clear, read_result = [0x6327], [0x6860]     # str r7, [r4, #48]; ldr r0, [r4, #4]

        code = write(0x50000030, 2) + write(0x50000208, 1 << 28)            # PA1 is analog
        code += write(0x50000218, 9 << 16) + write(0x400E0024, 2)           # slow, channel 1
        code += load(4, 0x400E0000) + load(5, 0x801) + load(6, SRAM) + [0x2701]
        code += start + log_status + wait + log_status + read_result + log_status
        code += clear + start + wait + clear + start + wait + log_status    # nobody reads these
        code += STOP
        result = run(code)
        self.assertRegex(result.error, "0xde00")
        finished, busy, channel_1, valid, overrun = 1, 1 << 3, 1 << 4, 1 << 9, 1 << 17
        self.assertEqual(logged(result, 4), [
            busy | channel_1, finished | channel_1 | valid, finished | channel_1,
            finished | channel_1 | valid | overrun])

    def test_extra_ticks(self):
        """SysTick comes between reading a register and writing it, or right
        after that, unless the program has turned the interrupts off."""
        # ldr r0, [r4]; stmia r6!, {r7}; str r0, [r4]
        change = [0x6820, 0xC680, 0x6020]
        code = write(0xE000E014, 0xFFFFFF) + write(0xE000E010, 7)       # a tick far away
        code += load(4, GPA_MFP) + load(6, SRAM) + [0x2700]             # calls = 0
        code += change + [0xC680]                                       # stmia r6!, {r7}
        code += [0xB672] + change + [0xC680, 0xB662, 0xBF00, 0xC680] + STOP     # cpsid; cpsie; nop
        handler = [0x3701, 0x4770]                                      # calls += 1; bx lr
        for options, calls in (({}, [0, 0, 0, 0, 0]),
                               ({"tick_after_read": GPA_MFP}, [1, 1, 1, 1, 2]),
                               ({"tick_after_write": GPA_MFP}, [0, 1, 1, 1, 2])):
            result = run(code + handler, vectors={15: len(code)}, **options)
            self.assertEqual(logged(result, 5), calls)

    def test_reset_values(self):
        # what the manual lists for the Low Density parts
        for address, value in (0x5000021C, 0xFF), (0x50000214, 0xFFFFFFFF), (0x50004000, 0xFFFFFFFF):
            result = run(read(address) + load(6, SRAM) + [0xC601] + STOP)
            self.assertEqual(logged(result, 1), [value], hex(address))


GPA_MFP, IPRSTC2, APBCLK, CLKSEL1 = 0x50000030, 0x5000000C, 0x50000208, 0x50000214
PWM_BIT = 1 << 20                       # in IPRSTC2 and APBCLK
PPR, CSR, PCR, CNR, CMR, PDR, CAPENR, POE = (
    0x40040000 + offset for offset in (0, 4, 8, 0xC, 0x10, 0x14, 0x78, 0x7C))


class PwmTest(unittest.TestCase):
    """Channel 0 of the PWM on PA12, by the rules of the chip's manual."""
    ON = [(APBCLK, PWM_BIT), (CLKSEL1, 0xEFFFFFFF)]     # clock from the CPU clock, 22.1184 MHz
    # a tenth of the CPU clock; 100 clocks per period, high for the last 40
    READY = [*ON, (CSR, 4), (PPR, 9), (PCR, 8), (CMR, 39), (CNR, 99), (POE, 1)]
    # the pin comes last, because the output is high until the start
    TONE = [*READY, (PCR, 9), (GPA_MFP, 1 << 12)]
    LOW = (0x50004008, 0xEFFF)          # the level of PA12 while it is a GPIO

    def play(self, *steps, **options):
        """Steps are (register, value) or a number of turns of an empty loop."""
        code = []
        for step in steps:
            if isinstance(step, tuple):
                code += write(*step)
            else:                       # ldr r2; subs r2, #1; bne; nop
                code += load(2, step) + [0x3A01, 0xD1FD]
        return run(code + STOP, **options)

    def assertPlays(self, result, *tones):
        """tones are (periods, clocks of the CPU per period, duty)"""
        self.assertRegex(result.error, "0xde00")
        got = [(tone.ms * tone.hz / 1000, 22118400 / tone.hz, tone.duty) for tone in result.tones]
        np.testing.assert_allclose(np.reshape(got, (-1, 3)), np.reshape(tones, (-1, 3)), rtol=1e-3)

    def test_waveform(self):
        result = self.play(*self.TONE, 1510)            # 6040 cycles
        self.assertPlays(result, (6, 1000, 0.4))
        first, up, down, second = result.buzzer_edges[:4] * 22118.4     # low comes first
        np.testing.assert_allclose([down - up, second - down], [400, 600], atol=8)
        self.assertFalse(result.buzzer_on)
        for divider, by in enumerate((2, 4, 8, 16)):
            tone = [step if step[0] != CSR else (CSR, divider) for step in self.TONE]
            self.assertPlays(self.play(*tone, 510 * by), (2, 1000 * by, 0.4))
        # the reset value of CLKSEL1 is the internal oscillator, here the CPU clock as well
        self.assertPlays(self.play(self.TONE[0], *self.TONE[2:], 510), (2, 1000, 0.4))

    def test_new_values_wait_for_the_next_period(self):
        change = [(CMR, 149), (CNR, 299)]
        result = self.play(*self.TONE, 600, *change, 2500)
        self.assertPlays(result, (3, 1000, 0.4), (3, 3000, 0.5))
        # 0 holds the counter; the third pulse has no end then
        self.assertPlays(self.play(*self.TONE, 600, (CNR, 0), 2500), (2, 1000, 0.4))

    def test_silence(self):
        """No tone, but where the channel does not run its output is high: for a
        buzzer that is a current all the time."""
        def without(register):
            return [step for step in self.TONE if step[0] != register]
        pin = self.TONE[-1]
        silent = {                      # steps and the level of the pin
            "not started": ([*self.READY, pin], True),
            "prescaler 0": (without(PPR), True),
            "mode set after the values": ([*without(PCR), (PCR, 9)], True),
            "mode set twice": ([*self.READY, (PCR, 0), (PCR, 9), pin], True),
            "output off": (without(POE), False),
            "pin is GPIO": (without(GPA_MFP), False),
            "reset": ([*self.TONE, (IPRSTC2, PWM_BIT), (IPRSTC2, 0)], False),
        }
        for name, (steps, level) in silent.items():
            with self.subTest(name):
                result = self.play(self.LOW, *steps, 1500)
                self.assertPlays(result)
                self.assertEqual(result.buzzer_on, level)

    def test_stop_and_start_again(self):
        off = [(GPA_MFP, 0), (PCR, 0)]
        reset = [(IPRSTC2, PWM_BIT), (IPRSTC2, 0)]
        self.assertPlays(self.play(self.LOW, *self.TONE, 510, *off, 3000, *reset, *self.TONE, 760),
                         (2, 1000, 0.4), (3, 1000, 0.4))
        # The pin still belongs to the PWM: it stays high after the stop that the
        # manual recommends, and it may do so after another one.
        for stop in [(CNR, 0), 300, (PCR, 0)], [(PCR, 0)]:
            self.assertTrue(self.play(self.LOW, *self.TONE, 220, *stop, 3000).buzzer_on)

    def test_what_the_manual_does_not_tell(self):
        for message, steps in {
            "one-shot mode is not modelled": [*self.READY, (PCR, 1)],
            "starts again without a reset": [*self.TONE, 100, (PCR, 8), (PCR, 9)],
            "gets its period after the start": [*self.ON, (PPR, 9), (PCR, 9), (CNR, 99)],
            "gets another clock while it is enabled": [*self.TONE, (PPR, 19)],
            "used without its clock": [*self.TONE, (APBCLK, 0), 1500],
            "clock from source 0, which does not run": [*self.READY, (CLKSEL1, 0xCFFFFFFF),
                                                        (PCR, 9)],
            "bits 0x00000004 of register 0x40040008": [*self.ON, (PCR, 4)],
            "bits 0x00000001 of register 0x40040078": [*self.ON, (CAPENR, 1)],
            "register 0x40040014 is not modelled": [*self.ON, (PDR, 1)],
        }.items():
            with self.subTest(message):
                self.assertRegex(self.play(*steps).error, message)


class RestartTest(unittest.TestCase):
    """The watchdog, resets and what comes after a HardFault."""
    WATCHDOG_CLOCK = UNLOCK + write(0x50000208, 1)
    # 2^4 clocks to the time-out, which is 1.6 ms, then 1024 to the reset
    START, WITH_INTERRUPT = 0x82, 0xC2
    LOG = [0xC601, 0xBF00]                      # stmia r6!, {r0}

    @staticmethod
    def stop_after(bit):
        """For the start of a program: it stops there when it runs again."""
        return read(RSTSRC) + [31 - bit << 6, 0xD500] + STOP + [0xBF00]     # lsls r0; bpl

    @staticmethod
    def wait(ms):
        return load(3, int(ms * 22118.4 / 4)) + [0x3B01, 0xD1FD]    # subs r3, #1; bne

    def assertResets(self, result, *resets):
        self.assertEqual([tuple(reset[1:]) for reset in result.resets], list(resets))

    def test_watchdog_reset(self):
        code = self.stop_after(RESET_BY_WATCHDOG) + self.WATCHDOG_CLOCK + write(SRAM, 0x1234)
        code += write(WTCR, self.START) + FOREVER
        result = run(code)
        self.assertRegex(result.error, "0xde00")
        self.assertResets(result, ("watchdog", "APROM", True))
        self.assertAlmostEqual(result.resets[0].ms, 104, delta=0.1)
        self.assertAlmostEqual(result.ms, 104 + 6.3, delta=0.1)     # it lasts 63 clocks
        self.assertEqual(logged(result, 1), [0x1234])               # the SRAM keeps its content
        self.assertFalse(result.watchdog_on)
        # CONFIG0.CBS = 0: the bootloader comes first, that is the end of the run
        result = run(code, slow_clock=20000, cbs=0)
        self.assertIsNone(result.error)
        self.assertResets(result, ("watchdog", "LDROM", True))
        self.assertAlmostEqual(result.resets[0].ms, 52, delta=0.1)
        # an oscillator that never starts
        self.assertRegex(run(code, slow_clock=0).error, "the watchdog gets its clock from source")

    def test_watchdog_register(self):
        lock, wait = write(0x50000100, 0), self.wait(50)
        feed, off = write(WTCR, self.START | 1), write(WTCR, 0)
        start = self.stop_after(RESET_BY_WATCHDOG) + self.WATCHDOG_CLOCK + write(WTCR, self.START)
        for code, ms, ignored in ((feed, 154, 0), (off, None, 0),
                                  (lock + feed, 104, 1), (lock + off, 104, 1)):
            result = run(start + wait + code + FOREVER, limit_ms=300)
            self.assertEqual([round(reset.ms) for reset in result.resets], [ms] if ms else [])
            self.assertEqual(len(result.ignored_writes), ignored)
        locked = run(self.WATCHDOG_CLOCK + lock + write(WTCR, self.START) + FOREVER, limit_ms=300)
        self.assertEqual((locked.resets, len(locked.ignored_writes)), ([], 1))
        for value in 0x80, 0x80000082, 0x92:    # without its reset, for debuggers, wake-up
            self.assertRegex(run(self.WATCHDOG_CLOCK + write(WTCR, value) + STOP).error,
                             "only modelled with its reset|not modelled")

    def test_watchdog_flags(self):
        log_control = read(WTCR) + self.LOG
        time_out = self.wait(5) + log_control
        code = load(6, SRAM) + self.WATCHDOG_CLOCK + log_control
        code += write(WTCR, self.START) + time_out + write(WTCR, 0)
        code += write(WTCR, self.WITH_INTERRUPT) + time_out
        code += write(WTCR, self.WITH_INTERRUPT | 8) + log_control
        # only the reset by the watchdog itself leaves its flag, a 1 clears it
        again = load(6, SRAM + 16) + self.WATCHDOG_CLOCK + log_control
        again += write(WTCR, 4) + log_control + STOP
        jump = [0xD500, 0xE000 | len(code) + len(FOREVER) & 0x7FF]      # bpl over b
        begin = read(RSTSRC) + [31 - RESET_BY_WATCHDOG << 6, 0xBF00] + jump
        code += FOREVER
        result = run(begin + code + [0xBF00] * (len(code) % 2) + again)
        self.assertRegex(result.error, "0xde00")
        self.assertEqual(logged(result, 6), [0x700, 0x82, 0xCA, 0xC2, 0x704, 0])

    def test_interrupt_as_nmi(self):
        """It gets through where the interrupt does not."""
        select, enable = write(0x50000380, 1), write(0xE000E100, 1 << 1)
        start = [0xB672, 0xBF00] + self.WATCHDOG_CLOCK                  # cpsid i
        start += write(WTCR, self.WITH_INTERRUPT)
        nmi, irq = write(SRAM, 2) + STOP + [0xBF00], write(SRAM, 17) + STOP
        for code, options, handler in (
                (select + FOREVER, {}, 2), (select + enable + FOREVER, {}, 2),
                (enable + [0xB662] + FOREVER, {}, 17),                  # cpsie i
                (select + enable + [0xB662] + FOREVER, {"nmi": 0}, 17),
                (select + [0xBF00] + STOP, {"hard_fault": 1}, 2)):      # out of a lock-up
            code = start + code
            code += [0xBF00] * (len(code) % 2)
            result = run(code + nmi + irq, limit_ms=50, **options,
                         vectors={2: len(code), 17: len(code) + len(nmi)})
            self.assertEqual(logged(result, 1), [handler])
            self.assertEqual(result.resets, [])
        for code, options in (enable, {}), (select + enable, {"nmi": 0}):
            result = run(self.stop_after(RESET_BY_WATCHDOG) + start + code + FOREVER, **options)
            self.assertResets(result, ("watchdog", "APROM", True))

    def test_enable_bit_of_the_nmi(self):
        """The manual does not have it, a header for the chip family does."""
        lock = write(0x50000100, 0)
        for nmi, value, locked, handler, reads in (
                (1, 0x101, False, 2, 1), (2, 0x101, False, 2, 0x101),
                (2, 1, False, 17, 1), (2, 0x101, True, 17, 1), (0, 0x101, False, 17, 1)):
            code = self.WATCHDOG_CLOCK + write(WTCR, self.WITH_INTERRUPT) + load(6, SRAM)
            code += (lock if locked else []) + write(0x50000380, value)
            code += read(0x50000380) + self.LOG + write(0xE000E100, 1 << 1) + FOREVER
            code += [0xBF00] * (len(code) % 2)
            handlers = [write(SRAM + 4, number) + STOP + [0xBF00] for number in (2, 17)]
            result = run(code + sum(handlers, []), limit_ms=50, nmi=nmi,
                         vectors={2: len(code), 17: len(code) + len(handlers[0])})
            with self.subTest(nmi=nmi, value=value, locked=locked):
                self.assertEqual(logged(result, 2), [reads, handler])
                self.assertEqual(len(result.ignored_writes), 1 if locked else 0)

    def test_hard_fault(self):
        start = self.stop_after(RESET_BY_WATCHDOG) + load(6, SRAM) + self.WATCHDOG_CLOCK
        start += write(WTCR, self.START)
        fault = CODE + 2 * len(start)
        handler = [0x9806] + self.LOG[:1]       # ldr r0, [sp, #24]: where it happened
        vectors = {3: len(start) + 2}
        code = start + STOP + [0xBF00] + handler
        self.assertRegex(run(code + FOREVER, vectors=vectors).error, "HardFault")
        result = run(code + FOREVER, vectors=vectors, hard_fault=1, limit_ms=50)
        self.assertRegex(result.error, "still running")
        self.assertEqual(len(result.faults), 1)
        self.assertEqual(logged(result, 1), [fault])
        # another one in the handler: locked up until the watchdog helps
        result = run(code + STOP, vectors=vectors, hard_fault=1, limit_ms=300)
        self.assertResets(result, ("watchdog", "APROM", True))
        self.assertAlmostEqual(result.resets[0].ms, 104, delta=0.1)
        self.assertEqual(len(result.faults), 2 + 2)     # and those that end the program

    def test_reset_by_the_firmware(self):
        code = self.stop_after(RESET_BY_FIRMWARE) + write(SRAM, 0x1234) + write(RSTSRC, 1)
        result = run(code + write(0xE000ED0C, 0x05FA0004) + FOREVER)
        self.assertRegex(result.error, "0xde00")
        self.assertResets(result, ("firmware", "APROM", False))
        self.assertEqual(logged(result, 1), [0x1234])
        # who it was adds up until the firmware clears it
        log = load(6, SRAM) + read(RSTSRC) + self.LOG
        self.assertEqual(logged(run(log + STOP), 1), [1])
        self.assertEqual(logged(run(log + write(RSTSRC, 1) + read(RSTSRC) + self.LOG + STOP), 2),
                         [1, 0])


# ---- arithmetic: an independent description in Python integers ----

MASK = 0xFFFFFFFF


def signed(value, bits=32):
    value &= (1 << bits) - 1
    return value - (1 << bits) if value >> (bits - 1) else value


def add(a, b, carry=0):
    total = a + b + carry
    return total & MASK, total > MASK, signed(a) + signed(b) + carry != signed(total)


def subtract(a, b, borrow=0):
    return ((a - b - borrow) & MASK, a >= b + borrow,
            signed(a) - signed(b) - borrow != signed(a - b - borrow))


def shift_left(a, n):
    return (a << n & MASK, a << n >> 32 & 1) if n else (a, None)


def shift_right(a, n):
    return (a >> n & MASK, a >> (n - 1) & 1) if n else (a & MASK, None)


def rotate(a, n):
    result = (a >> n % 32 | a << (32 - n % 32)) & MASK
    return (result, result >> 31) if n else (a, None)


def swapped(value, size):
    return int.from_bytes(value.to_bytes(size, "little"), "big")


# name: (instruction, function of r0, r1 and the carry flag). It returns the new
# r0, then the new carry and overflow flag; missing or None: unchanged.
# N and Z follow the result.
SETS_FLAGS = {
    "adds r0, r0, r1": (0x1840, lambda a, b, c: add(a, b)),
    "subs r0, r0, r1": (0x1A40, lambda a, b, c: subtract(a, b)),
    "adds r0, #200": (0x30C8, lambda a, b, c: add(a, 200)),
    "subs r0, #200": (0x38C8, lambda a, b, c: subtract(a, 200)),
    "adcs r0, r1": (0x4148, lambda a, b, c: add(a, b, c)),
    "sbcs r0, r1": (0x4188, lambda a, b, c: subtract(a, b, 1 - c)),
    "negs r0, r1": (0x4248, lambda a, b, c: subtract(0, b)),
    "muls r0, r1": (0x4348, lambda a, b, c: (a * b & MASK,)),
    "ands r0, r1": (0x4008, lambda a, b, c: (a & b,)),
    "orrs r0, r1": (0x4308, lambda a, b, c: (a | b,)),
    "eors r0, r1": (0x4048, lambda a, b, c: (a ^ b,)),
    "bics r0, r1": (0x4388, lambda a, b, c: (a & ~b,)),
    "mvns r0, r1": (0x43C8, lambda a, b, c: (~b & MASK,)),
    "movs r0, #0": (0x2000, lambda a, b, c: (0,)),
    "lsls r0, r1": (0x4088, lambda a, b, c: shift_left(a, b & 255)),
    "lsrs r0, r1": (0x40C8, lambda a, b, c: shift_right(a, b & 255)),
    "asrs r0, r1": (0x4108, lambda a, b, c: shift_right(signed(a), b & 255)),
    "rors r0, r1": (0x41C8, lambda a, b, c: rotate(a, b & 255)),
    "lsls r0, r1, #7": (0x01C8, lambda a, b, c: shift_left(b, 7)),
    "lsrs r0, r1, #32": (0x0808, lambda a, b, c: shift_right(b, 32)),
    "asrs r0, r1, #32": (0x1008, lambda a, b, c: shift_right(signed(b), 32)),
}
COMPARES = {
    "cmp r0, r1": (0x4288, lambda a, b, c: subtract(a, b)),
    "cmp r0, #200": (0x28C8, lambda a, b, c: subtract(a, 200)),
    "cmn r0, r1": (0x42C8, lambda a, b, c: add(a, b)),
    "tst r0, r1": (0x4208, lambda a, b, c: (a & b,)),
}
KEEPS_FLAGS = {
    "add r0, r1": (0x4408, lambda a, b: a + b),
    "mov r0, r1": (0x4608, lambda a, b: b),
    "sxth r0, r1": (0xB208, lambda a, b: signed(b, 16)),
    "sxtb r0, r1": (0xB248, lambda a, b: signed(b, 8)),
    "uxth r0, r1": (0xB288, lambda a, b: b & 0xFFFF),
    "uxtb r0, r1": (0xB2C8, lambda a, b: b & 0xFF),
    "rev r0, r1": (0xBA08, lambda a, b: swapped(b, 4)),
    "rev16 r0, r1": (0xBA48, lambda a, b: swapped(b >> 16, 2) << 16 | swapped(b & 0xFFFF, 2)),
    "revsh r0, r1": (0xBAC8, lambda a, b: signed(swapped(b & 0xFFFF, 2), 16)),
}
CONDITIONS = {                      # b.. over the next instruction, movs r0, #0
    "beq": lambda n, z, c, v: z, "bne": lambda n, z, c, v: not z,
    "bcs": lambda n, z, c, v: c, "bcc": lambda n, z, c, v: not c,
    "bmi": lambda n, z, c, v: n, "bpl": lambda n, z, c, v: not n,
    "bvs": lambda n, z, c, v: v, "bvc": lambda n, z, c, v: not v,
    "bhi": lambda n, z, c, v: c and not z, "bls": lambda n, z, c, v: not c or z,
    "bge": lambda n, z, c, v: n == v, "blt": lambda n, z, c, v: n != v,
    "bgt": lambda n, z, c, v: not z and n == v, "ble": lambda n, z, c, v: z or n != v,
}


def flags_of(result, carry, overflow):
    return result >> 31 << 31 | (result == 0) << 30 | bool(carry) << 29 | bool(overflow) << 28


def with_new_flags(function, a, b, flags):
    carry, overflow = flags >> 29 & 1, flags >> 28 & 1
    result, *new = function(a, b, carry)
    new += [None] * (2 - len(new))
    return result, flags_of(result, carry if new[0] is None else new[0],
                            overflow if new[1] is None else new[1])


def arithmetic_cases():
    """(name, code, r0, r1, flags before, expected r0, expected flags)"""
    values = [0, 1, 31, 32, 33, 0x7FFFFFFF, 0x80000000, 0xFFFFFFFF]
    random = np.random.RandomState(5)
    for name, (code, function) in {**SETS_FLAGS, **COMPARES, **KEEPS_FLAGS}.items():
        operands = random.randint(0, 1 << 32, (16, 2), np.uint64).tolist()
        operands += list(itertools.product(values, values))
        for a, b in operands:
            flags = int(random.randint(16)) << 28
            if flags >> 30 == 3:            # negative and zero at the same time
                flags ^= 1 << 31
            if name in KEEPS_FLAGS:
                expected = function(a, b) & MASK, flags
            else:
                expected = with_new_flags(function, a, b, flags)
            if name in COMPARES:
                expected = a, expected[1]
            yield (name, [code], a, b, flags) + expected
    for number, (name, holds) in enumerate(CONDITIONS.items()):
        for bits in range(12):
            flags = bits << 28
            taken = holds(*(bool(flags >> bit & 1) for bit in (31, 30, 29, 28)))
            after = flags if taken else with_new_flags(lambda a, b, c: (0,), 0, 0, flags)[1]
            yield (name, [0xD000 | number << 8, 0x2000], 7, 0, flags, 7 if taken else 0, after)


ISPCON, ISPADR, ISPDAT, ISPCMD, ISPTRG = range(0x5000C000, 0x5000C014, 4)
READ, PROGRAM, ERASE = 0x00, 0x21, 0x22
ISPEN, BS, ISPFF = 1, 2, 0x40                   # bits of ISPCON
FLASH_CLOCK = write(0x50000204, 5)
RESET = write(0xE000ED0C, 0x05FA0004)
ISB, DSB = [0xF3BF, 0x8F6F], [0xF3BF, 0x8F4F]


def flash(command, address, data=0, barrier=ISB):
    trigger = [0x4802, 0x4903, 0x6001] + barrier + [0xE003]     # like write()
    return (write(ISPADR, address) + write(ISPDAT, data) + write(ISPCMD, command)
            + trigger + halves(ISPTRG) + halves(1))


class FlashTest(unittest.TestCase):
    """The flash controller, for a program in the LDROM and for one in the APROM."""
    START = UNLOCK + FLASH_CLOCK + write(ISPCON, ISPEN)
    LOG = [0xC601, 0xBF00]                      # stmia r6!, {r0}
    FIRMWARE = image(FOREVER) + bytes(1024)

    def boot(self, code, **options):
        return chipsim.run(self.FIRMWARE, (), timing="no waits", cbs=0,
                           bootloader=image(code), **options)

    def test_operations(self):
        code = load(6, SRAM) + self.START + flash(ERASE, 0x200)
        code += flash(PROGRAM, 0x204, 0xFFFF1234) + flash(PROGRAM, 0x204, 0x5678FFFF)
        for address in 0x200, 0x204, 0x400, 0x00100004:
            code += flash(READ, address) + read(ISPDAT) + self.LOG
        result = self.boot(code + read(ISPCON) + self.LOG + STOP, erase_ms=30, write_us=100)
        self.assertRegex(result.error, "0xde00")
        # erased; a word written twice has the zeros of both; CODE is where the bootloader starts
        self.assertEqual(logged(result, 5), [0xFFFFFFFF, 0x56781234, 0, CODE | 1, ISPEN])
        page = b"\xff" * 4 + struct.pack("<I", 0x56781234) + b"\xff" * 504
        whole = self.FIRMWARE[:0x200] + page + self.FIRMWARE[0x400:]
        self.assertEqual(result.aprom, whole.ljust(0x8000, b"\xff"))
        erase, *writes = result.flash_changes
        self.assertEqual([change[1:] for change in result.flash_changes],
                         [("erase", 0x200), ("write", 0x204), ("write", 0x204)])
        self.assertAlmostEqual(writes[0].ms - erase.ms, 30, delta=0.01)
        self.assertAlmostEqual(writes[1].ms - writes[0].ms, 0.1, delta=0.01)

    def test_bad_word(self):
        """One bit of it does not become 0."""
        code = self.START + flash(ERASE, 0x200)
        for address in 0x200, 0x204, 0x208:
            code += flash(PROGRAM, address, 0x20000FF3)
        result = self.boot(code + STOP, bad_word=0x204)
        self.assertRegex(result.error, "0xde00")
        self.assertEqual(struct.unpack_from("<3I", result.aprom, 0x200),
                         (0x20000FF3, 0x20000FF7, 0x20000FF3))

    def test_forbidden(self):
        """The chip refuses these and says so in ISPFF."""
        for name, operation in {"itself": flash(ERASE, 0x00100000),
                                "itself, a word": flash(PROGRAM, 0x00100000),
                                "no flash": flash(READ, 0x8000)}.items():
            with self.subTest(name):
                clear = read(ISPCON) + self.LOG + write(ISPCON, ISPEN | ISPFF)
                log = clear + read(ISPCON) + self.LOG + STOP
                result = self.boot(load(6, SRAM) + self.START + operation + log)
                self.assertEqual(logged(result, 2), [ISPEN | ISPFF, ISPEN])
                self.assertEqual(result.flash_changes, [])
        # the firmware may read, but not change itself
        code = load(6, SRAM) + self.START + flash(READ, 4) + read(ISPDAT) + self.LOG
        result = run(code + flash(ERASE, 0x200) + read(ISPCON) + self.LOG + STOP)
        self.assertEqual(logged(result, 2), [CODE | 1, ISPEN | ISPFF])
        self.assertEqual(result.flash_changes, [])

    def test_strictness(self):
        lock = write(0x50000100, 0)
        for code, message in (
                (UNLOCK + write(0x50000204, 1) + write(ISPCON, ISPEN), "used without its clock"),
                (UNLOCK + FLASH_CLOCK + flash(ERASE, 0), "started without ISPEN"),
                (self.START + flash(ERASE, 0, 0, [0xBF00, 0xBF00]), "without an ISB"),
                (self.START + flash(ERASE, 0, 0, DSB), "without an ISB"),
                (self.START + flash(ERASE, 0x100), "address 0x00000100 is not aligned"),
                (self.START + flash(PROGRAM, 2), "address 0x00000002 is not aligned"),
                (self.START + flash(0x0B, 0), "command 0x0000000b is not modelled"),
                (self.START + flash(READ, 0x00300000), "CONFIG are not modelled"),
                (self.START + write(ISPCON, 0x21), "bits 0x00000020 of register 0x5000c000"),
                (self.START + lock + flash(ERASE, 0) + STOP, "0xde00")):
            result = self.boot(code)
            self.assertRegex(result.error, message)
            self.assertEqual(result.flash_changes, [])
        self.assertEqual(result.ignored_writes[0][:10], "0x5000c010")

    def test_what_starts(self):
        """After power-on and after a reset by the watchdog CONFIG0.CBS decides,
        after a reset by a program its bit BS."""
        def program(select, stop):
            """Selects what starts next, resets the chip, stops the second time."""
            return (load(1, SRAM_END - 4) + [0x6808, 0xBF00] + load(2, 0x600D + stop)   # ldr r0
                    + [0x4290, 0xD101] + STOP + [0xBF00]        # cmp r0, r2; bne
                    + [0x600A, 0xBF00] + self.START             # str r2, [r1]
                    + write(ISPCON, ISPEN | select) + RESET + FOREVER)

        both = image(program(BS, 1)), image(program(0, 2))      # firmware, bootloader
        for cbs, places in (0, ["APROM", "LDROM", "APROM"]), (1, ["LDROM", "APROM", "LDROM"]):
            result = chipsim.run(both[0], (), timing="no waits", bootloader=both[1], cbs=cbs,
                                 limit_ms=1)
            self.assertEqual([reset.to for reset in result.resets][:3], places)
            self.assertEqual({reset.by for reset in result.resets}, {"firmware"})
        dog = UNLOCK + write(0x50000208, 1) + write(WTCR, 0x82) + FOREVER
        stop = read(RSTSRC) + STOP
        for cbs, firmware, bootloader in (0, FOREVER, dog), (1, dog, FOREVER):
            result = chipsim.run(image(firmware), (), bootloader=image(bootloader), cbs=cbs,
                                 limit_ms=110)
            self.assertEqual([tuple(reset[1:]) for reset in result.resets],
                             [("watchdog", "LDROM" if cbs == 0 else "APROM", True)])
        # the one that does not start is only data
        self.assertRegex(chipsim.run(image(stop), (), bootloader=image(FOREVER)).error, "0xde00")

    def test_power_cut(self):
        """It leaves the page or the word that was being changed half done."""
        for code, begin, size, micros in (
                (flash(ERASE, 0x200), 0x200, 512, 20000), (flash(PROGRAM, 0x300, 0), 0x300, 4, 40)):
            for part in 0, 0.5, 1.5:
                erase_first = flash(ERASE, 0x200) if size == 4 else []
                bootloader = image(self.START + erase_first + code + FOREVER)
                with live.Display(self.FIRMWARE, bootloader, timing="no waits", cbs=0) as display:
                    display.power(True)
                    display.sleep(0.1)
                    when = display.state().flash_changes[-1].ms / 1000
                with live.Display(self.FIRMWARE, bootloader, timing="no waits", cbs=0) as display:
                    display.power(True)
                    display.power(False, after=when + micros * 1e-6 * part - 1e-7 * (part == 0))
                    display.sleep(0.1)
                    aprom = display.state().aprom
                changed = np.frombuffer(aprom[begin:begin + size], np.uint8)
                ones = np.unpackbits(changed).mean()
                expected = part if size == 512 else 1 - part
                self.assertAlmostEqual(ones, min(max(expected, 0), 1), delta=0.2 if part == 0.5 else 0)
                self.assertEqual(aprom[:0x200], self.FIRMWARE[:0x200])
                self.assertEqual(aprom[0x400:len(self.FIRMWARE)], self.FIRMWARE[0x400:])


class ArithmeticTest(unittest.TestCase):
    CASES_PER_RUN = 500             # 8 bytes of SRAM each

    def check(self, cases):
        # r7 reads r0, r1 and the flags of each case from a table in the flash,
        # r6 writes r0 and the flags into the SRAM
        code, table = [], b""
        for _, instruction, a, b, flags, _, _ in cases:
            code += [0xCF07, 0xF382, 0x8800] + instruction + [0xF3EF, 0x8200, 0xC605]
            table += struct.pack("<3I", a, b, flags)
        code += STOP + [0] * (len(code) % 2 ^ 1)
        start = [0x4F00, 0xE001] + halves(CODE + 2 * (8 + len(code)))   # r7 = the table
        start += [0x2620, 0x0636, 0xBF00, 0xBF00]                       # r6 = 0x20 << 24
        result = run(start + code, table)
        self.assertRegex(result.error, "0xde00")
        found = np.frombuffer(result.sram, "<u4")[:2 * len(cases)].reshape(-1, 2).tolist()
        for case, got in zip(cases, found, strict=True):
            name, _, a, b, flags = case[:5]
            self.assertEqual(["%08x" % v for v in got], ["%08x" % v for v in case[5:]],
                             "%s with r0 = %08x, r1 = %08x, flags = %08x" % (name, a, b, flags))

    def test_all_instructions(self):
        cases = list(arithmetic_cases())
        self.assertGreater(len(cases), 2500)
        for first in range(0, len(cases), self.CASES_PER_RUN):
            self.check(cases[first:first + self.CASES_PER_RUN])

    def test_cycles(self):
        # r0 = 125 * 8, then 1000 turns of subs, nop, bne: 1 + 1 + 3 cycles.
        # They lie in two words of the flash, the first one after a jump.
        loop = [0x207D, 0x00C0, 0x3801, 0xBF00, 0xD1FC] + STOP
        for timing, cycles in ("no waits", 5000), ("calibrated", 7000), ("pessimistic", 8000):
            with self.subTest(timing=timing):
                self.assertAlmostEqual(run(loop, timing=timing).ms * 22118.4, cycles, delta=15)

    def test_fill_as_measured(self):
        """The loop of FILL in firmware 0.3 to 0.4.0, which took 41 to 42 ms
        for the whole screen on the display (without the way there and back)."""
        code = [0x4A01, 0xBF00, 0xBF00, 0xE001] + halves(0x50004088)    # r2 = port C
        code += [0x247D, 0x00E4, 0x2300, 0x2500]                        # 1000 pixels
        code += [0x3C01, 0x6013, 0x6015, 0x2C00, 0xD1FA]    # subs, str, str, cmp, bne
        cycles = run(code + STOP, timing="calibrated").ms * 22118.4 / 1000
        self.assertGreater(480 * 320 * cycles / 48000, 41)
        self.assertLess(480 * 320 * cycles / 48000, 42)


class FramesTest(unittest.TestCase):
    def test_unknown_encoding(self):
        with self.assertRaisesRegex(ValueError, "'PAL'"):
            chipsim.bridge_frames([], "PAL")


if __name__ == "__main__":
    unittest.main()
