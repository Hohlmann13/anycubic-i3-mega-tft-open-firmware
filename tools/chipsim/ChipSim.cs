/* ChipSim: runs the real MEL007 firmware without the display.
 *
 * Executes mel007.bin on a model of the NUC120LC1BN: the Cortex-M0 with its
 * cycle counts, the peripherals the firmware uses, the panel behind the
 * 16 bit bus, the touch foil, the buzzer, and a computer at the USB socket or
 * the serial port that sends requests and collects the answers. What the chip
 * would not do, or what the model does not know, ends the run with an error;
 * nothing is ignored silently.
 *
 * It is a model: README.md lists what it cannot tell. Its results are
 * simulated and must never be called a test on hardware.
 *
 * Files: ChipSim.cs (this one: options, input, output), Chip.cs (memory map
 * and time), Cpu.cs, Core.cs (SysTick, interrupts), Units.cs (peripherals),
 * Usb.cs (USB controller), Board.cs (panel, touch, buzzer), Hosts.cs (the
 * computer at the other end), Live.cs (its serial port for a program outside).
 * chipsim.py and live.py build and call the program.
 *
 * All of it has to compile with the C# 5 compiler that every Windows has as
 * well as with the .NET SDK: no newer language features.
 *
 * This file may be distributed under the terms of the GNU GPLv3 license.
 */
using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Text;

namespace ChipSim
{

/* Settings from the command line, name=value. Times in microseconds unless
 * the name says otherwise. */
class Options
{
    /* Extra cycles per access; README.md tells where the defaults are from. */
    public int FlashWait = 0;       // code: every 32 bit word of it
    public int JumpWait = 2;        // code: on top of that, the first word after a jump
    public int DataWait = 2;        // data that lies in the flash
    public int RamWait = 0, GpioWait = 1, ApbWait = 1;

    public bool Crystal = true;     // false: the 12 MHz crystal never starts
    public double SlowClock = 10000;    // Hz of the "10 kHz" oscillator; 0: it never starts
    public bool Cbs = true;         // CONFIG0.CBS, for a reset by the watchdog, and at power-on
                                    // if there is a bootloader: false = that starts first
    public bool KeepSources = true; // RSTSRC still has the bits of earlier resets
    public bool WatchdogStays = false;  // nothing stops a running watchdog but its own reset
    public double EraseMs = 20;     // flash: time for a page ...
    public double WriteMicros = 40; // ... and for a word
    public double BadWord = -1;     // flash: writing the word at this address leaves a bit at 1
    public int Nmi = 1;             // NMI_SEL works as in the manual; 2: only with its bit 8,
                                    // as in the header for the whole family; 0: not at all
    public bool HardFault = false;  // true: a HardFault starts its handler, not only the end
    public bool EveryRound = false; // go through each round of a loop that only waits
    public int Seed = 1;            // content of the SRAM at power-on

    public bool Live = false;       // a program outside has the serial port, see Live.cs
    public bool Uart = false;       // the computer uses UART1 instead of USB
    public double Gap = 2;          // USB: pause between two packets
    public double Nak = 55;         // USB: until the host tries again after a NAK
    public double Fetch = 20;       // USB: until the host fetches an answer
    public int Packet = 64;         // USB: largest packet the host sends
    public int Repeat = 0;          // USB: send every n-th packet twice (lost ACK)
    public int Empty = 0;           // USB: every n-th packet has no data (n > 1)
    public int ResetAfter = 0;      // USB: reset the bus after n packets ...
    public int ConfigureAfter = 0;  // USB: ... or only configure the display again
    public int UartNoise = 0;       // USB: so many bytes come over the UART meanwhile
    public int ControlNoise = 0;    // USB: so many control transfers between the packets
    public double Turn = 0;         // host: pause between answer and next request

    public double StartMs = -1;     // first request; -1: when the display is ready
    public double LimitMs = 60000;  // give up after this much simulated time
    public bool Profile = false;    // count the cycles per instruction
    /* A SysTick interrupt more each time this register was read, or written: at
     * the worst moment for a program that changes it, or that has to write
     * several times in a row. */
    public uint TickAfterRead = 0, TickAfterWrite = 0;

