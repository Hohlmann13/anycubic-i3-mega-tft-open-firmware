# Write own firmware into the APROM of the (erased, unlocked) NUC120 and
# start it. Touches only the flash pages the ELF file covers, never the
# CONFIG words. Check the lock state before and after with
# tools/nuc120_readonly.cfg.
# This file may be distributed under the terms of the GNU GPLv3 license.
#
#   openocd -f interface/cmsis-dap.cfg -c "transport select swd"
#           -f target/numicro.cfg -c "set FW_ELF firmware/build/mel007.elf"
#           -f tools/nuc120_flash.tcl

if {![info exists FW_ELF]} { set FW_ELF firmware/build/mel007.elf }
adapter speed 2000
init
reset halt

set pdid [lindex [read_memory 0x50000000 32 1] 0]
if {$pdid != 0x10012008} {
    echo [format "PDID 0x%08x is not the NUC120LC1BN, nothing written" $pdid]
    shutdown error
    error "stopped"   ;# in case shutdown lets the script go on
}

flash write_image erase $FW_ELF
verify_image $FW_ELF
echo "firmware written and verified"
reset run
shutdown
