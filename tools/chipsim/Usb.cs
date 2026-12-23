/* The USB device controller, seen from both sides: registers for the
 * firmware, transactions for the host.
 *
 * This file may be distributed under the terms of the GNU GPLv3 license.
 */
using System;

namespace ChipSim
{

enum Handshake { None, Ack, Nak, Stall }

class UsbUnit : Peripheral
{
    public const int PacketSize = 64;
    const int Irq = 23, Endpoints = 6;
    const uint InterruptEnable = 0x00, InterruptStatus = 0x04, FunctionAddress = 0x08,
               EndpointStatus = 0x0C, Attributes = 0x10, Attached = 0x14, SetupSegment = 0x18,
               FirstEndpoint = 0x20, ForceSe0 = 0x90, Buffer = 0x100, BufferSize = 0x200;
    const uint BusEvent = 1, UsbEvent = 2, SetupEvent = 1u << 31, EndpointEvents = 0x3Fu << 16;
    const uint BusReset = 1, Working = 0x390;       // PHY, controller, pull-up, PHY power
    const uint ByteAccess = 1u << 10;
    const uint In = 2, Out = 1;                     // endpoint state in CFG
    const uint Data1 = 1u << 7, SetupClearsStall = 1u << 9;

    class Endpoint
    {
        public uint Segment, Size, Config;
        public bool Ready, Stalled;                 // armed for one packet; answers STALL

        public bool Is(int number, uint state)
        {
            return (Config & 15) == number && (Config >> 5 & 3) == state;
        }
    }

    readonly Endpoint[] endpoints = new Endpoint[Endpoints];
    readonly byte[] buffer = new byte[BufferSize];
    uint enabled, status, address, results, attributes, setupSegment;
    bool forceSe0;

    /* What the last IN transaction delivered. */
    public byte[] Packet = new byte[0];
    public bool PacketIsData1;

    public UsbUnit(Chip chip) : base(chip, "USB", 0x40060000, 27) { }

    public override void Reset()
    {
        for (int i = 0; i < Endpoints; i++)
            endpoints[i] = new Endpoint();
        enabled = status = address = results = setupSegment = 0;
        attributes = 0x40;
        forceSe0 = true;
        UpdateLine();
    }

    /* ---- the host's side ---- */

    /* The pull-up on D+ tells the host that a device is there. */
    public bool Connected
    {
        get { return Running && !forceSe0 && (attributes & Working) == Working; }
    }

    public void SetBusReset(bool active)
    {
        attributes = active ? attributes | BusReset : attributes & ~BusReset;
        if (active)
            Raise(BusEvent);
    }

    /* Is a packet for the host waiting? */
    public bool HasPacket(int number)
    {
        Endpoint endpoint = Find(number, In);
        return endpoint != null && endpoint.Ready;
    }

    /* A SETUP packet: the controller always takes it, on endpoint 0. */
    public Handshake Setup(uint device, byte[] packet)
    {
        CheckClock();
        if (device != address || Find(0, Out) == null)
            return Handshake.None;
        packet.CopyTo(buffer, setupSegment);
        foreach (Endpoint endpoint in endpoints)
            if ((endpoint.Config & 15) == 0 && (endpoint.Config & SetupClearsStall) != 0)
                endpoint.Stalled = false;
        SetResult(Find(0, Out), 3);
        Raise(SetupEvent);
        return Handshake.Ack;
    }

    public Handshake Send(uint device, int number, bool data1, byte[] data, int start, int size)
    {
        CheckClock();
        Endpoint endpoint = Find(number, Out);
        if (device != address || endpoint == null)
            return Handshake.None;
        if (endpoint.Stalled)
            return Handshake.Stall;
        if (!endpoint.Ready)
            return Handshake.Nak;
        if (size > endpoint.Size)
            throw new ModelError("USB packet of " + size + " bytes, but the endpoint takes "
                                 + endpoint.Size);
        Array.Copy(data, start, buffer, endpoint.Segment, size);
        endpoint.Size = (uint)size;
        endpoint.Ready = false;
        SetResult(endpoint, data1 ? 6u : 2u);
        RaiseFor(endpoint);
        return Handshake.Ack;
    }

    public Handshake Fetch(uint device, int number)
    {
        CheckClock();
        Endpoint endpoint = Find(number, In);
        if (device != address || endpoint == null)
            return Handshake.None;
        if (endpoint.Stalled)
            return Handshake.Stall;
        if (!endpoint.Ready)
            return Handshake.Nak;
        Packet = new byte[endpoint.Size];
        Array.Copy(buffer, endpoint.Segment, Packet, 0, Packet.Length);
        PacketIsData1 = (endpoint.Config & Data1) != 0;
        endpoint.Config ^= Data1;                   // the controller toggles it itself
        endpoint.Ready = false;
        SetResult(endpoint, 0);
        RaiseFor(endpoint);
        return Handshake.Ack;
    }

