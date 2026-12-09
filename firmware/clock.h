/* Clock setup shared by firmware and bootloader.
 * This file may be distributed under the terms of the GNU GPLv3 license. */
#ifndef MEL007_CLOCK_H
#define MEL007_CLOCK_H

#include "nuc120.h"

extern uint32_t hclk;           /* core clock in Hz */
extern int xtal_ok;             /* 12 MHz crystal and PLL running */

void clock_init(void);
uint32_t uart_divider(uint32_t baud);   /* value for UA_BAUD */

#endif
