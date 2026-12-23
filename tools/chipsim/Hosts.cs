/* The computer at the other end of the cable: sends the requests one after
 * the other and collects what the display answers, or lets a program outside
 * use its serial port (Live.cs).
 *
 * This file may be distributed under the terms of the GNU GPLv3 license.
 */
using System;
using System.Collections.Generic;

namespace ChipSim
{

/* A sequence of actions in simulated time, written as an iterator: each
 * "yield return" says how many microseconds pass before the next action. */
class Process
{
    public const double UntilWoken = double.PositiveInfinity;

    readonly Chip chip;
    readonly IEnumerator<double> actions;
    readonly Timer timer;
    bool sleeping;

    public Process(Chip chip, IEnumerable<double> actions)
    {
        this.chip = chip;
        this.actions = actions.GetEnumerator();
        timer = chip.NewTimer(Continue, false);
        chip.Start(timer, chip.Now);
    }

    void Continue(long due)
    {
        sleeping = false;
        if (!actions.MoveNext())
            return;
        double wait = actions.Current;
        sleeping = double.IsPositiveInfinity(wait);
        if (!sleeping)                      // a wait takes time, even if the CPU stands still
            chip.Start(timer, due + Math.Max(chip.Cycles(wait), wait > 0 ? 1 : 0));
    }

    /* Only ends an unlimited wait. */
    public void Wake()
    {
        if (sleeping)
            chip.Start(timer, chip.Now);
    }
}

/* The usual CRC-32, the same as zlib.crc32() in Python. */
static class Crc32
{
    static readonly uint[] Table = MakeTable();

    static uint[] MakeTable()
    {
        uint[] table = new uint[256];
        for (uint i = 0; i < table.Length; i++) {
            uint value = i;
            for (int bit = 0; bit < 8; bit++)
                value = (value & 1) != 0 ? value >> 1 ^ 0xEDB88320 : value >> 1;
            table[i] = value;
        }
        return table;
    }

    public static uint Of(byte[] data)
    {
        uint crc = ~0u;
        foreach (byte value in data)
            crc = crc >> 8 ^ Table[(crc ^ value) & 0xFF];
        return ~crc;
    }
}

abstract class Host
{
    protected readonly Chip Chip;
    protected readonly Options Options;
    readonly List<Request> requests;            // null: a program outside has the port
    Answer answer = new Answer();               // of the current request
    double lastByte;                            // time of the last byte in either direction

    public readonly SerialPort Port;            // only for a program outside
    public readonly List<Answer> Answers = new List<Answer>();
    public readonly PanelTiming StartBus;       // before the first request
    public int Packets, Naks;
    public readonly List<string> Control = new List<string>();      // USB control transfers

    protected Host(Chip chip, List<Request> requests)
    {
        Chip = chip;
        Options = chip.Options;
        this.requests = requests;
        if (requests == null)
            Port = new SerialPort(chip);
        StartBus = chip.Board.Panel.Timing;
    }

    protected double Time
    {
        get { return Chip.Micros(Chip.Now); }
    }

    /* The display did something the host may be waiting for. */
    public virtual void Wake() { }

    public virtual void UartReceive(byte value) { }

    /* The display has restarted or lost its power. Over the UART nobody notices. */
    public virtual void Unplugged() { }

    /* A program outside opens or closes the port. */
    public virtual void PortChanged() { }

    /* False from then on until the host has set the display up again, which it
     * does before the next request. */
    protected virtual bool IsConnected
    {
        get { return true; }
    }

    protected virtual IEnumerable<double> Connect()
    {
        yield break;
    }

    protected abstract IEnumerable<double> Send(byte[] data);

    protected void Received(params byte[] data)
    {
        if (Port != null)
            Port.Received(data);
        else
            answer.Data.AddRange(data);
        lastByte = Time;
    }

    protected IEnumerable<double> Work()
    {
        return Port != null ? ServePort() : Serve();
    }

    /* Sends what the program outside writes, piece by piece. */
    protected abstract IEnumerable<double> ServePort();

    /* A real host asks until the display answers; this one waits for it. */
    bool MayStart()
    {
        if (Options.StartMs >= 0)
            return Time >= Options.StartMs * 1000;
        return Chip.Board.IsReady() || Time > 5e6;
    }

