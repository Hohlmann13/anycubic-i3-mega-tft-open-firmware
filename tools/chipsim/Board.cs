/* What is wired to the chip on the MEL007 board: panel, touch foil, buzzer.
 *
 * This file may be distributed under the terms of the GNU GPLv3 license.
 */
using System;
using System.Collections.Generic;

namespace ChipSim
{

/* The shortest times seen on the panel bus, in CPU cycles. */
class BusTimes
{
    /* WR low; WR high before it; one WR rise to the next; data lines unchanged
     * before the rise and after it; RS and CS unchanged before WR falls and
     * after it rises */
    public readonly long[] Values = {
        long.MaxValue, long.MaxValue, long.MaxValue, long.MaxValue, long.MaxValue,
        long.MaxValue, long.MaxValue,
    };

    public void Note(int which, long cycles)
    {
        if (cycles < Values[which])
            Values[which] = cycles;
    }
}

class PanelTiming
{
    public readonly BusTimes Commands = new BusTimes();     // and their parameters
    public readonly BusTimes Pixels = new BusTimes();
}

/* 480x320 TFT on a 16 bit 8080 bus: D4-D11 and D13-D15 on port A, D0-D3 and
 * D12 on port B, WR = PB15, RS = PC6, CS = PC7. It takes the data lines when
 * WR rises. The picture is kept the way the firmware addresses it; how the
 * controller maps that to the glass (MADCTL) is not modelled. */
class Panel
{
    public const int Width = 480, Height = 320;
    const uint Wr = 1u << 15, Rs = 1u << 6, Cs = 1u << 7;
    static readonly uint[] DataPins = { 0xEFF0, 0x100F, 0 }, AllPins = { 0xEFF0, 0x900F, 0x00C0 };
    const int Low = 0, High = 1, Period = 2, Setup = 3, Hold = 4, SelectSetup = 5, SelectHold = 6;

    readonly Chip chip;
    readonly uint[] pins;                   // output latches of the ports, by GpioUnit
    bool pinsReady;                         // all panel pins are push-pull outputs
    long fell, rose, dataChanged, selectChanged;        // times of the last edges
    BusTimes latest = new BusTimes();       // where the last WR pulse belongs
    uint command = 0xFFFF;
    readonly uint[] parameters = new uint[4];
    int parameterCount;
    uint left, right = Width - 1, top, bottom = Height - 1, x, y;
    long busyUntil, sleepOutFrom;
    bool asleep = true, lit;

    public readonly ushort[] Picture = new ushort[Width * Height];
    public PanelTiming Timing = new PanelTiming();
    public readonly List<string> Violations = new List<string>(), BadWindows = new List<string>();
    public int ViolationCount, BadWindowCount;
    public uint Format, Madctl;
    public long Pixels, PixelsOutside;
    public long LastActivity;

    public Panel(Chip chip)
    {
        this.chip = chip;
        pins = chip.Gpio.Out;
        PowerOff();
        Pixels = 0;
    }

    public bool On
    {
        get { return lit && !asleep; }
    }

    public byte[] PictureBytes()
    {
        byte[] bytes = new byte[2 * Picture.Length];
        Buffer.BlockCopy(Picture, 0, bytes, 0, bytes.Length);
        return bytes;
    }

    /* The picture is lost, and the controller has to be set up again. */
    public void PowerOff()
    {
        asleep = true;
        lit = false;
        command = 0xFFFF;
        for (int i = 0; i < Picture.Length; i++)
            Picture[i] = 0xA5C3;            // recognizable where nobody painted
        Pixels++;                           // for those who look whether it has changed
    }

    /* The firmware has answered: it must be done with the panel. */
    public void CheckIdle()
    {
        if ((pins[2] & Cs) == 0)
            Violation("the panel is still selected after an answer");
    }

    BusTimes Times
    {
        get
        {
            bool isPixel = command == 0x2C && (pins[2] & Rs) != 0;
            return isPixel ? Timing.Pixels : Timing.Commands;
        }
    }

