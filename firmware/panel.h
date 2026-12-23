/* Panel driver for the MEL007 board: 480x320 TFT on a 16 bit 8080 bus.
 *
 * This file may be distributed under the terms of the GNU GPLv3 license.
 */
#ifndef MEL007_PANEL_H
#define MEL007_PANEL_H

#include <stdint.h>
#include "nuc120.h"

#define PANEL_W 480
#define PANEL_H 320

/* Bus (measured 2026-12-08): D[n] = bit n of port A, except D0-D3 = PB0-PB3
 * and D12 = PB12. CS = PC7, RS = PC6, WR = PB15. */
#define BUS_A_DATA 0xEFF0u      /* D4-D11, D13-D15 on port A */
#define BUS_B_DATA 0x100Fu      /* D0-D3, D12 on port B */
#define BUS_B_IDLE 0xEFF0u      /* WR high; PB4/PB5 (UART1), PB8 high */
#define BUS_B_WR   (1u << 15)
#define BUS_C_RS   (1u << 6)
#define BUS_C_CS   (1u << 7)
#define BUS_C_IDLE 0xFFFFu

/* Goes between WR low and WR high, and between WR high and a change of RS:
 * keeps WR low, the data lines stable before the rising edge, and RS stable
 * after it for at least 3 CPU cycles (62 ns) each. Without it the compiler
 * gets down to 2. The panel's controller is unknown, so no data sheet tells
 * how short is too short. The bootloader (NO_IRQ_VECTORS) goes without: its
 * image must not change. */
#ifdef NO_IRQ_VECTORS
#define WR_HOLD()  ((void)0)
#else
#define WR_HOLD()  __asm__ volatile ("nop")
#endif

void delay_ms(uint32_t ms);

void panel_gpio_init(void);
void panel_init(uint8_t madctl);
void panel_cmd(uint8_t c);
void panel_data(uint16_t d);
void panel_window(uint16_t x, uint16_t y, uint16_t w, uint16_t h);
void panel_end(void);
void panel_run(uint16_t color, uint32_t n);      /* see panel_repeat() */
void panel_fill(uint16_t x, uint16_t y, uint16_t w, uint16_t h,
                uint16_t color);
uint16_t panel_text(uint16_t x, uint16_t y, const char *s, uint8_t scale,
                    uint16_t fg, uint16_t bg);

/* Write one pixel inside a window opened with panel_window(). */
static inline void panel_pixel(uint16_t color)
{
    uint32_t b = BUS_B_IDLE | (color & BUS_B_DATA);
    GPIO_DOUT(PORTA) = color;   /* DMASK keeps PA0-3 and PA12 untouched */
    GPIO_DOUT(PORTB) = b & ~BUS_B_WR;
    WR_HOLD();
    GPIO_DOUT(PORTB) = b;
}

/* Write n pixels of one colour inside a window. Many are alone, above all in
 * anti-aliased text: for one, a call and the start of the loop would take
 * longer than the pixel. */
static inline void panel_repeat(uint16_t color, uint32_t n)
{
    if (n == 1)
        panel_pixel(color);
    else
        panel_run(color, n);
}

#endif
