/* The Cortex-M0 core: ARMv6-M instructions and how many cycles they take.
 *
 * This file may be distributed under the terms of the GNU GPLv3 license.
 */
using System;

namespace ChipSim
{

enum Op : byte
{
    Undefined,
    /* r[D] = r[N] op (r[M] + Imm), sets the flags */
    Add, Adc, Sub, Sbc, And, Orr, Eor, Bic, Mul, Lsl, Lsr, Asr, Ror,
    /* r[D] = r[M] + Imm (Mvn: inverted), sets the flags */
    Mov, Mvn,
    /* r[D] = r[N] + r[M] + Imm, leaves the flags alone */
    Move,
    /* r[D] = part of r[M] */
    Sxth, Sxtb, Uxth, Uxtb, Rev, Rev16, Revsh,
    /* memory at r[N] + r[M] + Imm */
    LoadWord, LoadHalf, LoadByte, LoadSignedHalf, LoadSignedByte,
    StoreWord, StoreHalf, StoreByte,
    /* the registers whose bits are set in Imm */
    LoadMany, StoreMany, Push, Pop,
    /* to the address Imm */
    Branch, BranchIf, Call,
    /* to the address r[M] + Imm */
    MoveToPc, BranchExchange, CallRegister,
    Nop, Barrier, EnableInterrupts, DisableInterrupts, ReadSpecial, WriteSpecial,
}

/* One decoded instruction. */
sealed class Instruction
{
    public readonly Op Op;
    public readonly int D, N, M;
    public readonly uint Imm;
    public readonly uint Size;      // 2 or 4 bytes

    public Instruction(Op op, int d, int n, int m, uint imm, uint size = 2)
    {
        Op = op;
        D = d;
        N = n;
        M = m;
        Imm = imm;
        Size = size;
    }
}

/* Two more "registers" keep the number of operations small: one that is always
 * zero, and one that takes results nobody wants (CMP is a SUB into it). */
static class Decoder
{
    public const int Sp = 13, Lr = 14, Pc = 15, Zero = 16, Discard = 17, RegisterCount = 18;

    /* next is the halfword after code, for the few 32 bit instructions. */
    public static Instruction Decode(uint address, uint code, uint next)
    {
        int low = (int)code & 7, middle = (int)code >> 3 & 7, high = (int)code >> 6 & 7;
        int top = (int)code >> 8 & 7;
        uint imm5 = code >> 6 & 31, imm8 = code & 255;
        uint pcRelative = (address + 4 & ~3u) + imm8 * 4;

        switch (code >> 11) {
        case 0x00:
            return imm5 == 0 ? new Instruction(Op.Mov, low, Zero, middle, 0)
                             : new Instruction(Op.Lsl, low, middle, Zero, imm5);
        case 0x01: return new Instruction(Op.Lsr, low, middle, Zero, imm5 == 0 ? 32 : imm5);
        case 0x02: return new Instruction(Op.Asr, low, middle, Zero, imm5 == 0 ? 32 : imm5);
        case 0x03: {
            Op op = (code & 0x200) != 0 ? Op.Sub : Op.Add;
            return (code & 0x400) != 0 ? new Instruction(op, low, middle, Zero, (uint)high)
                                       : new Instruction(op, low, middle, high, 0);
        }
        case 0x04: return new Instruction(Op.Mov, top, Zero, Zero, imm8);
        case 0x05: return new Instruction(Op.Sub, Discard, top, Zero, imm8);
        case 0x06: return new Instruction(Op.Add, top, top, Zero, imm8);
        case 0x07: return new Instruction(Op.Sub, top, top, Zero, imm8);
        case 0x08:
            return (code & 0x400) == 0 ? Arithmetic(code) : HighRegisters(address, code);
        case 0x09: return new Instruction(Op.LoadWord, top, Zero, Zero, pcRelative);
        case 0x0A:
        case 0x0B: return new Instruction(IndexedAccess[code >> 9 & 7], low, middle, high, 0);
        case 0x0C: return new Instruction(Op.StoreWord, low, middle, Zero, imm5 * 4);
        case 0x0D: return new Instruction(Op.LoadWord, low, middle, Zero, imm5 * 4);
        case 0x0E: return new Instruction(Op.StoreByte, low, middle, Zero, imm5);
        case 0x0F: return new Instruction(Op.LoadByte, low, middle, Zero, imm5);
        case 0x10: return new Instruction(Op.StoreHalf, low, middle, Zero, imm5 * 2);
        case 0x11: return new Instruction(Op.LoadHalf, low, middle, Zero, imm5 * 2);
        case 0x12: return new Instruction(Op.StoreWord, top, Sp, Zero, imm8 * 4);
        case 0x13: return new Instruction(Op.LoadWord, top, Sp, Zero, imm8 * 4);
        case 0x14: return new Instruction(Op.Move, top, Zero, Zero, pcRelative);
        case 0x15: return new Instruction(Op.Move, top, Sp, Zero, imm8 * 4);
        case 0x16:
        case 0x17: return Miscellaneous(code);
        case 0x18: return Many(Op.StoreMany, top, imm8, code);
        case 0x19: return Many(Op.LoadMany, top, imm8, code);
        case 0x1A:
        case 0x1B: {
            int condition = (int)code >> 8 & 15;
            if (condition >= 14)        // UDF, SVC
                return Undefined(code);
            return new Instruction(Op.BranchIf, condition, Zero, Zero,
                                   address + 4 + (uint)((sbyte)imm8 * 2));
        }
        case 0x1C:
            return new Instruction(Op.Branch, Discard, Zero, Zero,
                                   address + 4 + (uint)((int)(code << 21) >> 20));
        case 0x1E: return Long(address, code, next);
        default: return Undefined(code);
        }
    }

