/* The chip as a whole: memory map, time, timers, reset.
 *
 * This file may be distributed under the terms of the GNU GPLv3 license.
 */
using System;
using System.Collections.Generic;

namespace ChipSim
{

/* Ends the run; the message goes into the report together with the PC. */
abstract class ChipError : Exception
{
    protected ChipError(string message) : base(message) { }
}

/* What the Cortex-M0 itself answers with a HardFault. */
class HardFault : ChipError
{
    public HardFault(string message) : base("HardFault: " + message) { }
}

/* Something that cannot work on the chip, or that this model does not know. */
class ModelError : ChipError
{
    public ModelError(string message) : base(message) { }
}

/* Calls Fire once when its time has come; the argument is the exact cycle it
 * was due, which lets periodic users go on without drift. */
class Timer
{
    public const long Off = long.MaxValue;
    public long Due = Off;
    public readonly Action<long> Fire;
    public readonly bool CountsCycles;      // follows the CPU clock, not real time

    public Timer(Action<long> fire, bool countsCycles)
    {
        Fire = fire;
        CountsCycles = countsCycles;
    }
}

/* What can start the chip, with its bit in the register RSTSRC. */
enum Cause { Power = 1, Watchdog = 1 << 2, Program = 1 << 5 }

/* The chip started again. */
class Restart
{
    public double Time;             // microseconds since the beginning
    public Cause Cause;
    public bool ToLdrom;            // what starts: the bootloader or the firmware
    public bool WatchdogOn;         // was it still counting?
}

class Chip
{
    public const uint FlashSize = 0x8000, LdromSize = 0x1000;
    public const uint SramBase = 0x20000000, SramSize = 0x1000;
    const uint GpioBase = 0x50004000, GpioSize = 0x4000;
    const uint UsbEvents = 0x40060004;

    public readonly Options Options;
    public readonly Cpu Cpu;
    public readonly CoreUnit Core;
    public readonly SystemUnit Sys;
    public readonly GpioUnit Gpio;
    public readonly FlashUnit Fmc;
    public readonly AdcUnit Adc;
    public readonly UartUnit Uart;
    public readonly UsbUnit Usb;
    public readonly PwmUnit Pwm;
    public readonly WatchdogUnit Watchdog;
    public readonly Board Board;
    public readonly Host Host;

    public bool Powered { get; private set; }
    public string Error;                    // why the run ended early, else null
    public Cause Cause = Cause.Power;       // of the last start
    public readonly List<Restart> Restarts = new List<Restart>();
    public readonly List<string> Faults = new List<string>();       // see Options.HardFault
    public readonly List<string> IgnoredWrites = new List<string>();
    public readonly List<string> RiskyWrites = new List<string>();

    public readonly uint[] Aprom;           // the flash of the firmware ...
    public readonly uint[] Ldrom;           // ... and of the bootloader, null without one
    uint[] flash;                           // the one that the program sees at address 0
    uint flashSize;
    readonly uint[] sram = new uint[SramSize / 4];
    readonly Dictionary<uint, Unit> units = new Dictionary<uint, Unit>();
    readonly List<Timer> timers = new List<Timer>();
    readonly int ramWait, gpioWait, apbWait, dataWait;
    long nextEvent = Timer.Off;
    bool stopped;
    long haltedUntil;                       // the CPU waits for the flash
    Restart restart;                        // one that comes after this instruction

    /* bootloader: empty if there is none. Without requests the display has no
     * power yet, and a program outside has the serial port (Live.cs). */
    public Chip(Options options, byte[] image, byte[] bootloader, List<Request> requests)
    {
        Aprom = Words(image, FlashSize);
        Ldrom = bootloader.Length > 0 ? Words(bootloader, LdromSize) : null;
        Options = options;
        ramWait = options.RamWait;
        gpioWait = options.GpioWait;
        apbWait = options.ApbWait;
        dataWait = options.DataWait;
        Powered = requests != null;
        Cpu = new Cpu(this);
        Add(Core = new CoreUnit(this));
        Add(Sys = new SystemUnit(this));
        Add(Gpio = new GpioUnit(this));
        Add(Fmc = new FlashUnit(this));
        Add(Adc = new AdcUnit(this));
        Add(Uart = new UartUnit(this));
        Add(Usb = new UsbUnit(this));
        Add(Pwm = new PwmUnit(this));
        Add(Watchdog = new WatchdogUnit(this));
        Add(new MissingUnit(this, "timer 0/1", 0x40010000));
        Add(new MissingUnit(this, "timer 2/3", 0x40110000));
        Board = new Board(this);
        Host = options.Uart ? (Host)new UartHost(this, requests) : new UsbHost(this, requests);

        Timer limit = NewTimer(TimeIsUp, false);
        ResetUnits();
        if (Powered) {
            FillSram();
            StartFrom(BootloaderFirst);
            Start(limit, Cycles(options.LimitMs * 1000));
        }
    }