    protected IEnumerable<double> Serve()
    {
        while (!MayStart())
            yield return 1000;
        foreach (Request request in requests) {
            while (!IsConnected)
                foreach (double wait in Connect())
                    yield return wait;
            Touch touch = Chip.Board.Touch;
            touch.Pressed = request.Pressed;
            touch.Position[0] = request.TouchA / 4095.0;
            touch.Position[1] = request.TouchB / 4095.0;
            answer = new Answer { Start = Time };
            Answers.Add(answer);
            Panel panel = Chip.Board.Panel;
            panel.Timing = answer.Bus;
            int badWindows = panel.BadWindowCount;

            foreach (double wait in Send(request.Data))
                yield return wait;
            answer.Sent = lastByte = Time;
            while (!(answer.Complete = HasWholeFrame(answer.Data))) {
                double left = lastByte + request.TimeoutMs * 1000 - Time;
                if (left <= 0 || !IsConnected)
                    break;
                yield return Math.Min(left, 5);         // looks again every 5 us
            }
            answer.Done = answer.Complete ? Math.Max(answer.Sent, lastByte) : Time;
            answer.Picture = Checksum(panel);
            answer.BadWindows = panel.BadWindowCount - badWindows;
            if (answer.Complete)
                panel.CheckIdle();
            yield return Options.Turn;
        }
        Chip.Stop();
    }

    long checkedPixels = -1;
    uint checksum;

    /* CRC-32 of the picture; only calculated again after new pixels. */
    uint Checksum(Panel panel)
    {
        if (panel.Pixels != checkedPixels) {
            checkedPixels = panel.Pixels;
            checksum = Crc32.Of(panel.PictureBytes());
        }
        return checksum;
    }

    /* 5A cmd status len_lo len_hi payload crc, with anything before it */
    static bool HasWholeFrame(List<byte> data)
    {
        int start = data.IndexOf(0x5A);
        return start >= 0 && data.Count - start >= 6
               && data.Count - start >= 6 + data[start + 3] + 256 * data[start + 4];
    }
}

/* A USB adapter on J1: its port is always there. */
class UartHost : Host
{
    readonly Process session;

    public UartHost(Chip chip, List<Request> requests) : base(chip, requests)
    {
        session = new Process(chip, Work());
        if (Port != null)
            Port.Exists = true;
    }

    public override void Wake()
    {
        session.Wake();
    }

    protected override IEnumerable<double> ServePort()
    {
        while (true) {
            while (Port.Unsent == 0)
                yield return Process.UntilWoken;
            int flushes = Port.Flushes;
            byte value = Port.Next(1)[0];
            yield return UartUnit.MicrosPerByte;
            Chip.Uart.Receive(value);
            if (Port.Flushes == flushes)
                Port.Sent(1);
        }
    }

    protected override IEnumerable<double> Send(byte[] data)
    {
        foreach (byte value in data) {
            yield return UartUnit.MicrosPerByte;
            Chip.Uart.Receive(value);
        }
    }

    public override void UartReceive(byte value)
    {
        Received(value);
    }
}

class UsbHost : Host
{
    const int BulkIn = 1, BulkOut = 2;          // endpoint numbers of the firmware
    const uint NewAddress = 5;

    readonly UsbUnit device;
    readonly Process session, listener;
    readonly Queue<IEnumerable<double>> transfers = new Queue<IEnumerable<double>>();
    uint address;
    int unplugged;                              // how many times so far
    bool configured;                            // the display is set up, the port is there
    bool sendData1, expectData1;                // data toggles of the bulk endpoints

    public UsbHost(Chip chip, List<Request> requests) : base(chip, requests)
    {
        device = chip.Usb;
        session = new Process(chip, Session());
        listener = new Process(chip, Listen());
        if (Options.UartNoise > 0)
            new Process(chip, DisturbUart());
        if (Options.ControlNoise > 0)
            new Process(chip, DisturbControl());
    }

    public override void Wake()
    {
        session.Wake();
        listener.Wake();
    }

    public override void Unplugged()
    {
        unplugged++;
        configured = false;
        address = 0;
        transfers.Clear();
        if (Port != null)
            Port.Exists = false;
    }

    /* As long as the display stays where it is. */
    IEnumerable<double> WhilePlugged(IEnumerable<double> actions)
    {
        int before = unplugged;
        foreach (double wait in actions) {
            yield return wait;
            if (unplugged != before)
                yield break;
        }
    }

    protected override bool IsConnected
    {
        get { return configured; }
    }

    static double PacketTime(int size)
    {
        return (size + 13) * 8 / 12.0;          // full speed, 13 bytes around the data
    }

    double busFree;                             // when the last packet has passed

    /* Time until a packet of this size has passed. Only one at a time is on the
     * bus: that of the other process may have to pass first. Less than 1 us is
     * our own last packet, events are up to an instruction late. */
    double Pass(int size)
    {
        double wait = busFree - Time;
        wait = (wait < 1 ? 0 : wait) + PacketTime(size);
        busFree = Time + wait;
        return wait;
    }

    /* Pause before the same packet is sent again after a NAK. The packet itself
     * takes its time again, however eager the host is. */
    double RetryPause(int size)
    {
        return Math.Max(Options.Nak - PacketTime(size), 0);
    }