    static Instruction Undefined(uint code)
    {
        return new Instruction(Op.Undefined, Discard, Zero, Zero, code);
    }

    static readonly Op[] IndexedAccess = {
        Op.StoreWord, Op.StoreHalf, Op.StoreByte, Op.LoadSignedByte,
        Op.LoadWord, Op.LoadHalf, Op.LoadByte, Op.LoadSignedHalf,
    };

    /* TST, CMP and CMN are AND, SUB and ADD without a result, RSB is SUB from 0. */
    static readonly Op[] TwoRegisters = {
        Op.And, Op.Eor, Op.Lsl, Op.Lsr, Op.Asr, Op.Adc, Op.Sbc, Op.Ror,
        Op.And, Op.Sub, Op.Sub, Op.Add, Op.Orr, Op.Mul, Op.Bic, Op.Mvn,
    };

    static Instruction Arithmetic(uint code)
    {
        uint index = code >> 6 & 15;
        int low = (int)code & 7, middle = (int)code >> 3 & 7;
        int d = index == 8 || index == 10 || index == 11 ? Discard : low;
        return new Instruction(TwoRegisters[index], d, index == 9 ? Zero : low, middle, 0);
    }

    static Instruction HighRegisters(uint address, uint code)
    {
        int d = (int)(code & 7 | code >> 4 & 8), m = (int)code >> 3 & 15;
        uint imm = 0;
        if (m == Pc) {                  // the PC reads as the address + 4
            m = Zero;
            imm = address + 4;
        }
        switch (code >> 8 & 3) {
        case 0:
            if (d == Pc)
                return new Instruction(Op.MoveToPc, Discard, Zero, m, imm + address + 4);
            return new Instruction(Op.Move, d, d, m, imm);
        case 1:
            return d == Pc ? Undefined(code) : new Instruction(Op.Sub, Discard, d, m, imm);
        case 2:
            if (d == Pc)
                return new Instruction(Op.MoveToPc, Discard, Zero, m, imm);
            return new Instruction(Op.Move, d, Zero, m, imm);
        default:
            return new Instruction((code & 0x80) != 0 ? Op.CallRegister : Op.BranchExchange,
                                   Discard, Zero, m, imm);
        }
    }

    static Instruction Many(Op op, int n, uint list, uint code)
    {
        return list == 0 ? Undefined(code) : new Instruction(op, Discard, n, Zero, list);
    }