    static uint[] Words(byte[] image, uint size)
    {
        if (image.Length > size)
            throw new ArgumentException("the image is larger than the flash");
        uint[] words = new uint[size / 4];
        for (uint i = 0; i < size; i++)             // erased flash reads 0xFF
            words[i / 4] |= (i < image.Length ? image[i] : 0xFFu) << (int)(i % 4 * 8);
        return words;
    }

    void Add(Unit unit)
    {
        units[unit.Base >> 12] = unit;
    }

    /* ---- power and reset ---- */

    /* Any number that follows from the options and what happened so far. */
    public uint Noise
    {
        get { return 2463534242u + (uint)(Options.Seed + Restarts.Count) * 7919u; }
    }

    /* After power-on, and after a reset by the watchdog. Without a bootloader
     * the firmware starts at power-on, whatever CONFIG0.CBS says. */
    bool BootloaderFirst
    {
        get { return !Options.Cbs && Ldrom != null; }
    }

    /* The program that runs is the bootloader. */
    public bool InLdrom
    {
        get { return flash == Ldrom; }
    }

    /* The SRAM comes up with anything but zeros. */
    void FillSram()
    {
        uint noise = Noise;
        for (int i = 0; i < sram.Length; i++) {
            noise ^= noise << 13;
            noise ^= noise >> 17;
            noise ^= noise << 5;
            sram[i] = noise;
        }
    }

    void ResetUnits()
    {
        foreach (Unit unit in units.Values)
            unit.Reset();
        haltedUntil = Powered ? 0 : Timer.Off;
        SetClock(SystemUnit.InternalClock);
    }

    /* One of the two memories appears at address 0, and its program starts. */
    void StartFrom(bool ldrom)
    {
        flash = ldrom ? Ldrom : Aprom;
        flashSize = ldrom ? LdromSize : FlashSize;
        Fmc.BootsLdrom = ldrom;
        Cpu.Reset();
    }

    /* From the next instruction on. Without power everything stands still but
     * the time, and only the flash keeps its content. */
    public void SetPower(bool on)
    {
        if (on == Powered)
            return;
        Powered = on;
        if (on) {
            StartAgain(Cause.Power, BootloaderFirst);
            return;
        }
        restart = null;
        Cause = Cause.Power;
        ResetUnits();
        Board.PinsChanged();
        Board.Panel.PowerOff();
        Host.Unplugged();
    }

    /* A reset by the firmware or by the watchdog, after this instruction.
     * ISPCON.BS decides what starts. It survives a reset by the firmware, any
     * other one loads it from CONFIG0.CBS again. */
    public void SystemReset(bool byWatchdog)
    {
        if (byWatchdog)
            StartAgain(Cause.Watchdog, !Options.Cbs);
        else
            StartAgain(Cause.Program, Fmc.BootsLdrom);
    }

    void StartAgain(Cause cause, bool toLdrom)
    {
        restart = new Restart { Cause = cause, ToLdrom = toLdrom };
        nextEvent = Now;
    }