    IEnumerable<double> Session()
    {
        foreach (double wait in Connect())
            yield return wait;
        foreach (double wait in Work())
            yield return wait;
    }

    protected override IEnumerable<double> Connect()
    {
        while (!device.Connected)
            yield return Process.UntilWoken;
        int before = unplugged;
        yield return 100000;                    // a hub waits until the plug sits
        if (unplugged != before)
            yield break;
        foreach (double wait in WhilePlugged(Enumerate()))
            yield return wait;
        configured = unplugged == before && handshake != Handshake.None;
        if (Port != null)
            Port.Exists = configured;
    }

    protected override IEnumerable<double> ServePort()
    {
        while (true) {
            if (!configured)
                foreach (double wait in Connect())
                    yield return wait;
            else if (transfers.Count > 0)
                foreach (double wait in WhilePlugged(transfers.Dequeue()))
                    yield return wait;
            else if (Port.Unsent == 0)
                yield return Process.UntilWoken;
            else {
                int flushes = Port.Flushes;
                byte[] data = Port.Next(Options.Packet);
                foreach (double wait in WhilePlugged(Send(data))) {
                    yield return wait;
                    if (Port.Flushes != flushes)
                        break;                  // the program does not want it sent any more
                }
                if (Port.Flushes == flushes && configured) {
                    Port.Sent(data.Length);
                    yield return Options.Gap;
                }
            }
        }
    }

    /* The driver sets the baud rate and the lines DTR and RTS, which are off. */
    public override void PortChanged()
    {
        if (configured && Port.IsOpen)
            transfers.Enqueue(Transfer(0x21, 0x20, 0, 0, 7, lineCoding));
        if (configured)
            transfers.Enqueue(Transfer(0x21, 0x22, 0, 0, 0, none));
        Wake();
    }

    /* ---- control transfers ---- */

    readonly byte[] none = new byte[0];
    readonly byte[] lineCoding = { 0x40, 0x42, 0x0F, 0x00, 0, 0, 8 };       // 1000000 baud 8N1

    /* About what Linux does with a new serial port. */
    IEnumerable<double> Enumerate()
    {
        IEnumerable<double>[] steps = {
            ResetBus(),
            Transfer(0x80, 0x06, 0x0100, 0, 64, none),                  // device descriptor
            ResetBus(),
            Transfer(0x00, 0x05, (int)NewAddress, 0, 0, none),          // set address
            Transfer(0x80, 0x06, 0x0100, 0, 18, none),
            Transfer(0x80, 0x06, 0x0600, 0, 10, none),                  // high speed? no: STALL
            Transfer(0x80, 0x06, 0x0200, 0, 9, none),                   // configuration
            Transfer(0x80, 0x06, 0x0200, 0, 255, none),
            Transfer(0x80, 0x06, 0x0300, 0, 255, none),                 // languages
            Transfer(0x80, 0x06, 0x0301, 0x0409, 255, none),            // product name
            Transfer(0x80, 0x06, 0x0307, 0x0409, 255, none),            // no such string: STALL
            Configure(),
            Transfer(0x21, 0x22, 3, 0, 0, none),                        // DTR, RTS
            Transfer(0x21, 0x20, 0, 0, 7, lineCoding),
            Transfer(0xA1, 0x21, 0, 0, 7, none),
        };
        foreach (IEnumerable<double> step in steps)
            foreach (double wait in step)
                yield return wait;
    }

    /* SET_CONFIGURATION: both ends start again with DATA0. */
    IEnumerable<double> Configure()
    {
        foreach (double wait in Transfer(0x00, 0x09, 1, 0, 0, none))
            yield return wait;
        sendData1 = expectData1 = false;
    }

    IEnumerable<double> ResetBus()
    {
        device.SetBusReset(true);
        yield return 10000;
        device.SetBusReset(false);
        address = 0;
        yield return 10000;
    }

    /* Stages: SETUP, data (if any), status in the opposite direction. The
     * report gets the request and what came of it. */
    IEnumerable<double> Transfer(int type, int request, int value, int index, int length,
                                 byte[] data)
    {
        byte[] setup = {
            (byte)type, (byte)request, (byte)value, (byte)(value >> 8),
            (byte)index, (byte)(index >> 8), (byte)length, (byte)(length >> 8),
        };
        List<byte> reply = new List<byte>();
        bool toHost = (type & 0x80) != 0, data1 = true;

        yield return Pass(setup.Length);
        handshake = device.Setup(address, setup);
        if (toHost)
            do {
                foreach (double wait in Try(() => device.Fetch(address, 0)))
                    yield return wait;
                if (handshake != Handshake.Ack)
                    break;
                CheckToggle(data1);
                data1 = !data1;
                reply.AddRange(device.Packet);
            } while (device.Packet.Length == UsbUnit.PacketSize && reply.Count < length);
        else if (data.Length > 0)
            foreach (double wait in Try(() => device.Send(address, 0, true, data, 0, data.Length)))
                yield return wait;

        if (handshake == Handshake.Ack) {
            if (toHost)
                foreach (double wait in Try(() => device.Send(address, 0, true, data, 0, 0)))
                    yield return wait;
            else {
                foreach (double wait in Try(() => device.Fetch(address, 0)))
                    yield return wait;
                if (handshake == Handshake.Ack)
                    CheckToggle(true);
            }
        }
        bool ok = handshake == Handshake.Ack;
        Control.Add(Program.Hex(setup) + " " + (ok ? Program.Hex(reply) : "STALL"));
        if (request == 5 && ok)
            address = (uint)value;
        yield return 2000;
    }

