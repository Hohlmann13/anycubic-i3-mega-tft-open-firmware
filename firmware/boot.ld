/* Linker script for the MEL007 bootloader in the NUC120 LDROM.
 * The LDROM sits at 0x00100000 for the ISP interface, but the CPU cannot
 * read that address; when the chip boots from the LDROM it appears at 0
 * (the Cortex-M0 fetches its vectors there). So link for 0 and write
 * build/boot.bin to 0x00100000.
 * This file may be distributed under the terms of the GNU GPLv3 license. */
MEMORY
{
    FLASH (rx)  : ORIGIN = 0x00000000, LENGTH = 4K
    RAM   (rwx) : ORIGIN = 0x20000000, LENGTH = 4K
}
/* top 16 bytes: hand-over from the firmware (BOOT_MAGIC_ADDR) */
_estack = ORIGIN(RAM) + LENGTH(RAM) - 16;
ENTRY(Reset_Handler)
SECTIONS
{
    .text :
    {
        KEEP(*(.vectors))
        *(.text*)
        *(.rodata*)
        . = ALIGN(4);
    } > FLASH
    .data :
    {
        _sdata = .;
        *(.data*)
        . = ALIGN(4);
        _edata = .;
    } > RAM AT > FLASH
    _sidata = LOADADDR(.data);
    .bss (NOLOAD) :
    {
        _sbss = .;
        *(.bss*)
        *(COMMON)
        . = ALIGN(4);
        _ebss = .;
    } > RAM
    /DISCARD/ : { *(.ARM.exidx*) *(.comment) }
}