    /* Everything starts again except the SRAM and what the world outside does.
     * Without a bootloader the run ends where it would start. */
    void DoRestart()
    {
        Restart last = restart;
        restart = null;
        last.Time = Micros(Now);
        last.WatchdogOn = Watchdog.On;
        Restarts.Add(last);
        Cause = last.Cause;
        if (last.ToLdrom && Ldrom == null) {
            if (Host.Port != null)
                throw new ModelError("the bootloader starts, but there is none");
            Stop();
            return;
        }
        double pause = Cause == Cause.Watchdog ? Watchdog.ResetMicros : 0;
        if (Cause == Cause.Power)
            FillSram();
        ResetUnits();
        Now += Cycles(pause);
        Board.PinsChanged();
        Host.Unplugged();
        StartFrom(last.ToLdrom);
    }

    /* The CPU stands still until then, everything else goes on. */
    public void Halt(long until)
    {
        haltedUntil = until;
    }

    /* Does the chip accept this write to something write-protected? */
    public bool MayWriteProtected(uint address)
    {
        string text = Hex(address) + " (PC 0x" + Cpu.Address.ToString("x4") + ")";
        if (!Sys.Unlocked)
            IgnoredWrites.Add(text);
        else if (Sys.UnlockedByLuck)
            RiskyWrites.Add(text);
        return Sys.Unlocked;
    }

    public void Stop()
    {
        stopped = true;
    }

    /* Until something calls Stop(), which may be over a second time later. */
    public void Run()
    {
        stopped = Error != null;
        Cpu.Changed = true;
        while (!stopped)
            try {
                RunUntilFault();
            } catch (ChipError error) {
                string text = error.Message + " (PC 0x" + Cpu.Address.ToString("x4") + ")";
                if (Options.HardFault && error is HardFault) {
                    Faults.Add(text);
                    Cpu.Fault();
                } else {
                    Error = text;
                    Stop();
                }
            }
    }

    void RunUntilFault()
    {
        while (!stopped) {
            if (Now >= nextEvent)
                RunTimers();
            if (stopped)
                break;
            if (Now < haltedUntil)
                Now = Math.Max(Now, Math.Min(nextEvent, haltedUntil));
            else if (Cpu.LockedUp)
                Cpu.StandStill(nextEvent);
            else
                Cpu.Step();
        }
    }

    /* ---- time ----
     * Counted in CPU cycles, because everything the firmware does is; real
     * time is derived from it and stays right when the clock changes. */

    public long Now;
    double hertz = SystemUnit.InternalClock;
    long switchedAt;                        // last change of the clock ...
    double switchedAtMicros;                // ... and its time

    public double Micros(long time)
    {
        return switchedAtMicros + (time - switchedAt) * 1e6 / hertz;
    }

    public long Cycles(double micros)
    {
        return (long)Math.Round(micros * hertz / 1e6);
    }

    public void SetClock(double newHertz)
    {
        double before = hertz;
        if (newHertz == before)
            return;
        switchedAtMicros = Micros(Now);
        switchedAt = Now;
        hertz = newHertz;
        foreach (Timer timer in timers)
            if (timer.Due != Timer.Off && !timer.CountsCycles)
                timer.Due = Now + (long)((timer.Due - Now) * newHertz / before);
        FindNextEvent();
    }

    public Timer NewTimer(Action<long> fire, bool countsCycles)
    {
        Timer timer = new Timer(fire, countsCycles);
        timers.Add(timer);
        return timer;
    }

    public void Start(Timer timer, long due)
    {
        timer.Due = due;
        if (due < nextEvent)
            nextEvent = due;
    }

    void RunTimers()
    {
        Cpu.Changed = true;
        foreach (Timer timer in timers) {
            long due = timer.Due;
            if (due > Now)
                continue;
            timer.Due = Timer.Off;
            timer.Fire(due);
        }
        if (restart != null)
            DoRestart();
        FindNextEvent();
    }

    void FindNextEvent()
    {
        nextEvent = Timer.Off;
        foreach (Timer timer in timers)
            nextEvent = Math.Min(nextEvent, timer.Due);
    }

    void TimeIsUp(long due)
    {
        throw new ModelError("still running after " + Options.LimitMs + " ms of simulated time");
    }

    /* The CPU would do nothing but the same rounds of a loop until the next
     * event. The last one stays, in which the event comes. */
    public long SkipRounds(long cycles)
    {
        if (nextEvent == Timer.Off || nextEvent <= Now)
            return 0;
        long skipped = (nextEvent - 1 - Now) / cycles * cycles;
        Now += skipped;
        return skipped;
    }