    static Instruction Miscellaneous(uint code)
    {
        int low = (int)code & 7, middle = (int)code >> 3 & 7;
        uint list = code & 0xFF;

        switch (code >> 8 & 15) {
        case 0x0: {                     // ADD SP, SUB SP
            uint amount = (code & 127) * 4;
            return new Instruction(Op.Move, Sp, Sp, Zero,
                                   (code & 128) != 0 ? 0 - amount : amount);
        }
        case 0x2: {
            Op[] extend = { Op.Sxth, Op.Sxtb, Op.Uxth, Op.Uxtb };
            return new Instruction(extend[code >> 6 & 3], low, Zero, middle, 0);
        }
        case 0x4: return Many(Op.Push, Sp, list, code);
        case 0x5: return Many(Op.Push, Sp, list | 1u << Lr, code);
        case 0xC: return Many(Op.Pop, Sp, list, code);
        case 0xD: return Many(Op.Pop, Sp, list | 1u << Pc, code);
        case 0x6:
            if (code == 0xB662)
                return new Instruction(Op.EnableInterrupts, Discard, Zero, Zero, 0);
            if (code == 0xB672)
                return new Instruction(Op.DisableInterrupts, Discard, Zero, Zero, 0);
            break;
        case 0xA:
            switch (code >> 6 & 3) {
            case 0: return new Instruction(Op.Rev, low, Zero, middle, 0);
            case 1: return new Instruction(Op.Rev16, low, Zero, middle, 0);
            case 3: return new Instruction(Op.Revsh, low, Zero, middle, 0);
            }
            break;
        case 0xF:                       // not WFI, WFE, SEV: nobody uses them yet
            if (code == 0xBF00 || code == 0xBF10)
                return new Instruction(Op.Nop, Discard, Zero, Zero, 0);
            break;
        }
        return Undefined(code);         // also BKPT: there is no debugger
    }

    static Instruction Long(uint address, uint code, uint next)
    {
        if ((next & 0xD000) == 0xD000) {
            uint sign = code >> 10 & 1;
            uint i1 = ~(next >> 13 ^ sign) & 1, i2 = ~(next >> 11 ^ sign) & 1;
            uint offset = (0 - sign) << 24 | i1 << 23 | i2 << 22
                          | (code & 0x3FF) << 12 | (next & 0x7FF) << 1;
            return new Instruction(Op.Call, Discard, Zero, Zero, address + 4 + offset, 4);
        }
        if (code == 0xF3BF && (next == 0x8F4F || next == 0x8F5F || next == 0x8F6F))
            return new Instruction(Op.Barrier, Discard, Zero, Zero, 0, 4);
        if (code == 0xF3EF && (next & 0xF000) == 0x8000)
            return new Instruction(Op.ReadSpecial, (int)next >> 8 & 15, Zero, Zero, next & 255, 4);
        if ((code & 0xFFF0) == 0xF380 && (next & 0xFF00) == 0x8800)
            return new Instruction(Op.WriteSpecial, Discard, Zero, (int)code & 15, next & 255, 4);
        return Undefined(code << 16 | next);
    }
}

class Cpu
{
    const int Sp = Decoder.Sp, Lr = Decoder.Lr;
    const uint NoWord = uint.MaxValue;
    const uint ReturnToHandler = 0xFFFFFFF1, ReturnToMain = 0xFFFFFFF9;

    readonly Chip chip;
    readonly int flashWait, jumpWait;
    readonly Instruction[] code = new Instruction[Chip.FlashSize / 2];
    readonly uint[] r = new uint[Decoder.RegisterCount];
    uint pc;                            // the next instruction
    uint fetched = NoWord;              // flash word the last instruction came from
    uint result;                        // N and Z follow from the last result
    bool carry, overflow;
    bool masked;                        // PRIMASK
    int exception;                      // number of the running exception, 0 = main program

    public uint Address;                // of the current instruction
    public uint StackLow = uint.MaxValue;       // lowest stack pointer so far
    public bool LockedUp;               // a fault inside the handler for faults
    public long LongestBlocked;         // most cycles in a row in which an interrupt had to wait
    long blockedFrom;
    public bool CheckInterrupts;        // something changed that could let one in
    public readonly long[] Profile;     // cycles per halfword of the firmware, if wanted

    /* A loop that waits for something, see RoundEnds() */
    const int LongestRound = 2000;      // cycles
    readonly bool everyRound;
    public bool Changed;                // something is not as it was when this round began
    uint loop = NoWord;                 // where the loop begins
    bool roundKnown;                    // the state at the beginning of this round is known:
    long roundStart;
    uint roundStatus;
    readonly uint[] roundRegisters = new uint[Decoder.RegisterCount];

