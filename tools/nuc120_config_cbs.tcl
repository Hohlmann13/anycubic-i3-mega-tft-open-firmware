# Boot selection (CBS, bit 7 of CONFIG0) of the NUC120LC1BN.
#
# Without CBS_WRITE this only reads and shows: CONFIG0, the LDROM vectors
# and the value it would write. Nothing is changed.
#
#   show (default):
#     openocd -f interface/cmsis-dap.cfg -c "transport select swd"
#             -f target/numicro.cfg -f tools/nuc120_config_cbs.tcl
#   boot from the LDROM (bootloader first at every power-on):
#     ... -c "set CBS_TARGET ldrom" -c "set CBS_WRITE 1" -f tools/nuc120_config_cbs.tcl
#   back to booting from the APROM (as delivered):
#     ... -c "set CBS_TARGET aprom" -c "set CBS_WRITE 1" -f tools/nuc120_config_cbs.tcl
#
# Safety rules built in:
#  - only bit 7 may change; the LOCK bit (bit 1) must stay 1 (= not locked),
#    otherwise the script stops before writing anything;
#  - LDROM boot only if the LDROM holds plausible vectors (our bootloader);
#  - the 32 KB chip has one configuration word. Writing means: erase the
#    configuration page (CONFIG0 = 0xFFFFFFFF: APROM boot, not locked, i.e.
#    the current state), then program the new word and read it back. An
#    interruption between the two steps therefore leaves the chip as it is
#    today.
# The new boot source applies from the next power-on; resets by the debugger
# or by the firmware keep the current one (ISPCON.BS).
#
# This file may be distributed under the terms of the GNU GPLv3 license.

if {![info exists CBS_TARGET]} { set CBS_TARGET ldrom }
if {![info exists CBS_WRITE]} { set CBS_WRITE 0 }
adapter speed 2000
init
reset halt

proc rd32 {a} { return [lindex [read_memory $a 32 1] 0] }
proc wr32 {a v} { write_memory $a 32 [list $v] }

set ISPCON 0x5000C000
set ISPADR 0x5000C004
set ISPDAT 0x5000C008
set ISPCMD 0x5000C00C
set ISPTRG 0x5000C010

# one ISP operation; returns 1 if the ISP fail flag came up
proc isp {cmd addr {data 0}} {
    global ISPCON ISPADR ISPDAT ISPCMD ISPTRG
    wr32 $ISPCMD $cmd
    wr32 $ISPADR $addr
    wr32 $ISPDAT $data
    wr32 $ISPTRG 1
    while {[rd32 $ISPTRG] & 1} {}
    if {[rd32 $ISPCON] & 0x40} {
        wr32 $ISPCON [expr {[rd32 $ISPCON] | 0x40}]
        return 1
    }
    return 0
}
proc isp_read {addr} {
    global ISPDAT
    if {[isp 0x00 $addr]} { return -1 }
    return [rd32 $ISPDAT]
}
# "error" makes sure the script ends here even if shutdown would let it go on
proc stop {msg} {
    echo "STOP: $msg"
    echo "Nothing was written."
    reset run
    shutdown error
    error "stopped"
}

set pdid [rd32 0x50000000]
if {$pdid != 0x10012008} { stop [format "PDID 0x%08x is not the NUC120LC1BN" $pdid] }

# ISP on (registers unlocked, ISP clock on); CFGUEN stays off for now
wr32 0x50000100 0x59
wr32 0x50000100 0x16
wr32 0x50000100 0x88
wr32 0x50000204 [expr {[rd32 0x50000204] | 0x4}]
wr32 $ISPCON [expr {[rd32 $ISPCON] | 0x1}]

set cfg0 [isp_read 0x00300000]
if {$cfg0 == -1} { stop "CONFIG0 could not be read" }
echo [format "CONFIG0 = 0x%08x" $cfg0]
echo [format "  CBS  (bit 7) = %d  -> boot from %s" [expr {($cfg0 >> 7) & 1}] \
    [expr {$cfg0 & 0x80 ? "APROM (firmware)" : "LDROM (bootloader)"}]]
echo [format "  LOCK (bit 1) = %d  -> %s" [expr {($cfg0 >> 1) & 1}] \
    [expr {$cfg0 & 0x2 ? "not locked" : "LOCKED"}]]
echo [format "  CFOSC = %d, CBODEN = %d, CBORST = %d, DFEN = %d" \
    [expr {($cfg0 >> 24) & 7}] [expr {($cfg0 >> 23) & 1}] \
    [expr {($cfg0 >> 20) & 1}] [expr {$cfg0 & 1}]]
echo [format "ISPCON.BS = %d (current boot source: %s)" \
    [expr {([rd32 $ISPCON] >> 1) & 1}] [expr {[rd32 $ISPCON] & 2 ? "LDROM" : "APROM"}]]

if {!($cfg0 & 0x2)} { stop "the chip is locked; this script does not touch a locked chip" }

set sp [isp_read 0x00100000]
set pc [isp_read 0x00100004]
set ldrom_ok [expr {$sp > 0x20000000 && $sp <= 0x20001000 && ($pc & 1) && $pc > 8 && $pc < 0x1000}]
echo [format "LDROM vectors: SP 0x%08x, PC 0x%08x -> %s" $sp $pc \
    [expr {$ldrom_ok ? "bootloader present" : "NO valid bootloader"}]]

if {$CBS_TARGET eq "ldrom"} {
    set new [expr {$cfg0 & ~0x80 & 0xFFFFFFFF}]
} elseif {$CBS_TARGET eq "aprom"} {
    set new [expr {$cfg0 | 0x80}]
} else {
    stop "CBS_TARGET must be ldrom or aprom"
}
if {(($cfg0 ^ $new) & ~0x80) != 0} { stop "would change more than bit 7" }
if {!($new & 0x2)} { stop "would set the LOCK bit" }
if {$CBS_TARGET eq "ldrom" && !$ldrom_ok} { stop "no valid bootloader in the LDROM" }

echo [format "target: boot from %s, CONFIG0 0x%08x -> 0x%08x" \
    [string toupper $CBS_TARGET] $cfg0 $new]
set fail 0
if {$new == $cfg0} {
    echo "Already set, nothing to do."
} elseif {$CBS_WRITE != 1} {
    echo "Dry run: nothing written. Add -c \"set CBS_WRITE 1\" to write."
} else {
    # write: CFGUEN on, erase the configuration page, program, read back
    wr32 $ISPCON [expr {[rd32 $ISPCON] | 0x11}]
    if {[isp 0x22 0x00300000]} {
        echo "ERASE of the configuration page FAILED (CONFIG0 unchanged or 0xFFFFFFFF)"
        set fail 1
    } elseif {[isp 0x21 0x00300000 $new]} {
        echo "PROGRAM of CONFIG0 FAILED (CONFIG0 is now 0xFFFFFFFF: APROM boot, not locked)"
        set fail 1
    }
    wr32 $ISPCON [expr {[rd32 $ISPCON] & ~0x10}]
    set back [isp_read 0x00300000]
    echo [format "CONFIG0 read back: 0x%08x" $back]
    if {$fail || $back != $new} {
        echo "CONFIG0 write NOT confirmed"
        set fail 1
    } else {
        echo "CONFIG0 written and verified. Takes effect at the next power-on."
    }
}
reset run
if {$fail} { shutdown error } else { shutdown }