    /* Until the next event these registers read the same each time: SysTick
     * without its flag, the state of UART1, the events of the USB. */
    static bool StaysTheSame(uint address, uint value)
    {
        return address == 0xE000E010 && (value & 1u << 16) == 0
               || address == 0x40150018 || address == UsbEvents;
    }

    /* ---- memory map ---- */

    public uint Read(uint address, int size)
    {
        if ((address & (uint)(size - 1)) != 0)
            throw new HardFault("unaligned read of " + size + " bytes at " + Hex(address));
        uint word;
        if (address - SramBase < SramSize) {
            Now += ramWait;
            word = sram[(address - SramBase) >> 2];
        } else if (address < flashSize) {
            Now += dataWait;
            word = flash[address >> 2];
        } else
            return ReadUnit(address, size);
        if (size == 4)
            return word;
        word >>= (int)(address & 3) * 8;
        return size == 2 ? word & 0xFFFF : word & 0xFF;
    }

    public void Write(uint address, uint value, int size)
    {
        if ((address & (uint)(size - 1)) != 0)
            throw new HardFault("unaligned write of " + size + " bytes at " + Hex(address));
        Sys.OtherWrite(address);
        if (address - SramBase < SramSize) {
            Now += ramWait;
            uint index = (address - SramBase) >> 2, before = sram[index];
            if (size == 4)
                sram[index] = value;
            else {
                int shift = (int)(address & 3) * 8;
                uint mask = (size == 2 ? 0xFFFFu : 0xFFu) << shift;
                sram[index] = (before & ~mask) | (value << shift & mask);
            }
            if (sram[index] != before)
                Cpu.Changed = true;
        } else if (address - GpioBase < GpioSize && size == 4) {
            Cpu.Changed = true;
            Now += gpioWait;                /* the pixels: no detour through Find() */
            Gpio.Write(address - GpioBase, value);
        } else
            WriteUnit(address, value, size);
    }

    public byte[] SramContent()
    {
        byte[] bytes = new byte[SramSize];
        Buffer.BlockCopy(sram, 0, bytes, 0, bytes.Length);
        return bytes;
    }

    /* The flash without the time it takes, for the instruction decoder. */
    public uint FlashHalfword(uint address)
    {
        return flash[address >> 2] >> (int)(address & 2) * 8 & 0xFFFF;
    }

    public bool HasCode(uint address)
    {
        return address < flashSize;
    }

    public uint Vector(int number)
    {
        return flash[number];
    }

    uint ReadUnit(uint address, int size)
    {
        Unit unit = Find(address, "read from ");
        if (size == 1) {
            Cpu.Changed = true;
            return unit.ReadByte(address - unit.Base);
        }
        if (size == 2)
            throw unit.WrongSize(address - unit.Base);
        uint value = unit.Read(address - unit.Base);
        if (!StaysTheSame(address, value))
            Cpu.Changed = true;
        if (address == Options.TickAfterRead) {
            Cpu.Changed = true;
            Core.ForceTick();
        }
        return value;
    }

    void WriteUnit(uint address, uint value, int size)
    {
        if (address < FlashSize)
            throw new HardFault("write to the flash at " + Hex(address));
        if (address != UsbEvents || value != 0 || address == Options.TickAfterWrite)
            Cpu.Changed = true;             // that one clears events: none here
        Unit unit = Find(address, "write to ");
        if (size == 1)
            unit.WriteByte(address - unit.Base, value & 0xFF);
        else if (size == 2)
            throw unit.WrongSize(address - unit.Base);
        else
            unit.Write(address - unit.Base, value);
        if (address == Options.TickAfterWrite)
            Core.ForceTick();
    }

    Unit Find(uint address, string action)
    {
        Unit unit;
        if (!units.TryGetValue(address >> 12, out unit))
            throw new HardFault(action + Hex(address) + ", where nothing is");
        if (address >> 28 == 4)
            Now += apbWait;
        else if (unit == Gpio)
            Now += gpioWait;
        unit.CheckRunning();
        return unit;
    }

    public static string Hex(uint value)
    {
        return "0x" + value.ToString("x8");
    }
}

}
