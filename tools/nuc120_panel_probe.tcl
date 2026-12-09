# Experimental, for the ERASED NUC120 only (drives GPIOs).
# This file may be distributed under the terms of the GNU GPLv3 license.
#
# Panel probe with the measured data bus (pin tracer, 2026-12-08):
# D[n] is bit n of port B for n = 0..3 and 12, otherwise bit n of port A.
# PA12 is left low (buzzer), PA0-3 (touch), PB4/PB5 (UART1 on J1) and
# PC0-3 (SPI flash) stay in the quasi-bidirectional reset state.
#
# Control roles are pin names (PC7, PB15, PC6, PB8, ...) or "none":
#   CS RS WR    chip select, register select (D/C), write strobe
#   RST         list of pins pulsed low before the commands (reset)
#   FILL        0 = only SWRESET, SLPOUT, DISPON; N = also fill an
#               N x N square at the top left with COLOR (RGB565)
#
#   openocd -f interface/cmsis-dap.cfg -c "transport select swd"
#           -f target/numicro.cfg -c "set CS PC7" -c "set RS PB15"
#           -c "set WR PC6" -c "set RST PB8" -f tools/nuc120_panel_probe.tcl

foreach v {CS RS WR RST} { if {![info exists $v]} { set $v none } }
if {![info exists FILL]}  { set FILL 0 }
if {![info exists COLOR]} { set COLOR 0x0000 }
adapter speed 4000
init
halt

array set base {A 0x50004000 B 0x50004040 C 0x50004080}
proc wr {a v} { write_memory $a 32 [list $v] }

# DOUT shadows; PA12 = 0 keeps the buzzer off.
array set dout {A 0xEFFF B 0xFFFF C 0xFFFF}
array set done {A -1 B -1 C -1}

proc flush {} {
    global dout done base
    foreach p {A B C} {
        if {$dout($p) != $done($p)} {
            wr [expr {$base($p) + 8}] $dout($p)
            set done($p) $dout($p)
        }
    }
}
proc pin_set {name val} {
    global dout
    if {$name eq "none"} { return }
    set p [string index $name 1]
    set b [string range $name 2 end]
    if {$val} {
        set dout($p) [expr {$dout($p) | (1 << $b)}]
    } else {
        set dout($p) [expr {$dout($p) & ~(1 << $b) & 0xFFFF}]
    }
}
proc set_data {d} {
    global dout
    set dout(A) [expr {($dout(A) & ~0xEFF0 & 0xFFFF) | ($d & 0xEFF0)}]
    set dout(B) [expr {($dout(B) & ~0x100F & 0xFFFF) | ($d & 0x100F)}]
}
proc strobe {} {
    global WR
    pin_set $WR 0; flush
    pin_set $WR 1; flush
}
proc cmd {c args} {
    global CS RS
    pin_set $CS 0; pin_set $RS 0; set_data $c; flush
    strobe
    pin_set $RS 1
    foreach d $args { set_data $d; flush; strobe }
    pin_set $CS 1; flush
}

# Outputs: data bus and the named control pins; everything else quasi.
array set pmd {A 0x575555FF B 0xFDFFFF55 C 0xFFFFFFFF}
foreach name [concat $CS $RS $WR $RST] {
    if {$name eq "none"} { continue }
    set p [string index $name 1]
    set b [string range $name 2 end]
    set pmd($p) [expr {$pmd($p) & ~(1 << (2 * $b + 1))}]
}
set_data 0
flush
foreach p {A B C} { wr $base($p) $pmd($p) }

foreach r $RST {
    if {$r eq "none"} { continue }
    pin_set $r 0; flush; sleep 20
    pin_set $r 1; flush
}
sleep 150

cmd 0x01
sleep 150
cmd 0x11
sleep 150
cmd 0x29
sleep 20

if {$FILL > 0} {
    set e [expr {$FILL - 1}]
    cmd 0x3A 0x55
    cmd 0x2A 0 0 [expr {$e >> 8}] [expr {$e & 0xFF}]
    cmd 0x2B 0 0 [expr {$e >> 8}] [expr {$e & 0xFF}]
    pin_set $CS 0; pin_set $RS 0; set_data 0x2C; flush
    strobe
    pin_set $RS 1; set_data $COLOR; flush
    for {set i 0} {$i < $FILL * $FILL} {incr i} { strobe }
    pin_set $CS 1; flush
}

echo "CS=$CS RS=$RS WR=$WR RST=$RST FILL=$FILL done"
shutdown
