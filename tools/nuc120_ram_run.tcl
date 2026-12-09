# Load a program into the NUC120's SRAM and run it until it hits a
# breakpoint. Changes no flash. For the erased (unlocked) chip.
# This file may be distributed under the terms of the GNU GPLv3 license.
#
#   openocd -f interface/cmsis-dap.cfg -c "transport select swd"
#           -f target/numicro.cfg -c "set RAM_ELF firmware/build/ramtest.elf"
#           -f tools/nuc120_ram_run.tcl

if {![info exists RAM_ELF]} { set RAM_ELF firmware/build/ramtest.elf }
if {![info exists RAM_TIMEOUT]} { set RAM_TIMEOUT 10000 }
adapter speed 2000
init
reset halt
load_image $RAM_ELF
reg sp 0x20001000
reg pc 0x20000000
reg xpsr 0x01000000
set t0 [ms]
resume
if {[catch {wait_halt $RAM_TIMEOUT}]} {
    echo "program did not stop within $RAM_TIMEOUT ms"
    halt
}
echo [format "stopped after %d ms, pc = %s" [expr {[ms] - $t0}] \
    [lindex [reg pc] end]]
shutdown
