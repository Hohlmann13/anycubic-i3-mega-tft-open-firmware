/* The peripherals of the chip that the firmware uses, except USB.
 *
 * This file may be distributed under the terms of the GNU GPLv3 license.
 */
using System;
using System.Collections.Generic;

namespace ChipSim
{

/* A block of 32 bit registers. A register this model does not know ends the
 * run: better an error than a value the chip would never deliver. */
abstract class Unit
{
    public readonly uint Base;
    protected readonly string Name;
    protected readonly Chip Chip;

    protected Unit(Chip chip, string name, uint address)
    {
        Chip = chip;
        Name = name;
        Base = address;
    }

    public abstract void Reset();
    public abstract uint Read(uint offset);
    public abstract void Write(uint offset, uint value);

    public virtual uint ReadByte(uint offset)
    {
        throw WrongSize(offset);
    }

    public virtual void WriteByte(uint offset, uint value)
    {
        throw WrongSize(offset);
    }

    /* Throws when the unit cannot answer, for example without a clock. */
    public virtual void CheckRunning() { }

    public ModelError WrongSize(uint offset)
    {
        return new ModelError("access of the wrong size to " + Name + " at "
                              + Chip.Hex(Base + offset));
    }

    protected ModelError Unknown(uint offset)
    {
        return new ModelError(Name + ": register " + Chip.Hex(Base + offset) + " is not modelled");
    }

    /* For bits that would change something on the chip, but not in the model. */
    protected void Refuse(uint offset, uint bits)
    {
        if (bits != 0)
            throw new ModelError(Name + ": bits " + Chip.Hex(bits) + " of register "
                                 + Chip.Hex(Base + offset) + " are not modelled");
    }
}

/* Real hardware, but nothing of it is modelled yet. */
class MissingUnit : Unit
{
    public MissingUnit(Chip chip, string name, uint address) : base(chip, name, address) { }

    public override void Reset() { }

    public override uint Read(uint offset)
    {
        throw Unknown(offset);
    }

    public override void Write(uint offset, uint value)
    {
        throw Unknown(offset);
    }
}

/* A unit that needs a clock from APBCLK and can be held in reset by IPRSTC2.
 * On the APB both have the same bit number. */
abstract class Peripheral : Unit
{
    public readonly int Bit;

    protected Peripheral(Chip chip, string name, uint address, int bit) : base(chip, name, address)
    {
        Bit = bit;
    }

    public bool Running
    {
        get { return Chip.Sys.ClockOn(Bit) && !Chip.Sys.InReset(Bit); }
    }

    public override void CheckRunning()
    {
        if (!Running)
            throw new ModelError(Name + " is used without its clock or while it is held in reset");
    }
}

/* Registers that mostly just keep their value. The bits outside "modelled" have
 * to keep the value they have after a reset. Some bits are write-protected:
 * while REGWRPROT is locked the chip ignores writes to them, which is hardly
 * ever what the firmware wanted, so every such case goes into the report. */
abstract class RegisterUnit : Unit
{
    class Register
    {
        public uint Value, Default, Modelled, Locked;
    }

    readonly Dictionary<uint, Register> registers = new Dictionary<uint, Register>();

    protected RegisterUnit(Chip chip, string name, uint address) : base(chip, name, address) { }

    protected void Define(uint offset, uint value, uint modelled, uint locked = 0)
    {
        registers[offset] = new Register {
            Default = value, Modelled = modelled, Locked = locked,
        };
    }

    public override void Reset()
    {
        foreach (Register register in registers.Values)
            register.Value = register.Default;
    }

    public override uint Read(uint offset)
    {
        Register register;
        if (!registers.TryGetValue(offset, out register))
            throw Unknown(offset);
        return register.Value;
    }

    public override void Write(uint offset, uint value)
    {
        uint before = Read(offset);
        Register register = registers[offset];
        uint refused = (before ^ value) & register.Locked;
        if (refused != 0 && !Chip.MayWriteProtected(Base + offset))
            value ^= refused;
        Refuse(offset, (before ^ value) & ~register.Modelled);
        register.Value = value;
        Changed(offset, value);
    }

    protected virtual void Changed(uint offset, uint value) { }
}

/* System control (0x50000000), clocks (+0x200) and interrupt sources (+0x300). */
class SystemUnit : RegisterUnit
{
    public const double InternalClock = 22118400;   // RC oscillator, used after a reset
    const double CrystalClock = 12e6;
    const double CrystalStart = 2000, PllStart = 100;       // microseconds until stable