    public Cpu(Chip chip)
    {
        this.chip = chip;
        flashWait = chip.Options.FlashWait;
        jumpWait = chip.Options.JumpWait;
        everyRound = chip.Options.EveryRound || chip.Options.Profile;
        if (chip.Options.Profile)
            Profile = new long[Chip.FlashSize / 2];
    }

    /* The memory with the program may be another one now, or changed. */
    public void Reset()
    {
        Array.Clear(code, 0, code.Length);
        exception = 0;
        masked = LockedUp = CheckInterrupts = false;
        SetStack(chip.Vector(0));
        BranchExchange(chip.Vector(1));
    }

    void SetStack(uint value)
    {
        r[Sp] = value;
        StackLow = Math.Min(StackLow, value);
    }

    /* ---- jumps ---- */

    void Jump(uint target)
    {
        pc = target & ~1u;
        fetched = NoWord;
        chip.Now += jumpWait;
    }

    /* After each jump back. A round that changes nothing and ends as it began
     * would do the same again until the next event, so most of a long wait can
     * be left out. The result is the same to the cycle. */
    void RoundEnds()
    {
        if (everyRound)
            return;
        if (pc != loop && chip.Now - roundStart < LongestRound)
            return;                     // a jump inside of the round
        bool steady = pc == loop && !Changed;
        loop = pc;
        Changed = false;
        if (!steady) {
            roundKnown = false;
            roundStart = chip.Now;
            return;
        }
        uint status = Flags() | (uint)exception | (masked ? 1u << 6 : 0);
        bool same = roundKnown && status == roundStatus;
        for (int i = 0; i < r.Length; i++) {
            same &= r[i] == roundRegisters[i];
            roundRegisters[i] = r[i];
        }
        if (same) {
            long skipped = chip.SkipRounds(chip.Now - roundStart);
            if (blockedFrom >= roundStart)
                blockedFrom += skipped;
        }
        roundKnown = true;
        roundStatus = status;
        roundStart = chip.Now;
    }

    /* The next instruction is an ISB. */
    public bool BarrierFollows
    {
        get {
            return chip.HasCode(pc + 2) && chip.FlashHalfword(pc) == 0xF3BF
                   && chip.FlashHalfword(pc + 2) == 0x8F6F;
        }
    }

    void BranchExchange(uint target)
    {
        if (exception != 0 && target >= 0xF0000000)
            LeaveException(target);
        else if ((target & 1) == 0)
            throw new HardFault("jump to " + Chip.Hex(target) + " without the Thumb bit");
        else
            Jump(target);
    }

    void Fetch(uint address)
    {
        if (address >> 2 != fetched) {
            fetched = address >> 2;
            chip.Now += flashWait;
        }
    }

    Instruction Decode(uint address)
    {
        if (address - Chip.SramBase < Chip.SramSize)
            throw new ModelError("code in the SRAM is not modelled");
        if (!chip.HasCode(address))
            throw new HardFault("jump to " + Chip.Hex(address) + ", where no code is");
        uint next = chip.HasCode(address + 2) ? chip.FlashHalfword(address + 2) : 0;
        return code[address >> 1] = Decoder.Decode(address, chip.FlashHalfword(address), next);
    }

    /* ---- exceptions ---- */

    /* Notes how long interrupts have to wait: for a handler to end or for the
     * main program to allow them again. */
    void SetBlocking(bool newMasked, int newException)
    {
        bool before = masked || exception != 0, after = newMasked || newException != 0;
        masked = newMasked;
        exception = newException;
        if (after && !before)
            blockedFrom = chip.Now;
        else if (before && !after)
            LongestBlocked = Math.Max(LongestBlocked, chip.Now - blockedFrom);
    }

    public bool Interruptible
    {
        get { return chip.Core.MayInterrupt(exception, masked); }
    }

    void TakeInterrupt()
    {
        int next = chip.Core.Next(exception, masked);
        if (next == 0)
            CheckInterrupts = false;
        else
            Enter(next);
    }

    void Enter(int next)
    {
        chip.Core.Acknowledge(next);
        LockedUp = false;

        uint status = Flags() | (r[Sp] & 4) << 7 | (uint)exception;     // bit 9: SP was odd
        uint[] frame = { r[0], r[1], r[2], r[3], r[12], r[Lr], pc, status };
        SetStack((r[Sp] - 32) & ~7u);
        for (uint i = 0; i < frame.Length; i++)
            chip.Write(r[Sp] + 4 * i, frame[i], 4);
        r[Lr] = exception == 0 ? ReturnToMain : ReturnToHandler;
        SetBlocking(masked, next);
        chip.Now += 16;
        BranchExchange(chip.Vector(next));
    }

