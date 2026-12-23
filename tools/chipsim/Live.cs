/* Lets a program outside (live.py) use the display through a serial port, in
 * simulated time: nothing happens here unless the program waits, sends or
 * receives.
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

/* The port as the driver of the computer has it. */
class SerialPort
{
    readonly Chip chip;
    readonly List<byte> received = new List<byte>(), unsent = new List<byte>();
    bool exists;

    public bool IsOpen { get; private set; }
    public bool Lost { get; private set; }      // open, but the display behind it is gone
    public bool Renamed { get; private set; }   // somebody still held the old one when it came back
    public int Flushes { get; private set; }    // how often the program changed its mind

    public SerialPort(Chip chip)
    {
        this.chip = chip;
    }

    /* Is there a port at all? The display comes back under another name (on
     * Linux /dev/ttyACM1) while the old port is still open, and keeps that name. */
    public bool Exists
    {
        get { return exists; }
        set {
            if (exists == value)
                return;
            exists = value;
            if (value)
                Renamed = IsOpen;
            else if (IsOpen)
                Lost = true;
            chip.Stop();
        }
    }

    public bool Open()
    {
        if (IsOpen || !exists || Renamed)
            return false;
        IsOpen = true;
        FlushInput();
        chip.Host.PortChanged();
        return true;
    }

    public void Close()
    {
        FlushOutput();
        IsOpen = Lost = false;
        chip.Host.PortChanged();
    }

    /* ---- the host's side ---- */

    public void Received(byte[] data)
    {
        if (!IsOpen || Lost)
            return;
        received.AddRange(data);
        chip.Stop();
    }

    public byte[] Next(int size)
    {
        return unsent.Take(size).ToArray();
    }

    public void Sent(int size)
    {
        unsent.RemoveRange(0, size);
        if (unsent.Count == 0)
            chip.Stop();
    }

    /* ---- the program's side ---- */

    public int Waiting
    {
        get { return received.Count; }
    }

    public int Unsent
    {
        get { return unsent.Count; }
    }

    public void Send(byte[] data)
    {
        unsent.AddRange(data);
        chip.Host.Wake();
    }

    public byte[] Take(int size)
    {
        byte[] data = received.Take(size).ToArray();
        received.RemoveRange(0, data.Length);
        return data;
    }

    public void FlushInput()
    {
        received.Clear();
    }

    public void FlushOutput()
    {
        unsent.Clear();
        Flushes++;
    }
}

/* One command per line on stdin, one line of JSON on stdout for each. Times are
 * milliseconds. */
class Live
{
    readonly Chip chip;
    readonly SerialPort port;
    readonly Timer deadline;
    readonly Timer[] switches;                  // of the power: off, on
    bool late;

    public Live(Chip chip)
    {
        this.chip = chip;
        port = chip.Host.Port;
        deadline = chip.NewTimer(due => { late = true; chip.Stop(); }, false);
        switches = new[] { chip.NewTimer(due => chip.SetPower(false), false),
                           chip.NewTimer(due => chip.SetPower(true), false) };
    }

    /* Lets time pass until the condition holds. False if that takes too long. */
    bool WaitFor(Func<bool> condition, double ms)
    {
        late = false;
        chip.Start(deadline, chip.Now + chip.Cycles(ms * 1000));
        while (!condition() && !late && chip.Error == null)
            chip.Run();
        deadline.Due = Timer.Off;
        return condition();
    }

    public void Serve(Stream input, Stream output)
    {
        StreamReader commands = new StreamReader(input, Encoding.ASCII);
        StreamWriter answers = new StreamWriter(output, Encoding.ASCII);
        for (string line; (line = commands.ReadLine()) != null; ) {
            string[] words = line.Split(' ');
            string result = words[0] == "state" ? Program.Report(chip).Replace("\n", "")
                                                : Execute(words);
            answers.Write(result + "\n");
            answers.Flush();
        }
    }

    static double Double(string word)
    {
        return double.Parse(word, CultureInfo.InvariantCulture);
    }

    static byte[] Bytes(string hex)
    {
        byte[] data = new byte[hex.Length / 2];
        for (int i = 0; i < data.Length; i++)
            data[i] = Convert.ToByte(hex.Substring(2 * i, 2), 16);
        return data;
    }

    string Execute(string[] words)
    {
        bool ok = true;
        byte[] data = new byte[0];
        switch (words[0]) {
        case "run":
            WaitFor(() => false, Double(words[1]));
            break;
        case "power":                           // on (1) or off, after so long
            chip.Start(switches[int.Parse(words[1])],
                       chip.Now + chip.Cycles(Double(words[2]) * 1000));
            WaitFor(() => false, 0);
            break;
        case "set":                             // an option
            chip.Options.Set(words[1]);
            break;
        case "touch": {                         // pressed, and the raw 12 bit readings
            Touch touch = chip.Board.Touch;
            touch.Pressed = words[1] == "1";
            touch.Position[0] = Double(words[2]) / 4095;
            touch.Position[1] = Double(words[3]) / 4095;
            break;
        }
        case "open":
            ok = port.Open();
            break;
        case "close":
            port.Close();
            break;
        case "write":                           // timeout, bytes
            port.Send(Bytes(words[2]));
            ok = WaitFor(() => port.Unsent == 0 || port.Lost, Double(words[1]));
            break;
        case "read": {                          // timeout, how many bytes
            int size = int.Parse(words[2]);
            WaitFor(() => port.Waiting >= size || port.Lost, Double(words[1]));
            data = port.Take(size);
            break;
        }
        case "flush":                           // input and output, 1 or 0
            if (words[1] == "1")
                port.FlushInput();
            if (words[2] == "1")
                port.FlushOutput();
            break;
        default:
            throw new ArgumentException("unknown command " + words[0]);
        }
        return "{\"ms\":" + Program.Number(chip.Micros(chip.Now) / 1000)
               + ",\"error\":" + Program.Text(chip.Error) + ",\"ok\":" + Program.Bool(ok)
               + ",\"lost\":" + Program.Bool(port.Lost) + ",\"waiting\":" + port.Waiting
               + ",\"data\":" + Program.Text(Program.Hex(data)) + "}";
    }
}

}