    const uint ResetSource = 0x04, NmiSelect = 0x380, NmiEnable = 1u << 8;
    const uint ResetControl1 = 0x08, ResetControl2 = 0x0C, WriteProtection = 0x100;
    const uint PowerControl = 0x200, ApbClock = 0x208, ClockStatus = 0x20C,
               Select0 = 0x210, Select1 = 0x214, Divider = 0x218, PllControl = 0x220;
    const uint Crystal = 1, InternalFast = 1u << 2, InternalSlow = 1u << 3;  // in PowerControl
    static readonly uint[] PinFunctions = { 0x30, 0x34, 0x38, 0x3C, 0x40 };  // GPA_MFP to GPE_MFP

    double crystalStable, pllStable;        // times in microseconds
    int unlockStep;                         // values of the unlock sequence seen so far
    uint resetSource = 1;                   // power-on; nothing but the firmware clears it

    public SystemUnit(Chip chip) : base(chip, "system control", 0x50000000)
    {
        /* A clock for a unit that is not modelled does no harm: using the unit
         * is an error anyway. */
        Define(0x00, 0x10012008, 0);                    // PDID of the NUC120LC1BN
        Define(ResetControl1, 0, 0, ~0u);
        Define(ResetControl2, 0,
               1u << 28 | 1u << 27 | 1u << 20 | 1u << 17);      // ADC, USB, PWM, UART1
        Define(0x18, 0x80, 0, ~0u);                     // BODCR
        Define(0x24, 0, 0, ~0u);                        // PORCR
        foreach (uint offset in PinFunctions)
            Define(offset, 0, 0xFFFF);
        Define(0x50, 0, 0);                             // ALT_MFP
        Define(PowerControl, 0x1C, Crystal | InternalFast | InternalSlow, ~(1u << 6));
        Define(0x204, 0x0D, ~0u);                       // AHBCLK
        Define(ApbClock, 0, ~0u, 1);
        Define(Select0, 0x3F, 0x3F, ~0u);
        Define(Select1, 0xFFFFFFFF, ~0u, 3);
        Define(Divider, 0, 0x00FF0FFF);
        Define(0x21C, 0xFF, ~0u);                       // CLKSEL2 (Low Density)
        Define(PllControl, 0x0005C22E, 0x5FFFF);        // from the crystal, not bypassed
        Define(NmiSelect, 0, 31 | NmiEnable, NmiEnable);
    }

    /* The real chip leaves the crystal running when the firmware resets it.
     * Here it always starts again, and the firmware has to wait for it. */
    public override void Reset()
    {
        base.Reset();
        if (Chip.Restarts.Count > 0)
            resetSource |= Chip.Restarts[Chip.Restarts.Count - 1].ByWatchdog ? 1u << 2 : 1u << 5;
        crystalStable = pllStable = double.PositiveInfinity;
        unlockStep = 0;
    }

    /* ---- write protection: 59h, 16h, 88h to REGWRPROT opens it, any other
     * write in between or to it afterwards closes it. An interrupt writes at
     * least its stack frame, so one that comes in between closes it, too: it
     * takes luck if the firmware does not keep them away. ---- */

    static readonly uint[] UnlockSequence = { 0x59, 0x16, 0x88 };

    public bool Unlocked
    {
        get { return unlockStep == UnlockSequence.Length; }
    }

    public bool UnlockedByLuck { get; private set; }

    /* Called for every write, wherever it goes. */
    public void OtherWrite(uint address)
    {
        if (unlockStep != 0 && !Unlocked && address != Base + WriteProtection)
            unlockStep = 0;
    }

    void Unlock(uint value)
    {
        if (!Unlocked && value == UnlockSequence[unlockStep])
            unlockStep++;
        else
            unlockStep = value == UnlockSequence[0] ? 1 : 0;
        if (unlockStep == 1)
            UnlockedByLuck = false;
        UnlockedByLuck |= Chip.Cpu.Interruptible;
    }

    /* ---- clocks ---- */

    double Time
    {
        get { return Chip.Micros(Chip.Now); }
    }

    bool InternalRuns
    {
        get { return (Read(PowerControl) & InternalFast) != 0; }
    }

    bool CrystalRuns
    {
        get { return Chip.Options.Crystal && Time >= crystalStable; }
    }

