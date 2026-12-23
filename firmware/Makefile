# Builds the MEL007 firmware (APROM), both bootloaders (LDROM) and the RAM
# test with arm-none-eabi-gcc (Linux, macOS, WSL). On Windows without make,
# use build.ps1.
#
#   make                                 all images into build/
#   make VERSION="MEL007-FW 0.5.0-test"  stamp another version string
#   make CROSS=/opt/arm/bin/arm-none-eabi-
#   make EXTRA=-Werror                   more compiler flags
#   make analyze                         static analysis, stops at a finding
#
# This file may be distributed under the terms of the GNU GPLv3 license.

CROSS   ?= arm-none-eabi-
CC      := $(CROSS)gcc
OBJCOPY := $(CROSS)objcopy
EXTRA   ?=
B       := build

CFLAGS := -mcpu=cortex-m0 -mthumb -Os -ffreestanding -nostdlib \
          -ffunction-sections -fdata-sections -fno-tree-loop-distribute-patterns \
          -Wl,--gc-sections -Wall -Wextra -g -include $(B)/fw_version.h $(EXTRA)

FW_SRC       := startup.c main.c clock.c panel.c usb_cdc.c
# comes after -Os and wins: here speed counts, not size
FW_DEF       := -O2
# the firmware with command 0x7F, which makes it hang: only for testing the
# watchdog, never part of a release
HANG_DEF     := $(FW_DEF) -DHANG_TEST
BOOT_SRC     := startup.c boot.c clock.c panel.c
BOOT_USB_SRC := startup.c boot.c clock.c usb_cdc.c
BOOT_DEF     := -DNO_IRQ_VECTORS
BOOT_USB_DEF := -DNO_IRQ_VECTORS -DBOOT_USB -DUSB_POLLED
HEADERS      := $(wildcard *.h)

all: $(B)/mel007.bin $(B)/mel007_hangtest.bin $(B)/boot.bin $(B)/boot_usb.bin \
     $(B)/ramtest.elf
	@for f in mel007:32768 mel007_hangtest:32768 boot:4096 boot_usb:4096; do \
	    n=$${f%%:*}; max=$${f##*:}; size=$$(wc -c < $(B)/$$n.bin); \
	    echo "$$n: $$size bytes of $$max"; \
	    [ $$size -le $$max ] || { echo "$$n does not fit"; exit 1; }; \
	done

$(B)/fw_version.h: FORCE | $(B)
	@if [ -n "$(VERSION)" ]; then \
	    echo '#define FW_VERSION "$(VERSION)"' > $@.tmp; \
	else \
	    echo '/* default version from main.c */' > $@.tmp; \
	fi; cmp -s $@.tmp $@ || mv $@.tmp $@; rm -f $@.tmp

$(B)/mel007.elf: $(FW_SRC) $(HEADERS) flash.ld $(B)/fw_version.h
	$(CC) $(CFLAGS) $(FW_DEF) -T flash.ld -o $@ $(FW_SRC) -lgcc

$(B)/mel007_hangtest.elf: $(FW_SRC) $(HEADERS) flash.ld $(B)/fw_version.h
	$(CC) $(CFLAGS) $(HANG_DEF) -T flash.ld -o $@ $(FW_SRC) -lgcc

# boot.bin: UART (J1) only, shows a progress bar on the screen.
$(B)/boot.elf: $(BOOT_SRC) $(HEADERS) boot.ld $(B)/fw_version.h
	$(CC) $(CFLAGS) $(BOOT_DEF) -T boot.ld -o $@ $(BOOT_SRC) -lgcc

# boot_usb.bin: UART and USB, the recommended bootloader. -flto makes the
# rescue code (finger at power-on) fit into the 4 KB.
$(B)/boot_usb.elf: $(BOOT_USB_SRC) $(HEADERS) boot.ld $(B)/fw_version.h
	$(CC) $(CFLAGS) $(BOOT_USB_DEF) -flto -T boot.ld -o $@ $(BOOT_USB_SRC) -lgcc

$(B)/ramtest.elf: ramtest.c ram.ld | $(B)
	$(CC) -mcpu=cortex-m0 -mthumb -Os -ffreestanding -nostdlib -Wall -Wextra \
	    $(EXTRA) -T ram.ld -o $@ ramtest.c

$(B)/%.bin: $(B)/%.elf
	$(OBJCOPY) -O binary $< $@

$(B):
	mkdir -p $@

# Every file with the defines of each image it is part of. The compiler has to
# go as far as the assembler code for the analysis, nobody needs the result.
ANALYZE := $(CC) $(CFLAGS) -fanalyzer -Werror -S -o /dev/null

analyze: $(B)/fw_version.h
	for f in $(FW_SRC) ramtest.c; do $(ANALYZE) $(FW_DEF) $$f || exit 1; done
	$(ANALYZE) $(HANG_DEF) main.c
	for f in $(BOOT_SRC); do $(ANALYZE) $(BOOT_DEF) $$f || exit 1; done
	for f in $(BOOT_USB_SRC); do $(ANALYZE) $(BOOT_USB_DEF) $$f || exit 1; done

clean:
	rm -rf $(B)

FORCE:
.PHONY: all analyze clean FORCE