    /* The instruction at Address cannot be executed. */
    public void Fault()
    {
        LockedUp = true;
        if (exception == CoreUnit.Nmi || exception == CoreUnit.Fault)
            return;
        pc = Address;
        try {
            Enter(CoreUnit.Fault);
        } catch (HardFault) {           // no stack, no handler
            SetBlocking(masked, CoreUnit.Fault);
            LockedUp = true;
        }
    }

    /* Instead of Step() while the CPU is locked up: only the NMI or a reset
     * gets it out of there. */
    public void StandStill(long until)
    {
        if (CheckInterrupts)
            TakeInterrupt();
        else
            chip.Now = Math.Max(chip.Now, until);
    }

    void LeaveException(uint target)
    {
        if (target != ReturnToMain && target != ReturnToHandler)
            throw new HardFault("exception return with " + Chip.Hex(target));
        uint[] frame = new uint[8];
        for (uint i = 0; i < frame.Length; i++)
            frame[i] = chip.Read(r[Sp] + 4 * i, 4);
        for (int i = 0; i < 4; i++)
            r[i] = frame[i];
        r[12] = frame[4];
        r[Lr] = frame[5];
        uint status = frame[7];
        r[Sp] += 32 + (status >> 7 & 4);
        SetFlags(status);
        chip.Core.Finished(exception);
        chip.Now += 10;
        SetBlocking(masked, (int)(status & 0x3F));
        CheckInterrupts = true;
        Jump(frame[6]);
    }

    /* ---- flags ---- */

    uint Flags()
    {
        return (result & 1u << 31) | (result == 0 ? 1u << 30 : 0)
               | (carry ? 1u << 29 : 0) | (overflow ? 1u << 28 : 0) | 1u << 24;
    }

    void SetFlags(uint status)
    {
        result = (status & 1u << 30) != 0 ? 0 : status & 1u << 31 | 1;
        carry = (status & 1u << 29) != 0;
        overflow = (status & 1u << 28) != 0;
    }

    bool Holds(int condition)
    {
        bool negative = (int)result < 0, zero = result == 0;
        switch (condition) {
        case 0: return zero;                                // EQ
        case 1: return !zero;                               // NE
        case 2: return carry;                               // CS, HS
        case 3: return !carry;                              // CC, LO
        case 4: return negative;                            // MI
        case 5: return !negative;                           // PL
        case 6: return overflow;                            // VS
        case 7: return !overflow;                           // VC
        case 8: return carry && !zero;                      // HI
        case 9: return !carry || zero;                      // LS
        case 10: return negative == overflow;               // GE
        case 11: return negative != overflow;               // LT
        case 12: return !zero && negative == overflow;      // GT
        default: return zero || negative != overflow;       // LE
        }
    }

    /* a + b + carryIn; subtraction is a + ~b + 1, with "no borrow" as carry. */
    uint Sum(uint a, uint b, uint carryIn)
    {
        ulong sum = (ulong)a + b + carryIn;
        result = (uint)sum;
        carry = sum >> 32 != 0;
        overflow = ((a ^ result) & (b ^ result)) >> 31 != 0;
        return result;
    }

    /* Shifts by 0 to 255. By 0, nothing changes, not even the carry. */
    uint ShiftLeft(uint value, uint n)
    {
        if (n != 0) {
            carry = n <= 32 && (value >> (int)(32 - n) & 1) != 0;
            value = n < 32 ? value << (int)n : 0;
        }
        return result = value;
    }

    uint ShiftRight(uint value, uint n, bool arithmetic)
    {
        uint sign = arithmetic && (int)value < 0 ? uint.MaxValue : 0;
        if (n > 32) {
            carry = sign != 0;
            value = sign;
        } else if (n != 0) {
            carry = (value >> (int)(n - 1) & 1) != 0;
            value = n == 32 ? sign : value >> (int)n | (sign != 0 ? sign << (int)(32 - n) : 0);
        }
        return result = value;
    }

    uint RotateRight(uint value, uint n)
    {
        if (n != 0) {
            if ((n & 31) != 0)
                value = value >> (int)(n & 31) | value << (int)(32 - (n & 31));
            carry = (int)value < 0;
        }
        return result = value;
    }