    bool PllRuns
    {
        get { return CrystalRuns && Time >= pllStable && (Read(PllControl) & 5u << 16) == 0; }
    }

    bool SlowRuns
    {
        get { return Chip.Options.SlowClock > 0 && (Read(PowerControl) & InternalSlow) != 0; }
    }

    double PllClock
    {
        get {
            uint control = Read(PllControl);
            int[] output = { 1, 2, 2, 4 };
            return CrystalClock * ((control & 0x1FF) + 2) / ((control >> 9 & 31) + 2)
                   / output[control >> 14 & 3];
        }
    }

    double Source(string user, uint selection, bool runs, double clock)
    {
        if (!runs)
            throw new ModelError(user + " gets its clock from source " + selection
                                 + ", which does not run or is not modelled");
        return clock;
    }

    double CpuClock()
    {
        uint selection = Read(Select0) & 7;
        double clock = selection == 7 ? Source("the CPU", selection, InternalRuns, InternalClock)
                       : selection == 2 ? Source("the CPU", selection, PllRuns, PllClock)
                       : Source("the CPU", selection, selection == 0 && CrystalRuns, CrystalClock);
        clock /= (Read(Divider) & 15) + 1;
        if (clock > 50e6)
            throw new ModelError("the CPU clock is higher than 50 MHz");
        return clock;
    }

    /* UART and ADC choose from the same list: 0 crystal, 1 PLL, 3 internal. */
    double PeripheralClock(string user, int shift, uint divider)
    {
        uint selection = Read(Select1) >> shift & 3;
        double clock = selection == 3 ? Source(user, selection, InternalRuns, InternalClock)
                       : selection == 1 ? Source(user, selection, PllRuns, PllClock)
                       : Source(user, selection, selection == 0 && CrystalRuns, CrystalClock);
        return clock / (divider + 1);
    }

    public double UartClock
    {
        get { return PeripheralClock("the UART", 24, Read(Divider) >> 8 & 15); }
    }

    public double AdcClock
    {
        get { return PeripheralClock("the ADC", 2, Read(Divider) >> 16 & 255); }
    }

    public double UsbClock
    {
        get { return Source("USB", 1, PllRuns, PllClock) / ((Read(Divider) >> 4 & 15) + 1); }
    }

    /* Of the PWM channels 0 and 1. Its list is another one: 2 is the CPU clock. */
    public double PwmClock
    {
        get {
            uint selection = Read(Select1) >> 28 & 3;
            return selection == 2 ? CpuClock()
                   : selection == 3 ? Source("the PWM", selection, InternalRuns, InternalClock)
                   : Source("the PWM", selection, selection == 0 && CrystalRuns, CrystalClock);
        }
    }

    public double WatchdogClock
    {
        get {
            uint selection = Read(Select1) & 3;
            return Source("the watchdog", selection, selection == 3 && SlowRuns,
                          Chip.Options.SlowClock);
        }
    }

    /* The interrupt that is the NMI, too, as a mask; 0 for none. The manual of
     * the chip knows no enable bit for that, a header for its family does. */
    public uint NmiSources
    {
        get {
            uint selection = Read(NmiSelect);
            bool works = Chip.Options.Nmi == 1
                         || Chip.Options.Nmi == 2 && (selection & NmiEnable) != 0;
            return works ? 1u << (int)(selection & 31) : 0;
        }
    }

    public bool ClockOn(int bit)
    {
        return (Read(ApbClock) >> bit & 1) != 0;
    }

    public bool InReset(int bit)
    {
        return (Read(ResetControl2) >> bit & 1) != 0;
    }

    /* Bits of the pins of a port that belong to a peripheral instead of GPIO. */
    public uint PinFunction(int port)
    {
        return Read(PinFunctions[port]);
    }

    /* ---- registers ---- */

    public override uint Read(uint offset)
    {
        if (offset == WriteProtection)
            return Unlocked ? 1u : 0;
        if (offset == ResetSource)
            return resetSource;
        if (offset == ClockStatus) {
            uint power = Read(PowerControl);
            return (CrystalRuns ? 1u : 0) | (PllRuns ? 4u : 0) | (SlowRuns ? 8u : 0)
                   | (power & InternalFast) << 2;
        }
        if (offset == NmiSelect && Chip.Options.Nmi != 2)
            return base.Read(offset) & ~NmiEnable;      // this chip does not have the bit
        return base.Read(offset);
    }

