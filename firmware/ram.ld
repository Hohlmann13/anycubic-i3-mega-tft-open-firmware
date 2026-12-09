/* Linker script for programs that run from the NUC120's 4 KB SRAM.
 * This file may be distributed under the terms of the GNU GPLv3 license. */
MEMORY
{
    RAM (rwx) : ORIGIN = 0x20000000, LENGTH = 3K   /* top 1 KB: stack */
}
ENTRY(_start)
SECTIONS
{
    .text : { KEEP(*(.text.start)) *(.text*) *(.rodata*) } > RAM
    .data : { *(.data*) } > RAM
    .bss  : { *(.bss*) *(COMMON) } > RAM
    /DISCARD/ : { *(.ARM.exidx*) *(.comment) }
}