    Handshake handshake;                        // result of the last transaction

    /* Repeats a transaction as long as the display answers with NAK. A display
     * that hangs never stops doing that: with a program outside the transfer
     * then fails as on a real computer, otherwise nobody expects it. */
    IEnumerable<double> Try(Func<Handshake> transaction)
    {
        double start = Time;
        yield return Pass(0);
        while ((handshake = transaction()) == Handshake.Nak) {
            if (Port == null && Time - start > 500000)
                throw new ModelError("USB host: a control transfer gets no further");
            if (Time - start > 5e6) {
                handshake = Handshake.None;
                yield break;
            }
            yield return RetryPause(0);
            yield return Pass(0);
        }
        if (handshake == Handshake.None)
            throw new ModelError("USB host: no answer from address " + address);
    }

    void CheckToggle(bool data1)
    {
        if (device.PacketIsData1 != data1)
            throw new ModelError("USB host: wrong data toggle, a real host drops this packet");
    }

    /* ---- the serial port ---- */

    protected override IEnumerable<double> Send(byte[] data)
    {
        for (int sent = 0; sent < data.Length; ) {
            int size = Math.Min(Options.Packet, data.Length - sent);
            Packets++;
            if (Options.Empty > 0 && Packets % Options.Empty == 0)
                size = 0;
            int copies = Options.Repeat > 0 && Packets % Options.Repeat == 0 ? 2 : 1;
            for (; copies > 0; copies--) {      // the second one only if our host missed the ACK
                yield return sent > 0 ? Options.Gap : 0;
                yield return Pass(size);
                if (!configured)
                    yield break;                // the rest of the request is lost
                handshake = device.Send(address, BulkOut, sendData1, data, sent, size);
                while (handshake == Handshake.Nak) {
                    Naks++;
                    yield return RetryPause(size);
                    yield return Pass(size);
                    if (!configured)
                        yield break;
                    handshake = device.Send(address, BulkOut, sendData1, data, sent, size);
                }
                if (handshake != Handshake.Ack)
                    throw new ModelError("USB host: the bulk endpoint answers " + handshake);
            }
            sendData1 = !sendData1;
            sent += size;
            if (Packets == Options.ResetAfter || Packets == Options.ConfigureAfter) {
                foreach (double wait in Packets == Options.ResetAfter ? Enumerate() : Configure())
                    yield return wait;
                yield break;                    // the rest of the request is lost
            }
        }
    }

    /* Bytes on J1 while the host uses USB, as fast as the UART can. Nobody
     * should do that; the display has to survive it. */
    IEnumerable<double> DisturbUart()
    {
        while (Packets == 0)
            yield return 100;
        for (int i = 0; i < Options.UartNoise; i++) {
            yield return UartUnit.MicrosPerByte;
            Chip.Uart.Receive((byte)i);
        }
    }

    /* Other programs look at the display while the pictures come: they read the
     * descriptors, which takes the firmware longest, and open the port. */
    IEnumerable<double> DisturbControl()
    {
        while (Packets == 0)
            yield return 100;
        for (int i = 0; i < Options.ControlNoise; i++)
            foreach (double wait in i % 2 == 0 ? Transfer(0x80, 0x06, 0x0200, 0, 255, none)
                                               : Transfer(0x21, 0x20, 0, 0, 7, lineCoding))
                yield return wait;
    }

    /* Runs next to the session: fetches every packet the display offers. */
    IEnumerable<double> Listen()
    {
        while (true) {
            while (!device.HasPacket(BulkIn) || Port != null && !Port.IsOpen)
                yield return Process.UntilWoken;
            yield return Options.Fetch;
            if (!configured || Port != null && !Port.IsOpen
                || device.Fetch(address, BulkIn) != Handshake.Ack)
                continue;                       // the display took it back or restarts
            CheckToggle(expectData1);
            expectData1 = !expectData1;
            Received(device.Packet);
        }
    }
}

}