    public override void Write(uint offset, uint value)
    {
        if (offset == WriteProtection)
            Unlock(value);
        else if (offset == ResetSource)
            resetSource &= ~value;
        else
            base.Write(offset, value);
    }

    protected override void Changed(uint offset, uint value)
    {
        switch (offset) {
        case ResetControl2:
            foreach (Peripheral unit in new Peripheral[] { Chip.Adc, Chip.Uart, Chip.Usb,
                                                           Chip.Pwm })
                if (InReset(unit.Bit))
                    unit.Reset();
            break;
        case PowerControl:
            if ((value & Crystal) == 0)
                crystalStable = double.PositiveInfinity;
            else if (double.IsPositiveInfinity(crystalStable))
                crystalStable = Time + CrystalStart;
            break;
        case PllControl:
            pllStable = Time + PllStart;
            break;
        case NmiSelect:
            Chip.Core.CheckNmi();
            break;
        }
        if (offset >= PowerControl)
            Chip.SetClock(CpuClock());
        else
            Chip.Board.PinsChanged();
    }
}

class GpioUnit : Unit
{
    const int Ports = 5;
    const uint Mode = 0x00, InputOff = 0x04, Output = 0x08, Mask = 0x0C, Input = 0x10,
               Debounce = 0x14, InterruptMode = 0x18, InterruptEnable = 0x1C,
               DebounceControl = 0x180, FirstPin = 0x200;

    readonly uint[] mode = new uint[Ports], inputOff = new uint[Ports], mask = new uint[Ports];
    public readonly uint[] Out = new uint[Ports];       // the output latches

    public GpioUnit(Chip chip) : base(chip, "GPIO", 0x50004000) { }

    public override void Reset()
    {
        for (int port = 0; port < Ports; port++) {
            mode[port] = 0xFFFFFFFF;
            inputOff[port] = mask[port] = 0;
            Out[port] = 0xFFFF;
        }
    }

    /* 0 input, 1 output, 2 open drain, 3 quasi-bidirectional (weak pull-up) */
    public uint PinMode(int port, int pin)
    {
        return mode[port] >> 2 * pin & 3;
    }

    /* The pins of a port that are ordinary push-pull outputs. */
    public uint PushPull(int port)
    {
        uint pins = 0;
        for (int pin = 0; pin < 16; pin++)
            if (PinMode(port, pin) == 1)
                pins |= 1u << pin;
        return pins & ~Chip.Sys.PinFunction(port);
    }

    uint Levels(int port)
    {
        uint levels = 0;
        for (int pin = 0; pin < 16; pin++) {
            bool high = port == 0 && pin < 4 ? Chip.Board.Touch.Voltage(pin) > 0.5
                        : PinMode(port, pin) == 0 || (Out[port] >> pin & 1) != 0;
            if (high)
                levels |= 1u << pin;
        }
        return levels & ~(inputOff[port] >> 16);        // switched off it reads low
    }

    void SetOutput(int port, uint value)
    {
        uint before = Out[port];
        Out[port] = value;
        if (before != value)
            Chip.Board.PortChanged(port, before, value);
    }

    /* One register per pin, which the output mask does not protect. */
    static bool IsPin(uint offset)
    {
        return offset >= FirstPin && offset < FirstPin + 0x40 * Ports && offset % 4 == 0;
    }

    public override uint Read(uint offset)
    {
        int port = (int)(offset >> 6);
        if (IsPin(offset))
            return Levels(port - 8) >> (int)(offset >> 2 & 15) & 1;
        if (port < Ports)
            switch (offset & 0x3F) {
            case Mode: return mode[port];
            case InputOff: return inputOff[port];
            case Output: return Out[port];
            case Mask: return mask[port];
            case Input: return Levels(port);
            }
        throw Unknown(offset);
    }