    public void Set(string argument)
    {
        string[] parts = argument.Split('=');
        double value = double.Parse(parts[1], CultureInfo.InvariantCulture);
        switch (parts[0]) {
        case "flash_wait": FlashWait = (int)value; break;
        case "jump_wait": JumpWait = (int)value; break;
        case "data_wait": DataWait = (int)value; break;
        case "ram_wait": RamWait = (int)value; break;
        case "gpio_wait": GpioWait = (int)value; break;
        case "apb_wait": ApbWait = (int)value; break;
        case "crystal": Crystal = value != 0; break;
        case "slow_clock": SlowClock = value; break;
        case "cbs": Cbs = value != 0; break;
        case "keep_sources": KeepSources = value != 0; break;
        case "watchdog_stays": WatchdogStays = value != 0; break;
        case "erase_ms": EraseMs = value; break;
        case "write_us": WriteMicros = value; break;
        case "bad_word": BadWord = value; break;
        case "nmi": Nmi = (int)value; break;
        case "hard_fault": HardFault = value != 0; break;
        case "every_round": EveryRound = value != 0; break;
        case "seed": Seed = (int)value; break;
        case "live": Live = value != 0; break;
        case "uart": Uart = value != 0; break;
        case "gap": Gap = value; break;
        case "nak": Nak = value; break;
        case "fetch": Fetch = value; break;
        case "packet": Packet = (int)value; break;
        case "repeat": Repeat = (int)value; break;
        case "empty": Empty = (int)value; break;
        case "reset_after": ResetAfter = (int)value; break;
        case "configure_after": ConfigureAfter = (int)value; break;
        case "uart_noise": UartNoise = (int)value; break;
        case "control_noise": ControlNoise = (int)value; break;
        case "turn": Turn = value; break;
        case "start_ms": StartMs = value; break;
        case "limit_ms": LimitMs = value; break;
        case "profile": Profile = value != 0; break;
        case "tick_after_read": TickAfterRead = (uint)value; break;
        case "tick_after_write": TickAfterWrite = (uint)value; break;
        default: throw new ArgumentException("unknown option " + parts[0]);
        }
    }
}

/* What the host sends, and the finger on the screen meanwhile. Without data it
 * is a pause: the host only listens until the timeout. */
class Request
{
    public byte[] Data;
    public bool Pressed;
    public int TouchA, TouchB;      // raw 12 bit readings along the two layers
    public double TimeoutMs;        // counted from the last byte in either direction
}

/* What came back. */
class Answer
{
    public bool Complete;           // one whole answer frame arrived
    public double Start, Sent, Done;        // microseconds since power-on
    public readonly List<byte> Data = new List<byte>();
    public readonly PanelTiming Bus = new PanelTiming();
    public uint Picture;            // CRC-32 of what the panel shows afterwards
    public int BadWindows;          // panel windows that do not lie on the panel
}

static class Program
{
    /* Everything goes through stdin and stdout, so any number of simulations
     * can run at the same time without temporary files.
     *   stdin: int32 size, image; int32 size, bootloader (size 0: none);
     *          int32 count, then for each request
     *          uint32 size, int32 pressed, int32 a, int32 b, double timeout, data
     *   stdout: one JSON object
     * With live=1 commands follow after the bootloader instead, see Live.cs. */
    static int Main(string[] arguments)
    {
        Options options = new Options();
        foreach (string argument in arguments)
            options.Set(argument);
        using (Stream stdin = Console.OpenStandardInput(), stdout = Console.OpenStandardOutput()) {
            BinaryReader input = new BinaryReader(stdin);
            byte[] image = input.ReadBytes(input.ReadInt32());
            byte[] bootloader = input.ReadBytes(input.ReadInt32());
            if (options.Live) {
                new Live(new Chip(options, image, bootloader, null)).Serve(stdin, stdout);
                return 0;
            }
            Chip chip = new Chip(options, image, bootloader, ReadRequests(input));
            chip.Run();
            byte[] output = Encoding.ASCII.GetBytes(Report(chip));
            stdout.Write(output, 0, output.Length);
        }
        return 0;
    }

    static List<Request> ReadRequests(BinaryReader input)
    {
        List<Request> requests = new List<Request>();
        for (int count = input.ReadInt32(); count > 0; count--) {
            Request request = new Request();
            int size = input.ReadInt32();
            request.Pressed = input.ReadInt32() != 0;
            request.TouchA = input.ReadInt32();
            request.TouchB = input.ReadInt32();
            request.TimeoutMs = input.ReadDouble();
            request.Data = input.ReadBytes(size);
            requests.Add(request);
        }
        return requests;
    }

