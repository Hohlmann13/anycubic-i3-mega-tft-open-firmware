# Read-only: compare the LDROM of the NUC120 with a bootloader binary
# (default firmware/build/boot_usb.bin) and save a copy of the whole LDROM
# as text, one 32-bit word per line (logs/nuc120_ldrom_dump.hex).
# Reads through the ISP interface, writes nothing to the flash. The chip is
# reset at the start and end, so the firmware restarts.
# This file may be distributed under the terms of the GNU GPLv3 license.
#
#   openocd -f interface/cmsis-dap.cfg -c "transport select swd"
#           -f target/numicro.cfg -f tools/nuc120_ldrom_check.tcl

if {![info exists BOOT_BIN]} { set BOOT_BIN firmware/build/boot_usb.bin }
if {![info exists LDROM_DUMP]} { set LDROM_DUMP logs/nuc120_ldrom_dump.hex }
adapter speed 2000
init
reset halt

proc rd32 {a} { return [lindex [read_memory $a 32 1] 0] }
proc wr32 {a v} { write_memory $a 32 [list $v] }

set pdid [rd32 0x50000000]
if {$pdid != 0x10012008} {
    echo [format "PDID 0x%08x is not the NUC120LC1BN" $pdid]
    shutdown error
    error "stopped"   ;# in case shutdown lets the script go on
}
set fh [open $BOOT_BIN rb]
set data [read $fh]
close $fh
set len [string length $data]

wr32 0x50000100 0x59
wr32 0x50000100 0x16
wr32 0x50000100 0x88
wr32 0x50000204 [expr {[rd32 0x50000204] | 0x4}]
wr32 0x5000C000 [expr {[rd32 0x5000C000] | 0x1}]
set dump ""
set bad 0
for {set i 0} {$i < 4096} {incr i 4} {
    wr32 0x5000C00C 0x00
    wr32 0x5000C004 [expr {0x00100000 + $i}]
    wr32 0x5000C010 1
    while {[rd32 0x5000C010] & 1} {}
    set got [rd32 0x5000C008]
    append dump [format "%08x\n" $got]   ;# Jim Tcl has no "binary"
    if {$i < $len} {
        set want 0
        for {set k 3} {$k >= 0} {incr k -1} {
            set c [string index $data [expr {$i + $k}]]
            set b [expr {$c eq "" ? 0xFF : [scan $c %c]}]
            set want [expr {($want << 8) | ($b & 0xFF)}]
        }
        if {$got != $want} { incr bad }
    }
}
set fh [open $LDROM_DUMP w]
puts -nonewline $fh $dump
close $fh
if {$bad} {
    echo "LDROM differs from $BOOT_BIN in $bad of [expr {($len + 3) / 4}] words"
} else {
    echo "LDROM matches $BOOT_BIN ($len bytes)"
}
echo "LDROM saved to $LDROM_DUMP"
reset run
shutdown