    public override void Write(uint offset, uint value)
    {
        int port = (int)(offset >> 6);
        if (IsPin(offset)) {
            port -= 8;
            uint bit = 1u << (int)(offset >> 2 & 15);
            SetOutput(port, (value & 1) != 0 ? Out[port] | bit : Out[port] & ~bit);
            return;
        }
        if (port >= Ports)
            throw Unknown(offset);
        switch (offset & 0x3F) {
        case Output:
            SetOutput(port, (Out[port] & mask[port]) | (value & ~mask[port] & 0xFFFF));
            break;
        case Mask:
            mask[port] = value & 0xFFFF;
            break;
        case Mode:
            mode[port] = value;
            Chip.Board.PinsChanged();
            break;
        case InputOff:
            inputOff[port] = value & 0xFFFF0000;
            break;
        default:                            // pin interrupts and debouncing
            throw Unknown(offset);
        }
    }
}

/* Flash memory controller. Only the choice of what starts after a reset (it
 * survives one, but the run goes on only when that was the firmware, which is
 * the default here); reading and programming the flash is not modelled. */
class FlashUnit : RegisterUnit
{
    const uint Control = 0x00, Trigger = 0x10;

    public FlashUnit(Chip chip) : base(chip, "the flash controller", 0x5000C000)
    {
        Define(Control, 0, ~0u, ~0u);
        Define(0x04, 0, ~0u);               // ISPADR
        Define(0x08, 0, ~0u);               // ISPDAT
        Define(0x0C, 0, ~0u);               // ISPCMD
        Define(Trigger, 0, 1, ~0u);
    }

    public bool BootsLdrom
    {
        get { return (Read(Control) & 2) != 0; }
    }

    public override void CheckRunning()
    {
        if ((Chip.Sys.Read(0x204) & 4) == 0)
            throw new ModelError(Name + " is used without its clock");
    }

    protected override void Changed(uint offset, uint value)
    {
        if (offset == Trigger && value != 0)
            throw new ModelError("reading and programming the flash is not modelled");
    }
}

/* The watchdog on the internal 10 kHz oscillator. At the time-out it raises
 * its interrupt, 1024 of its clocks later it resets the chip. */
class WatchdogUnit : Peripheral
{
    const int Irq = 1, ClocksToReset = 1024, ClocksOfReset = 63;
    const uint CountAgain = 1, ResetEnable = 1u << 1, ResetFlag = 1u << 2, TimeoutFlag = 1u << 3,
               InterruptEnable = 1u << 6, Enable = 1u << 7, Interval = 7u << 8;

    readonly Timer timeout, reset;
    uint control, flags;
    bool resetting;                     // the next reset is ours

    public WatchdogUnit(Chip chip) : base(chip, "the watchdog", 0x40004000, 0)
    {
        timeout = chip.NewTimer(Timeout, false);
        reset = chip.NewTimer(ResetChip, false);
    }

    public override void Reset()
    {
        control = Interval;
        flags = resetting ? ResetFlag : 0;      // tells afterwards who it was
        resetting = false;
        timeout.Due = reset.Due = Timer.Off;
        UpdateLine();
    }

    public bool On
    {
        get { return (control & Enable) != 0; }
    }

    double Micros(int clocks)
    {
        return clocks * 1e6 / Chip.Sys.WatchdogClock;
    }

    /* How long it keeps the chip in reset. */
    public double ResetMicros
    {
        get { return Micros(ClocksOfReset); }
    }

    void Timeout(long due)
    {
        CheckRunning();
        if ((control & InterruptEnable) != 0)
            flags |= TimeoutFlag;
        UpdateLine();
        Chip.Start(reset, due + Chip.Cycles(Micros(ClocksToReset)));
    }

    void ResetChip(long due)
    {
        resetting = true;
        Chip.SystemReset(true);
    }

    void UpdateLine()
    {
        Chip.Core.SetLine(Irq, (flags & TimeoutFlag) != 0 && (control & InterruptEnable) != 0);
    }

    public override uint Read(uint offset)
    {
        if (offset != 0)
            throw Unknown(offset);
        return control | flags;
    }

    /* All of the register is write-protected. */
    public override void Write(uint offset, uint value)
    {
        if (offset != 0)
            throw Unknown(offset);
        Refuse(offset, value & ~(Interval | Enable | InterruptEnable | TimeoutFlag | ResetFlag
                                 | ResetEnable | CountAgain));      // debugger, wake-up
        if (!Chip.MayWriteProtected(Base + offset))
            return;
        uint before = control;
        control = value & (Interval | Enable | InterruptEnable | ResetEnable);
        flags &= ~(value & (TimeoutFlag | ResetFlag));
        if (!On)
            timeout.Due = reset.Due = Timer.Off;
        else if ((control & ResetEnable) == 0)
            throw new ModelError("the watchdog is only modelled with its reset");
        else if ((before & Enable) == 0 || (value & CountAgain) != 0) {
            int clocks = 1 << 4 + 2 * (int)((control & Interval) >> 8);
            reset.Due = Timer.Off;
            Chip.Start(timeout, Chip.Now + Chip.Cycles(Micros(clocks)));
        } else if (((before ^ control) & Interval) != 0)
            throw new ModelError("the watchdog gets another interval while it counts");
        UpdateLine();
    }
}

/* Single conversions, started and polled by software. */
class AdcUnit : Peripheral
{
    const uint Control = 0x20, Channels = 0x24, Status = 0x30;
    const uint Enable = 1, Start = 1u << 11, Finished = 1, Valid = 1u << 17, Overrun = 1u << 16;
    const uint Busy = 1u << 3;
    const double ClocksPerConversion = 27;

