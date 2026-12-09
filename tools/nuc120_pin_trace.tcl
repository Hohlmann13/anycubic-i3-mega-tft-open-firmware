# Experimental, for the ERASED NUC120 only.
# This file may be distributed under the terms of the GNU GPLv3 license.
#
# Pin tracer: puts every GPIO into the reset state (quasi-bidirectional,
# weak high) and logs, with timestamps, every pin that changes level.
# Touch one connector pad after another with a probe that goes to GND
# through a 1-10 kOhm resistor: the MCU pin wired to that pad reads low
# while it is touched. The order of the log is the order on the connector.
#
#   openocd -f interface/cmsis-dap.cfg -c "transport select swd"
#           -f target/numicro.cfg -c "set TRACE_SECONDS 180"
#           -f tools/nuc120_pin_trace.tcl

if {![info exists TRACE_SECONDS]} { set TRACE_SECONDS 60 }
adapter speed 2000
init
halt

proc rd {a} { return [expr {[lindex [read_memory $a 32 1] 0] & 0xFFFF}] }
proc wr {a v} { write_memory $a 32 [list $v] }

foreach base {0x50004000 0x50004040 0x50004080} {
    wr [expr {$base + 8}] 0xFFFF
    wr $base 0xFFFFFFFF
}
sleep 20

array set reg {A 0x50004010 B 0x50004050 C 0x50004090}
foreach p {A B C} { set last($p) [rd $reg($p)] }
echo [format "start PA=%04x PB=%04x PC=%04x (pins already low are not reported)" \
    $last(A) $last(B) $last(C)]
set t0 [ms]
set end [expr {$t0 + $TRACE_SECONDS * 1000}]
set samples 0
while {[ms] < $end} {
    foreach p {A B C} {
        set v [rd $reg($p)]
        set d [expr {$v ^ $last($p)}]
        if {$d} {
            for {set i 0} {$i < 16} {incr i} {
                if {($d >> $i) & 1} {
                    echo [format "%7.2fs P%s%d %s" [expr {([ms] - $t0) / 1000.0}] \
                        $p $i [expr {(($v >> $i) & 1) ? "high" : "LOW"}]]
                }
            }
            set last($p) $v
        }
    }
    incr samples
}
echo "done, $samples samples in $TRACE_SECONDS s"
shutdown
