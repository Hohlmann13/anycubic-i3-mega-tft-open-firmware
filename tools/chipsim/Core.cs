/* The units inside the Cortex-M0: SysTick, interrupt controller (NVIC) and
 * system control.
 *
 * This file may be distributed under the terms of the GNU GPLv3 license.
 */
using System;

namespace ChipSim
{

class CoreUnit : Unit
{
    public const int Nmi = 2, Fault = 3;
    const int SysTick = 15, FirstIrq = 16;
    const int MainProgram = 4;              // a priority below the four real ones

    readonly Timer tick;
    bool tickEnabled, tickInterrupt, tickFlag, tickPending;
    uint reload;

    uint lines;                 // what the peripherals request right now
    uint pending;               // interrupts that wait for their handler (ISPR)
    uint enabled;
    bool nmiPending;
    readonly int[] priority = new int[FirstIrq + 32];   // by exception number, 0 = first

    public CoreUnit(Chip chip) : base(chip, "the core", 0xE000E000)
    {
        tick = chip.NewTimer(Tick, true);
    }

    public override void Reset()
    {
        tick.Due = Timer.Off;
        tickEnabled = tickInterrupt = tickFlag = tickPending = false;
        reload = 0;
        lines = pending = enabled = 0;
        nmiPending = false;
        Array.Clear(priority, 0, priority.Length);
        priority[Nmi] = -2;
        priority[Fault] = -1;
    }

    /* ---- interrupts ---- */

    /* A peripheral raises or drops its request. Raising it makes the interrupt
     * pending, and dropping it again does not take that back: the handler then
     * runs although there is nothing left to do. */
    public void SetLine(int irq, bool active)
    {
        uint bit = 1u << irq;
        if (!active)
            lines &= ~bit;
        else if ((lines & bit) == 0) {
            lines |= bit;
            pending |= bit;
            Chip.Cpu.CheckInterrupts = true;
            CheckNmi();
        }
    }

    /* One of the peripheral interrupts is the NMI as well (NMI_SEL), whether it
     * is enabled or not. */
    public void CheckNmi()
    {
        if ((lines & Chip.Sys.NmiSources) != 0)
            nmiPending = Chip.Cpu.CheckInterrupts = true;
    }

    /* The exception that may interrupt the running one (0 = the main program),
     * or 0. Among equal priorities the lower number wins; an exception never
     * interrupts another one of the same priority. PRIMASK holds back
     * everything but the NMI. */
    public int Next(int running, bool masked)
    {
        if (nmiPending && running != Nmi)
            return Nmi;
        return masked ? 0 : First(running, tickPending, pending & enabled);
    }

    /* Could an interrupt come right now? The NMI does not count: here it only
     * comes to restart the chip. */
    public bool MayInterrupt(int running, bool masked)
    {
        return !masked && First(running, tickEnabled && tickInterrupt, enabled) != 0;
    }

    int First(int running, bool tickWaiting, uint waiting)
    {
        int next = 0, best = running == 0 ? MainProgram : priority[running];
        if (tickWaiting && priority[SysTick] < best) {
            next = SysTick;
            best = priority[SysTick];
        }
        for (int number = FirstIrq; waiting != 0; number++, waiting >>= 1)
            if ((waiting & 1) != 0 && priority[number] < best) {
                next = number;
                best = priority[number];
            }
        return next;
    }

    /* The CPU enters the handler. */
    public void Acknowledge(int number)
    {
        if (number == Nmi)
            nmiPending = false;
        else if (number == SysTick)
            tickPending = false;
        else if (number >= FirstIrq)
            pending &= ~(1u << number - FirstIrq);
    }

    /* The CPU leaves the handler. If the peripheral still requests it, it runs
     * once more. */
    public void Finished(int number)
    {
        if (number >= FirstIrq)
            pending |= lines & 1u << number - FirstIrq;
    }

    /* ---- SysTick ---- */

    void Tick(long due)
    {
        if (reload != 0)
            Chip.Start(tick, due + reload + 1);
        tickFlag = true;
        ForceTick();
    }

    /* The interrupt as it comes when the counter reaches zero. */
    public void ForceTick()
    {
        if (tickInterrupt) {
            tickPending = true;
            Chip.Cpu.CheckInterrupts = true;
        }
    }

    void SetControl(uint value)
    {
        if ((value & 4) == 0 && (value & 1) != 0)
            throw new ModelError("SysTick with the external clock is not modelled");
        tickInterrupt = (value & 2) != 0;
        bool enable = (value & 1) != 0;
        if (enable && !tickEnabled)         // the counter was cleared before: reload first
            Chip.Start(tick, Chip.Now + reload + 1);
        else if (!enable)
            tick.Due = Timer.Off;
        tickEnabled = enable;
    }

    uint Counter()
    {
        return tick.Due == Timer.Off ? 0 : (uint)Math.Max(0, tick.Due - Chip.Now - 1);
    }

    /* ---- registers ---- */

    public override uint Read(uint offset)
    {
        switch (offset) {
        case 0x010: {
            uint value = (tickEnabled ? 1u : 0) | (tickInterrupt ? 2u : 0) | 4
                         | (tickFlag ? 1u << 16 : 0);
            tickFlag = false;
            return value;
        }
        case 0x014: return reload;
        case 0x018: return Counter();
        case 0x100:
        case 0x180: return enabled;
        case 0x200:
        case 0x280: return pending;
        case 0xD00: return 0x410CC200;      // Cortex-M0 r0p0
        case 0xD0C: return 0xFA050000;
        case 0xD1C: return Priorities(8);
        case 0xD20: return Priorities(12);
        }
        if (offset >= 0x400 && offset < 0x420)
            return Priorities(FirstIrq + (int)(offset - 0x400));
        throw Unknown(offset);
    }

    public override void Write(uint offset, uint value)
    {
        switch (offset) {
        case 0x010: SetControl(value); return;
        case 0x014: reload = value & 0xFFFFFF; return;
        case 0x018:                         // any write clears the counter
            tickFlag = false;
            if (tickEnabled)
                Chip.Start(tick, Chip.Now + reload + 1);
            return;
        case 0x100: enabled |= value; break;
        case 0x180: enabled &= ~value; break;
        case 0x200: pending |= value; break;
        case 0x280: pending &= ~value | lines; break;    // not while it is requested
        case 0xD0C:
            if (value >> 16 != 0x05FA)
                throw new ModelError("AIRCR written without its key");
            if ((value & 4) != 0)
                Chip.SystemReset(false);
            return;
        case 0xD1C: SetPriorities(8, value); break;
        case 0xD20: SetPriorities(12, value); break;
        default:
            if (offset < 0x400 || offset >= 0x420)
                throw Unknown(offset);
            SetPriorities(FirstIrq + (int)(offset - 0x400), value);
            break;
        }
        Chip.Cpu.CheckInterrupts = true;
    }

    /* Four exceptions share a register; two bits each, at the top of the byte. */
    uint Priorities(int first)
    {
        uint value = 0;
        for (int i = 0; i < 4; i++)
            value |= (uint)priority[first + i] << 8 * i + 6;
        return value;
    }

    void SetPriorities(int first, uint value)
    {
        for (int i = 0; i < 4; i++)
            priority[first + i] = (int)(value >> 8 * i + 6 & 3);
    }
}

}