    readonly Timer conversion;
    readonly uint[] data = new uint[8];
    uint control, channels, status;

    public AdcUnit(Chip chip) : base(chip, "the ADC", 0x400E0000, 28)
    {
        conversion = chip.NewTimer(Finish, false);
    }

    public override void Reset()
    {
        Array.Clear(data, 0, data.Length);
        control = channels = status = 0;
        conversion.Due = Timer.Off;
    }

    int Channel
    {
        get {
            for (int channel = 0; channel < 8; channel++)
                if (channels == 1u << channel)
                    return channel;
            throw new ModelError("the ADC is used without exactly one channel selected");
        }
    }

    bool Converting
    {
        get { return conversion.Due != Timer.Off; }
    }

    /* The end flag, what is converted now or next, and the flags of the data
     * registers once more. */
    uint State()
    {
        uint state = status | (Converting ? Busy : 0);
        if (channels != 0)
            state |= (uint)Channel << 4;
        for (int channel = 0; channel < data.Length; channel++) {
            if ((data[channel] & Valid) != 0) state |= 1u << 8 + channel;
            if ((data[channel] & Overrun) != 0) state |= 1u << 16 + channel;
        }
        return state;
    }

    void CheckIdle()
    {
        if (Converting)
            throw new ModelError("the ADC gets other settings during a conversion");
    }

    void SetControl(uint value)
    {
        Refuse(Control, value & ~(Enable | Start));
        if (value != control)
            CheckIdle();
        if ((value & Start) != 0 && !Converting) {
            if ((value & Enable) == 0)
                throw new ModelError("the ADC is started without being enabled");
            if ((Chip.Sys.PinFunction(0) >> Channel & 1) == 0)
                throw new ModelError("PA" + Channel + " is not switched to its analog function");
            double micros = ClocksPerConversion * 1e6 / Chip.Sys.AdcClock;
            Chip.Start(conversion, Chip.Now + Chip.Cycles(micros));
        }
        control = value;
    }

    void Finish(long due)
    {
        uint value = (uint)Math.Round(Chip.Board.Touch.Voltage(Channel) * 4095);
        data[Channel] = value | Valid | ((data[Channel] & Valid) != 0 ? Overrun : 0);
        status |= Finished;
        control &= ~Start;
    }

    public override uint Read(uint offset)
    {
        if (offset < 0x20) {
            uint value = data[offset >> 2];
            data[offset >> 2] &= ~(Valid | Overrun);
            return value;
        }
        switch (offset) {
        case Control: return control;
        case Channels: return channels;
        case Status: return State();
        default: throw Unknown(offset);
        }
    }

    public override void Write(uint offset, uint value)
    {
        switch (offset) {
        case Control: SetControl(value); break;
        case Channels:
            Refuse(offset, value & ~0xFFu);
            CheckIdle();
            channels = value;
            break;
        case Status: status &= ~(value & Finished); break;
        default: throw Unknown(offset);
        }
    }
}

/* Channel 0 of the PWM, whose output is PA12, in auto-reload mode. A period is
 * CNR + 1 clocks long, and the output is high for the last CMR + 1 of them.
 * Where the manual does not say what the chip does, the run ends. */
class PwmUnit : Peripheral
{
    const uint Prescaler = 0x00, Divider = 0x04, Control = 0x08, Period = 0x0C, Compare = 0x10,
               CaptureEnable = 0x78, OutputEnable = 0x7C;
    const uint Enable = 1, AutoReload = 1u << 3;
    static readonly int[] Dividers = { 2, 4, 8, 16, 1 };

    readonly Timer edge;                // runs while the counter does
    uint prescaler, divider, control, period, compare, outputEnable;
    uint highClocks;                    // at the end of the running period
    bool level, interrupted;