    void Violation(string text)
    {
        ViolationCount++;
        Note(Violations, text);
    }

    void Note(List<string> list, string text)
    {
        if (list.Count < 10)
            list.Add(text + " at " + chip.Micros(chip.Now).ToString("0") + " us (PC 0x"
                     + chip.Cpu.Address.ToString("x4") + ")");
    }

    /* ---- bus ---- */

    public void PinsChanged()
    {
        pinsReady = true;
        for (int port = 0; port < AllPins.Length; port++)
            if ((AllPins[port] & ~chip.Gpio.PushPull(port)) != 0)
                pinsReady = false;
    }

    public void PortChanged(int port, uint before, uint after)
    {
        uint changed = before ^ after;
        bool data = (changed & DataPins[port]) != 0;
        bool select = port == 2 && (changed & (Rs | Cs)) != 0;
        bool wasLow = ((port == 1 ? before : pins[1]) & Wr) == 0;
        long now = chip.Now;

        if (data) {
            if (!wasLow)
                latest.Note(Hold, now - rose);
            dataChanged = now;
        }
        if (select) {
            if (!wasLow)
                latest.Note(SelectHold, now - rose);
            selectChanged = now;
        }
        /* Data may change together with the falling edge, but then not until
         * WR is up again; CS and RS never while it is low. */
        if (wasLow && (data || select))
            Violation((data ? "data lines" : "CS or RS") + " changed while WR is low");
        if (port == 1 && (changed & Wr) != 0) {
            if (wasLow)
                Rise(now);
            else
                fell = now;
        }
    }

    void Rise(long now)
    {
        if (!pinsReady)
            throw new ModelError("WR pulse before all panel pins are push-pull outputs");
        if ((pins[2] & Cs) != 0)
            Violation("WR pulse without CS");
        latest = Times;
        latest.Note(Low, now - fell);
        latest.Note(High, fell - rose);
        latest.Note(Period, now - rose);
        latest.Note(Setup, now - dataChanged);
        latest.Note(SelectSetup, fell - selectChanged);
        rose = now;
        LastActivity = now;

        uint value = pins[0] & DataPins[0] | pins[1] & DataPins[1];
        if ((pins[2] & Rs) == 0)
            Command(value & 0xFF);
        else if (command == 0x2C)
            Pixel((ushort)value);
        else
            Parameter(value & 0xFF);
    }

    /* ---- controller ---- */

    void Command(uint value)
    {
        long now = chip.Now;
        if (now < busyUntil || value == 0x11 && now < sleepOutFrom)
            Violation("command 0x" + value.ToString("x2") + " too soon after reset or sleep out");
        command = value;
        parameterCount = 0;
        switch (value) {
        case 0x01:                          // software reset
            asleep = true;
            lit = false;
            busyUntil = now + chip.Cycles(5000);
            sleepOutFrom = now + chip.Cycles(120000);
            break;
        case 0x11:                          // sleep out
            asleep = false;
            busyUntil = now + chip.Cycles(5000);
            break;
        case 0x10: asleep = true; break;
        case 0x28: lit = false; break;
        case 0x29: lit = true; break;
        case 0x2C:                          // memory write starts at the window's corner
            CheckWindow();
            x = left;
            y = top;
            break;
        }
    }

    /* A window has to lie on the panel. What the real controller does with
     * another one is unknown. The pixels alone do not show it: the right number
     * of them never reaches the end of a window that is too high. */
    void CheckWindow()
    {
        if (left <= right && right < Width && top <= bottom && bottom < Height)
            return;
        BadWindowCount++;
        Note(BadWindows, "x " + left + " to " + right + ", y " + top + " to " + bottom);
    }

