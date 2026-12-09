# Write the MEL007 bootloader (default firmware/build/boot_usb.bin) into the 4 KB
# LDROM of the (unlocked) NUC120. The CPU cannot read the LDROM while it
# runs from the APROM, so the check reads it back through the ISP
# interface and compares word by word. APROM and CONFIG stay untouched.
# This file may be distributed under the terms of the GNU GPLv3 license.
#
#   openocd -f interface/cmsis-dap.cfg -c "transport select swd"
#           -f target/numicro.cfg -f tools/nuc120_flash_ldrom.tcl

if {![info exists BOOT_BIN]} { set BOOT_BIN firmware/build/boot_usb.bin }
adapter speed 2000
init
reset halt

proc rd32 {a} { return [lindex [read_memory $a 32 1] 0] }
proc wr32 {a v} { write_memory $a 32 [list $v] }

set pdid [rd32 0x50000000]
if {$pdid != 0x10012008} {
    echo [format "PDID 0x%08x is not the NUC120LC1BN, nothing written" $pdid]
    shutdown error
    error "stopped"   ;# in case shutdown lets the script go on
}
set fh [open $BOOT_BIN rb]
set data [read $fh]
close $fh
set len [string length $data]
if {$len == 0 || $len > 4096} {
    echo "bootloader image has $len bytes, expected 1..4096"
    shutdown error
    error "stopped"   ;# in case shutdown lets the script go on
}

flash write_image erase $BOOT_BIN 0x00100000 bin

# read back through ISP (same register sequence as nuc120_readonly.cfg)
wr32 0x50000100 0x59
wr32 0x50000100 0x16
wr32 0x50000100 0x88
wr32 0x50000204 [expr {[rd32 0x50000204] | 0x4}]
wr32 0x5000C000 [expr {[rd32 0x5000C000] | 0x1}]
set bad 0
for {set i 0} {$i < $len} {incr i 4} {
    wr32 0x5000C00C 0x00
    wr32 0x5000C004 [expr {0x00100000 + $i}]
    wr32 0x5000C010 1
    while {[rd32 0x5000C010] & 1} {}
    set got [rd32 0x5000C008]
    set want 0
    for {set k 3} {$k >= 0} {incr k -1} {
        set c [string index $data [expr {$i + $k}]]
        set b [expr {$c eq "" ? 0xFF : [scan $c %c]}]
        set want [expr {($want << 8) | ($b & 0xFF)}]
    }
    if {$got != $want} {
        if {$bad < 5} {
            echo [format "mismatch at 0x%05x: 0x%08x, expected 0x%08x" \
                [expr {0x00100000 + $i}] $got $want]
        }
        incr bad
    }
}
if {$bad} {
    echo "LDROM verify FAILED ($bad words)"
    shutdown error
    error "stopped"   ;# in case shutdown lets the script go on
}
echo "LDROM written and verified ($len bytes)"
reset run
shutdown