    public PwmUnit(Chip chip) : base(chip, "the PWM", 0x40040000, 20)
    {
        edge = chip.NewTimer(Edge, true);
    }

    public override void Reset()
    {
        edge.Due = Timer.Off;
        prescaler = divider = control = period = compare = outputEnable = 0;
        interrupted = false;
        SetLevel(true);
    }

    /* What PA12 gets while it belongs to the PWM. The figures of the manual
     * show it high before the start and while the counter is held. After a stop
     * in the middle of a period the channel keeps its level here; the manual
     * does not say what the chip does. */
    public bool Output
    {
        get { return level && outputEnable != 0; }
    }

    void SetLevel(bool value)
    {
        level = value;
        Chip.Board.Buzzer.PinChanged();
    }

    long Cycles(uint clocks)
    {
        return Chip.Cycles(clocks * 1e6 * (prescaler + 1) * Dividers[divider] / Chip.Sys.PwmClock);
    }

    /* Takes over new values of CNR and CMR; with CNR = 0 the counter is held. */
    void StartPeriod(long time)
    {
        if (period == 0)
            return;
        uint low = compare < period ? period - compare : 0;
        highClocks = period + 1 - low;
        SetLevel(low == 0);
        Chip.Start(edge, time + Cycles(low == 0 ? highClocks : low));
    }

    void Edge(long due)
    {
        CheckRunning();                 // its clock may be switched off by now
        if (level)
            StartPeriod(due);
        else {
            SetLevel(true);
            Chip.Start(edge, due + Cycles(highClocks));
        }
    }

    void SetControl(uint value)
    {
        Refuse(Control, value & ~(Enable | AutoReload));
        if (((control ^ value) & AutoReload) != 0)
            period = compare = 0;       // the chip clears them when the mode changes
        bool start = (value & ~control & Enable) != 0;
        control = value;
        if ((value & Enable) == 0) {
            interrupted |= edge.Due != Timer.Off;
            edge.Due = Timer.Off;
        }
        if (!start)
            return;
        if ((value & AutoReload) == 0)
            throw new ModelError(Name + ": the one-shot mode is not modelled");
        if (interrupted)
            throw new ModelError(Name + " starts again without a reset after it was stopped in"
                                 + " a period: where it goes on is not documented");
        if (prescaler != 0)             // 0 stops its clock
            StartPeriod(Chip.Now);
    }

    void CheckStopped()
    {
        if ((control & Enable) != 0)
            throw new ModelError(Name + " gets another clock while it is enabled");
    }

    public override uint Read(uint offset)
    {
        switch (offset) {
        case Prescaler: return prescaler;
        case Divider: return divider;
        case Control: return control;
        case Period: return period;
        case Compare: return compare;
        case CaptureEnable: return 0;
        case OutputEnable: return outputEnable;
        default: throw Unknown(offset);
        }
    }

    public override void Write(uint offset, uint value)
    {
        switch (offset) {
        case Prescaler:
            Refuse(offset, value & ~0xFFu);     // dead zones, channels 2 and 3
            CheckStopped();
            prescaler = value;
            break;
        case Divider:
            Refuse(offset, value < Dividers.Length ? 0 : value);
            CheckStopped();
            divider = value;
            break;
        case Control: SetControl(value); break;
        case Period:
            Refuse(offset, value & ~0xFFFFu);
            if ((control & Enable) != 0 && edge.Due == Timer.Off)
                throw new ModelError(Name + " gets its period after the start: whether it runs"
                                     + " then is not documented");
            period = value;
            break;
        case Compare:
            Refuse(offset, value & ~0xFFFFu);
            compare = value;
            break;
        case CaptureEnable: Refuse(offset, value); break;
        case OutputEnable:
            Refuse(offset, value & ~1u);
            outputEnable = value;
            Chip.Board.Buzzer.PinChanged();
            break;
        default: throw Unknown(offset);
        }
    }
}

/* UART1 with its 16 byte FIFOs. The other end always talks 1 Mbaud, 8N1. */
class UartUnit : Peripheral
{
    public const double MicrosPerByte = 10;
    const double Baud = 1e6, Tolerance = 0.025;
    const int Irq = 13, FifoSize = 16;
    const uint Data = 0x00, InterruptEnable = 0x04, FifoControl = 0x08, LineControl = 0x0C,
               FifoStatus = 0x18, BaudRate = 0x24;
    const uint Overflow = 1, Errors = 0x71;