    void Parameter(uint value)
    {
        if (parameterCount == parameters.Length)
            return;
        parameters[parameterCount++] = value;
        if (command == 0x36)
            Madctl = parameters[0];
        else if (command == 0x3A)
            Format = parameters[0];
        else if (parameterCount == 4) {
            uint first = parameters[0] << 8 | parameters[1];
            uint last = parameters[2] << 8 | parameters[3];
            if (command == 0x2A) {
                left = first;
                right = last;
            } else if (command == 0x2B) {
                top = first;
                bottom = last;
            }
        }
    }

    void Pixel(ushort color)
    {
        Pixels++;
        if (x < Width && y < Height)
            Picture[y * Width + x] = color;
        else
            PixelsOutside++;
        if (x++ < right)
            return;
        x = left;
        if (y++ >= bottom)
            y = top;
    }
}

/* Two resistive layers that touch where the finger presses: layer A between
 * PA0 and PA2, layer B between PA1 and PA3 with a pull-up. Only ideal
 * voltages; settling times, noise and pressure are not modelled. */
class Touch
{
    readonly Chip chip;
    public bool Pressed;
    /* on layer A and B, from 0 at PA2 and PA3 to 1 at PA0 and PA1 */
    public readonly double[] Position = new double[2];

    public Touch(Chip chip)
    {
        this.chip = chip;
    }

    /* What the chip drives onto a pin, or null. */
    double? Drive(int pin)
    {
        uint mode = chip.Gpio.PinMode(0, pin), level = chip.Gpio.Out[0] >> pin & 1;
        if (mode == 1)
            return level;
        return mode != 0 && level == 0 ? 0 : (double?)null;
    }

    /* Voltage of a layer where the finger is, if anything drives the layer. */
    double? Contact(int layer)
    {
        double? high = Drive(layer), low = Drive(layer + 2);
        if (high == null || low == null)
            return high ?? low;
        return low + (high - low) * Position[layer];
    }

    /* From 0 (GND) to 1 (supply) at PA0 to PA3. */
    public double Voltage(int pin)
    {
        int layer = pin & 1;
        return Drive(pin) ?? Contact(layer) ?? (Pressed ? Contact(1 - layer) : null) ?? layer;
    }
}

/* The buzzer transistor hangs on PA12. */
class Buzzer
{
    const int Pin = 12;
    readonly Chip chip;
    bool level;                             // with power, pulled up until the firmware drives it

    public readonly bool StartLevel;
    public readonly List<double> Edges = new List<double>();        // times in microseconds
    public long LastActivity;

    public Buzzer(Chip chip)
    {
        this.chip = chip;
        StartLevel = level = chip.Powered;
    }

    public void PinChanged()
    {
        bool now = chip.Powered && ((chip.Sys.PinFunction(0) >> Pin & 1) != 0 ? chip.Pwm.Output
                   : chip.Gpio.PinMode(0, Pin) == 0 || (chip.Gpio.Out[0] >> Pin & 1) != 0);
        if (now == level)
            return;
        level = now;
        Edges.Add(chip.Micros(chip.Now));
        LastActivity = chip.Now;
    }
}

class Board
{
    readonly Chip chip;
    public readonly Panel Panel;
    public readonly Touch Touch;
    public readonly Buzzer Buzzer;

    public Board(Chip chip)
    {
        this.chip = chip;
        Panel = new Panel(chip);
        Touch = new Touch(chip);
        Buzzer = new Buzzer(chip);
    }

    /* An output latch changed. */
    public void PortChanged(int port, uint before, uint after)
    {
        if (port < 3)
            Panel.PortChanged(port, before, after);
        if (port == 0)
            Buzzer.PinChanged();
    }

    /* The mode or the function of some pin changed. */
    public void PinsChanged()
    {
        Panel.PinsChanged();
        Buzzer.PinChanged();
    }

    /* The start screen is up and the start beep is over. */
    public bool IsReady()
    {
        long quiet = chip.Now - Math.Max(Panel.LastActivity, Buzzer.LastActivity);
        return Panel.On && quiet > chip.Cycles(10000);
    }
}

}