    public static string Report(Chip chip)
    {
        Panel panel = chip.Board.Panel;
        List<string> fields = new List<string>();
        fields.Add("\"error\":" + Text(chip.Error));
        fields.Add("\"resets\":" + List(chip.Restarts.Select(RestartFields)));
        fields.Add("\"faults\":" + List(chip.Faults.Select(Text)));
        fields.Add("\"watchdog_on\":" + Bool(chip.Watchdog.On));
        fields.Add("\"time\":" + Number(chip.Micros(chip.Now)));
        fields.Add("\"pc\":" + chip.Cpu.Address);
        fields.Add("\"stack_low\":" + chip.Cpu.StackLow);
        fields.Add("\"blocked\":" + chip.Cpu.LongestBlocked);
        fields.Add("\"answers\":" + List(chip.Host.Answers.Select(AnswerFields)));
        fields.Add("\"start_bus\":" + Timing(chip.Host.StartBus));
        fields.Add("\"violations\":" + List(panel.Violations.Select(Text)));
        fields.Add("\"violation_count\":" + panel.ViolationCount);
        fields.Add("\"bad_windows\":" + List(panel.BadWindows.Select(Text)));
        fields.Add("\"bad_window_count\":" + panel.BadWindowCount);
        fields.Add("\"ignored_writes\":" + List(chip.IgnoredWrites.Select(Text)));
        fields.Add("\"risky_writes\":" + List(chip.RiskyWrites.Select(Text)));
        fields.Add("\"ports\":" + List(Enumerable.Range(0, 5).Select(port => PortFields(chip, port))));
        fields.Add("\"panel_on\":" + Bool(panel.On));
        fields.Add("\"panel_format\":" + panel.Format);
        fields.Add("\"panel_madctl\":" + panel.Madctl);
        fields.Add("\"pixels\":" + panel.Pixels);
        fields.Add("\"pixels_outside\":" + panel.PixelsOutside);
        fields.Add("\"buzzer_start\":" + Bool(chip.Board.Buzzer.StartLevel));
        fields.Add("\"buzzer_edges\":" + List(chip.Board.Buzzer.Edges.Select(Number)));
        fields.Add("\"packets\":" + chip.Host.Packets);
        fields.Add("\"naks\":" + chip.Host.Naks);
        fields.Add("\"uart_overruns\":" + chip.Uart.Overruns);
        fields.Add("\"control\":" + List(chip.Host.Control.Select(Text)));
        if (chip.Cpu.Profile != null)
            fields.Add("\"profile\":" + List(chip.Cpu.Profile.Select(ProfileEntry)));
        fields.Add("\"flash_changes\":" + List(chip.Fmc.Changes.Select(ChangeFields)));
        fields.Add("\"aprom\":" + Text(Convert.ToBase64String(Bytes(chip.Aprom))));
        fields.Add("\"sram\":" + Text(Convert.ToBase64String(chip.SramContent())));
        fields.Add("\"picture\":" + Text(Convert.ToBase64String(panel.PictureBytes())));
        return "{" + string.Join(",\n", fields) + "}\n";
    }

    static string RestartFields(Restart restart)
    {
        return List(new[] { Number(restart.Time), Text(CauseName(restart)),
                            Text(restart.ToLdrom ? "LDROM" : "APROM"), Bool(restart.WatchdogOn) });
    }

    static string CauseName(Restart restart)
    {
        return restart.Cause == Cause.Power ? "power"
               : restart.Cause == Cause.Watchdog ? "watchdog" : "firmware";
    }

    static string ChangeFields(FlashChange change)
    {
        return List(new[] { Number(change.Time), Text(change.Erase ? "erase" : "write"),
                            change.Address.ToString() });
    }

    static string AnswerFields(Answer answer)
    {
        return "{\"ok\":" + Bool(answer.Complete)
               + ",\"start\":" + Number(answer.Start) + ",\"sent\":" + Number(answer.Sent)
               + ",\"done\":" + Number(answer.Done) + ",\"picture\":" + answer.Picture
               + ",\"bad_windows\":" + answer.BadWindows + ",\"bus\":" + Timing(answer.Bus)
               + ",\"data\":" + Text(Hex(answer.Data)) + "}";
    }

    /* How a port is set up at the end: PMD, OFFD, DOUT, DMASK, GPx_MFP. */
    static string PortFields(Chip chip, int port)
    {
        uint[] offsets = { 0x00, 0x04, 0x08, 0x0C };
        return List(offsets.Select(offset => chip.Gpio.Read((uint)port * 0x40 + offset))
                    .Concat(new[] { chip.Sys.PinFunction(port) }).Select(value => value.ToString()));
    }

    static string Timing(PanelTiming timing)
    {
        return "{\"commands\":" + List(timing.Commands.Values.Select(Cycles))
               + ",\"pixels\":" + List(timing.Pixels.Values.Select(Cycles)) + "}";
    }

    static string Cycles(long value)
    {
        return value == long.MaxValue ? "null" : value.ToString(CultureInfo.InvariantCulture);
    }

    static string ProfileEntry(long value)
    {
        return value.ToString(CultureInfo.InvariantCulture);
    }

    public static string Hex(IEnumerable<byte> data)
    {
        return BitConverter.ToString(data.ToArray()).Replace("-", "").ToLowerInvariant();
    }

    static byte[] Bytes(uint[] words)
    {
        byte[] bytes = new byte[4 * words.Length];
        Buffer.BlockCopy(words, 0, bytes, 0, bytes.Length);
        return bytes;
    }

    public static string Number(double value)
    {
        return value.ToString("0.###", CultureInfo.InvariantCulture);
    }

    public static string Bool(bool value)
    {
        return value ? "true" : "false";
    }

    public static string Text(string value)
    {
        return value == null ? "null"
               : "\"" + value.Replace("\\", "\\\\").Replace("\"", "\\\"") + "\"";
    }

    static string List(IEnumerable<string> items)
    {
        return "[" + string.Join(",", items) + "]";
    }
}

}