    readonly Queue<byte> received = new Queue<byte>(), waiting = new Queue<byte>();
    readonly Timer byteSent;
    byte sending;                       // in the shift register while byteSent runs
    uint interrupts, trigger, line, baud, errors;
    public int Overruns;                // bytes lost because the FIFO was full

    public UartUnit(Chip chip) : base(chip, "UART1", 0x40150000, 17)
    {
        byteSent = chip.NewTimer(ByteSent, false);
    }

    public override void Reset()
    {
        received.Clear();
        waiting.Clear();
        byteSent.Due = Timer.Off;
        interrupts = trigger = line = errors = 0;
        baud = 0x0F000000;
        UpdateLine();
    }

    void CheckSettings()
    {
        if (line != 3)
            throw new ModelError("UART1 is not set to 8N1");
        if ((Chip.Sys.PinFunction(1) & 0x30) != 0x30)
            throw new ModelError("PB4 and PB5 are not switched to UART1");
        double prescaler = 16;
        if ((baud & 1u << 29) != 0)
            prescaler = (baud & 1u << 28) != 0 ? 1 : (baud >> 24 & 15) + 1;
        double rate = Chip.Sys.UartClock / prescaler / ((baud & 0xFFFF) + 2);
        if (Math.Abs(rate / Baud - 1) > Tolerance)
            throw new ModelError("UART1 runs at " + rate.ToString("0") + " baud, not at 1 Mbaud");
    }

    /* A byte from the computer. */
    public void Receive(byte value)
    {
        if (!Running || interrupts == 0 && line == 0)
            return;                     // nobody listens yet
        CheckSettings();
        if (received.Count < FifoSize)
            received.Enqueue(value);
        else {
            errors |= Overflow;
            Overruns++;
        }
        UpdateLine();
    }

    void UpdateLine()
    {
        int[] levels = { 1, 4, 8, 14 };
        Chip.Core.SetLine(Irq, (interrupts & 1) != 0 && received.Count >= levels[trigger]);
    }

    void Transmit(byte value)
    {
        CheckSettings();
        if (byteSent.Due == Timer.Off) {
            sending = value;
            Chip.Start(byteSent, Chip.Now + Chip.Cycles(MicrosPerByte));
        } else if (waiting.Count < FifoSize)
            waiting.Enqueue(value);
        else
            throw new ModelError("UART1: byte written although the transmit FIFO is full");
    }

    void ByteSent(long due)
    {
        Chip.Host.UartReceive(sending);
        if (waiting.Count > 0) {
            sending = waiting.Dequeue();
            Chip.Start(byteSent, due + Chip.Cycles(MicrosPerByte));
        }
    }

    uint State()
    {
        uint state = errors | (uint)(received.Count & 15) << 8 | (uint)(waiting.Count & 15) << 16;
        if (received.Count == 0) state |= 1u << 14;
        if (received.Count == FifoSize) state |= 1u << 15;
        if (waiting.Count == 0) state |= 1u << 22;
        if (waiting.Count == FifoSize) state |= 1u << 23;
        if (byteSent.Due == Timer.Off) state |= 1u << 28;       // the last bit is out
        return state;
    }

    public override uint Read(uint offset)
    {
        switch (offset) {
        case Data: {
            uint value = received.Count > 0 ? received.Dequeue() : 0u;
            UpdateLine();
            return value;
        }
        case InterruptEnable: return interrupts;
        case LineControl: return line;
        case FifoStatus: return State();
        case BaudRate: return baud;
        default: throw Unknown(offset);
        }
    }

    public override void Write(uint offset, uint value)
    {
        switch (offset) {
        case Data: Transmit((byte)value); break;
        case InterruptEnable:
            Refuse(offset, value & ~1u);        // only for received data
            interrupts = value;
            UpdateLine();
            break;
        case FifoControl:
            Refuse(offset, value & ~0x36u);     // clear both, trigger level 1 to 14
            if ((value & 2) != 0)
                received.Clear();
            if ((value & 4) != 0)
                waiting.Clear();
            trigger = value >> 4 & 3;
            UpdateLine();
            break;
        case LineControl: line = value; break;
        case FifoStatus: errors &= ~(value & Errors); break;
        case BaudRate: baud = value; break;
        default: throw Unknown(offset);
        }
    }
}

}
