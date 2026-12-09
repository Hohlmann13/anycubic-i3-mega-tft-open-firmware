/* Linker script for the NUC120LC1BN: 32 KB APROM, 4 KB SRAM.
 * This file may be distributed under the terms of the GNU GPLv3 license. */
MEMORY
{
    FLASH (rx)  : ORIGIN = 0x00000000, LENGTH = 32K
    RAM   (rwx) : ORIGIN = 0x20000000, LENGTH = 4K
}
/* top 16 bytes: hand-over to the bootloader (BOOT_MAGIC_ADDR) */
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