    /* ---- registers from and to the stack or a table ---- */

    uint StoreList(uint address, uint list)
    {
        for (int i = 0; list != 0; i++, list >>= 1)
            if ((list & 1) != 0) {
                chip.Now += 1;
                chip.Write(address, r[i], 4);
                address += 4;
            }
        return address;
    }

    uint LoadList(uint address, uint list)
    {
        for (int i = 0; list != 0; i++, list >>= 1)
            if ((list & 1) != 0) {
                chip.Now += 1;
                r[i] = chip.Read(address, 4);
                address += 4;
            }
        return address;
    }

    static uint Count(uint list)
    {
        uint count = 0;
        for (; list != 0; list &= list - 1)
            count++;
        return count;
    }

    /* ---- one instruction ----
     * Every instruction takes at least one cycle; what it takes on top stands
     * in its case, before the access, so that a store reaches the pins at the
     * end of its last cycle. The memory adds its wait states itself. */

    public void Step()
    {
        if (CheckInterrupts)
            TakeInterrupt();
        uint address = Address = pc;
        Instruction i = (address < Chip.FlashSize ? code[address >> 1] : null) ?? Decode(address);
        long start = chip.Now;
        Fetch(address);
        pc = address + i.Size;
        chip.Now += 1;

        switch (i.Op) {
        case Op.Add: r[i.D] = Sum(r[i.N], r[i.M] + i.Imm, 0); break;
        case Op.Adc: r[i.D] = Sum(r[i.N], r[i.M], carry ? 1u : 0); break;
        case Op.Sub: r[i.D] = Sum(r[i.N], ~(r[i.M] + i.Imm), 1); break;
        case Op.Sbc: r[i.D] = Sum(r[i.N], ~r[i.M], carry ? 1u : 0); break;
        case Op.And: r[i.D] = result = r[i.N] & r[i.M]; break;
        case Op.Orr: r[i.D] = result = r[i.N] | r[i.M]; break;
        case Op.Eor: r[i.D] = result = r[i.N] ^ r[i.M]; break;
        case Op.Bic: r[i.D] = result = r[i.N] & ~r[i.M]; break;
        case Op.Mul: r[i.D] = result = r[i.N] * r[i.M]; break;
        case Op.Mov: r[i.D] = result = r[i.M] + i.Imm; break;
        case Op.Mvn: r[i.D] = result = ~r[i.M]; break;
        case Op.Lsl: r[i.D] = ShiftLeft(r[i.N], r[i.M] + i.Imm & 255); break;
        case Op.Lsr: r[i.D] = ShiftRight(r[i.N], r[i.M] + i.Imm & 255, false); break;
        case Op.Asr: r[i.D] = ShiftRight(r[i.N], r[i.M] + i.Imm & 255, true); break;
        case Op.Ror: r[i.D] = RotateRight(r[i.N], r[i.M] & 255); break;

        case Op.Move:
            if (i.D == Sp)
                SetStack(r[i.N] + r[i.M] + i.Imm);
            else
                r[i.D] = r[i.N] + r[i.M] + i.Imm;
            break;
        case Op.Sxth: r[i.D] = (uint)(short)r[i.M]; break;
        case Op.Sxtb: r[i.D] = (uint)(sbyte)r[i.M]; break;
        case Op.Uxth: r[i.D] = (ushort)r[i.M]; break;
        case Op.Uxtb: r[i.D] = (byte)r[i.M]; break;
        case Op.Rev: r[i.D] = Swap(r[i.M]) >> 16 | Swap(r[i.M]) << 16; break;
        case Op.Rev16: r[i.D] = Swap(r[i.M]); break;
        case Op.Revsh: r[i.D] = (uint)(short)Swap(r[i.M]); break;

        case Op.LoadWord:
            chip.Now += 1;
            r[i.D] = chip.Read(r[i.N] + r[i.M] + i.Imm, 4);
            break;
        case Op.LoadHalf:
            chip.Now += 1;
            r[i.D] = chip.Read(r[i.N] + r[i.M] + i.Imm, 2);
            break;
        case Op.LoadByte:
            chip.Now += 1;
            r[i.D] = chip.Read(r[i.N] + r[i.M] + i.Imm, 1);
            break;
        case Op.LoadSignedHalf:
            chip.Now += 1;
            r[i.D] = (uint)(short)chip.Read(r[i.N] + r[i.M] + i.Imm, 2);
            break;
        case Op.LoadSignedByte:
            chip.Now += 1;
            r[i.D] = (uint)(sbyte)chip.Read(r[i.N] + r[i.M] + i.Imm, 1);
            break;
        case Op.StoreWord:
            chip.Now += 1;
            chip.Write(r[i.N] + r[i.M] + i.Imm, r[i.D], 4);
            break;
        case Op.StoreHalf:
            chip.Now += 1;
            chip.Write(r[i.N] + r[i.M] + i.Imm, r[i.D] & 0xFFFF, 2);
            break;
        case Op.StoreByte:
            chip.Now += 1;
            chip.Write(r[i.N] + r[i.M] + i.Imm, r[i.D] & 0xFF, 1);
            break;

        case Op.StoreMany: r[i.N] = StoreList(r[i.N], i.Imm); break;
        case Op.LoadMany: {
            uint end = LoadList(r[i.N], i.Imm);
            if ((i.Imm >> i.N & 1) == 0)
                r[i.N] = end;
            break;
        }
        case Op.Push:
            SetStack(r[Sp] - 4 * Count(i.Imm));
            StoreList(r[Sp], i.Imm);
            break;
        case Op.Pop: {
            r[Sp] = LoadList(r[Sp], i.Imm & 0xFF);
            if (i.Imm > 0xFF) {
                uint target = chip.Read(r[Sp], 4);
                r[Sp] += 4;
                chip.Now += 4;
                BranchExchange(target);
            }
            break;
        }

        case Op.BranchIf:
            if (Holds(i.D)) {
                chip.Now += 2;
                Jump(i.Imm);
                if (i.Imm <= address)
                    RoundEnds();
            }
            break;
        case Op.Branch:
            chip.Now += 2;
            Jump(i.Imm);
            if (i.Imm <= address)
                RoundEnds();
            break;
        case Op.Call:
            Fetch(address + 2);
            r[Lr] = pc | 1;
            chip.Now += 3;
            Jump(i.Imm);
            break;
        case Op.MoveToPc:
            chip.Now += 2;
            Jump(r[i.M] + i.Imm);
            break;
        case Op.BranchExchange:
            chip.Now += 2;
            BranchExchange(r[i.M] + i.Imm);
            break;
        case Op.CallRegister: {
            uint target = r[i.M] + i.Imm;
            r[Lr] = pc | 1;
            chip.Now += 2;
            BranchExchange(target);
            break;
        }

        case Op.Nop:
            break;
        case Op.EnableInterrupts:
            SetBlocking(false, exception);
            CheckInterrupts = true;
            break;
        case Op.DisableInterrupts:
            SetBlocking(true, exception);
            break;
        case Op.Barrier:
            Fetch(address + 2);
            chip.Now += 3;
            break;
        case Op.ReadSpecial:
            Fetch(address + 2);
            chip.Now += 3;
            r[i.D] = Special(i.Imm);
            break;
        case Op.WriteSpecial:
            Fetch(address + 2);
            chip.Now += 3;
            SetSpecial(i.Imm, r[i.M]);
            break;
        default:
            throw new HardFault("instruction 0x" + i.Imm.ToString("x4")
                                + " is undefined or not modelled");
        }
        if (Profile != null && !chip.InLdrom)
            Profile[address >> 1] += chip.Now - start;
    }

    static uint Swap(uint value)        // the bytes in both halves
    {
        return value >> 8 & 0x00FF00FF | value << 8 & 0xFF00FF00;
    }

    uint Special(uint number)
    {
        switch (number) {
        case 0: return Flags() & 0xF0000000;        // APSR
        case 5: return (uint)exception;             // IPSR
        case 8: return r[Sp];                       // MSP
        case 16: return masked ? 1u : 0;            // PRIMASK
        default: throw new ModelError("MRS of special register " + number + " is not modelled");
        }
    }

    void SetSpecial(uint number, uint value)
    {
        switch (number) {
        case 0: SetFlags(value); break;
        case 8: SetStack(value & ~3u); break;
        case 16:
            SetBlocking((value & 1) != 0, exception);
            CheckInterrupts = true;
            break;
        default: throw new ModelError("MSR to special register " + number + " is not modelled");
        }
    }
}

}