    void CheckClock()
    {
        if (Math.Abs(Chip.Sys.UsbClock / 48e6 - 1) > 0.0025)
            throw new ModelError("USB does not get its 48 MHz clock");
    }

    Endpoint Find(int number, uint state)
    {
        foreach (Endpoint endpoint in endpoints)
            if (endpoint.Is(number, state))
                return endpoint;
        return null;
    }

    /* ---- events and interrupt ---- */

    void SetResult(Endpoint endpoint, uint result)
    {
        int shift = 8 + 3 * Array.IndexOf(endpoints, endpoint);
        results = results & ~(7u << shift) | result << shift;
    }

    void RaiseFor(Endpoint endpoint)
    {
        Raise(1u << 16 + Array.IndexOf(endpoints, endpoint));
    }

    void Raise(uint events)
    {
        status |= events;
        UpdateLine();
    }

    /* The "USB event" bit just sums up the endpoint and SETUP events. */
    uint Status
    {
        get { return status | ((status & (SetupEvent | EndpointEvents)) != 0 ? UsbEvent : 0); }
    }

    void ClearEvents(uint events)
    {
        if ((events & UsbEvent) != 0)
            events |= SetupEvent | EndpointEvents;
        status &= ~events;
        UpdateLine();
    }

    void UpdateLine()
    {
        Chip.Core.SetLine(Irq, (Status & enabled) != 0);
    }

    /* ---- registers ---- */

    public override uint Read(uint offset)
    {
        switch (offset) {
        case InterruptEnable: return enabled;
        case InterruptStatus: return Status;
        case FunctionAddress: return address;
        case EndpointStatus: return results;
        case Attributes: return attributes;
        case Attached: return Chip.Options.Uart ? 0u : 1;
        case SetupSegment: return setupSegment;
        case ForceSe0: return forceSe0 ? 1u : 0;
        }
        Endpoint endpoint = At(offset);
        switch (offset & 15) {
        case 0x0: return endpoint.Segment;
        case 0x4: return endpoint.Size;
        case 0x8: return endpoint.Config;
        default: return endpoint.Stalled ? 2u : 0;
        }
    }

    public override void Write(uint offset, uint value)
    {
        bool before = Connected;
        switch (offset) {
        case InterruptEnable:
            Refuse(offset, value & ~0xFu);              // events for NAK, wake-up
            enabled = value;
            UpdateLine();
            break;
        case InterruptStatus: ClearEvents(value); break;
        case FunctionAddress: address = value & 0x7F; break;
        case Attributes:
            Refuse(offset, value & ~0x7DFu);            // remote wake-up
            attributes = value & ~15u | attributes & 15;
            break;
        case SetupSegment: setupSegment = value & 0x1F8; break;
        case ForceSe0: forceSe0 = (value & 1) != 0; break;
        default: WriteEndpoint(At(offset), offset, value); break;
        }
        if (Connected != before)
            Chip.Host.Wake();
    }

    void WriteEndpoint(Endpoint endpoint, uint offset, uint value)
    {
        switch (offset & 15) {
        case 0x0: endpoint.Segment = value & 0x1F8; break;
        case 0x4:                                   // writing the size arms the endpoint
            endpoint.Size = value & 0x1FF;
            endpoint.Ready = true;
            Chip.Host.Wake();
            break;
        case 0x8:
            Refuse(offset, value & ~0x2EFu);            // isochronous endpoints
            endpoint.Config = value;
            break;
        default:
            endpoint.Stalled = (value & 2) != 0;
            if ((value & 1) != 0)
                endpoint.Ready = false;
            break;
        }
    }

    Endpoint At(uint offset)
    {
        if (offset < FirstEndpoint || offset >= FirstEndpoint + 16 * Endpoints || offset % 4 != 0)
            throw offset >= Buffer ? WrongSize(offset) : Unknown(offset);
        return endpoints[(offset - FirstEndpoint) / 16];
    }

    public override uint ReadByte(uint offset)
    {
        return buffer[BufferIndex(offset)];
    }

    public override void WriteByte(uint offset, uint value)
    {
        buffer[BufferIndex(offset)] = (byte)value;
    }

    uint BufferIndex(uint offset)
    {
        if (offset < Buffer || offset >= Buffer + BufferSize || (attributes & ByteAccess) == 0)
            throw WrongSize(offset);
        return offset - Buffer;
    }
}

}
