# Builds the MEL007 firmware (APROM), both bootloaders (LDROM) and the RAM
# test on Windows. On Linux/macOS use the Makefile instead.
# Optional: -Version "MEL007-FW 0.5.0-test" to stamp another version string.
# This file may be distributed under the terms of the GNU GPLv3 license.
param([string]$Version = "")
$ErrorActionPreference = "Stop"
# Toolchain: arm-none-eabi-gcc from $env:ARM_GCC_BIN, else from PATH.
if ($env:ARM_GCC_BIN) { $gcc = $env:ARM_GCC_BIN }
else {
    $cmd = Get-Command arm-none-eabi-gcc.exe -ErrorAction SilentlyContinue
    if (-not $cmd) { throw "arm-none-eabi-gcc not found: put it on PATH or set ARM_GCC_BIN" }
    $gcc = Split-Path $cmd.Source
}
Set-Location $PSScriptRoot
New-Item -ItemType Directory -Force build | Out-Null
$flags = @("-mcpu=cortex-m0", "-mthumb", "-Os", "-ffreestanding", "-nostdlib",
           "-ffunction-sections", "-fdata-sections", "-fno-tree-loop-distribute-patterns",
           "-Wl,--gc-sections", "-Wall", "-Wextra", "-g")
# The version goes through a generated header: Windows PowerShell 5.1 drops
# the inner quotes of a -DFW_VERSION="..." argument.
$verHeader = "build/fw_version.h"
if ($Version) {
    if ($Version -notmatch '^[ -~]{1,40}$' -or $Version -match '["\\]') {
        throw "version: up to 40 printable characters, no quotes or backslashes"
    }
    Set-Content -Encoding ascii $verHeader "#define FW_VERSION `"$Version`""
} else {
    Set-Content -Encoding ascii $verHeader "/* default version from main.c */"
}
$flags += @("-include", $verHeader)

function Build($name, $ld, $sources, $limit, $extra = @()) {
    & "$gcc\arm-none-eabi-gcc.exe" @flags @extra -T $ld -o "build/$name.elf" @sources -lgcc
    if ($LASTEXITCODE) { exit $LASTEXITCODE }
    & "$gcc\arm-none-eabi-objcopy.exe" -O binary "build/$name.elf" "build/$name.bin"
    $size = (Get-Item "build/$name.bin").Length
    "{0}: {1} bytes of {2}" -f $name, $size, $limit
    if ($size -gt $limit) { throw "$name does not fit" }
}

# -O2 comes after -Os and wins: here speed counts, not size.
Build "mel007" "flash.ld" @("startup.c", "main.c", "clock.c", "panel.c", "usb_cdc.c") 32768 @("-O2")
# The same with command 0x7F, which makes it hang: only for testing the
# watchdog, never part of a release.
Build "mel007_hangtest" "flash.ld" @("startup.c", "main.c", "clock.c", "panel.c", "usb_cdc.c") 32768 @("-O2", "-DHANG_TEST")
# boot.bin: UART (J1) only, shows a progress bar on the screen.
Build "boot" "boot.ld" @("startup.c", "boot.c", "clock.c", "panel.c") 4096 @("-DNO_IRQ_VECTORS")
# boot_usb.bin: UART and USB, the recommended bootloader. -flto makes the
# rescue code (finger at power-on) fit into the 4 KB (4148 -> 4036 bytes).
Build "boot_usb" "boot.ld" @("startup.c", "boot.c", "clock.c", "usb_cdc.c") 4096 @("-DNO_IRQ_VECTORS", "-DBOOT_USB", "-DUSB_POLLED", "-flto")

& "$gcc\arm-none-eabi-gcc.exe" -mcpu=cortex-m0 -mthumb -Os -ffreestanding -nostdlib -Wall -Wextra -T ram.ld -o build/ramtest.elf ramtest.c
if ($LASTEXITCODE) { exit $LASTEXITCODE }
