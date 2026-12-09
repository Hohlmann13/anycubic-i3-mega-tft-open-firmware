/* RAM test for the MEL007 display board (NUC120LC1BN, erased chip).
 *
 * OpenOCD loads this into SRAM and starts it there (tools/nuc120_ram_run.tcl).
 * It initialises the panel over the measured 16 bit 8080 bus and draws
 * eight vertical colour bars with an orientation marker, then stops at a
 * breakpoint.
 *
 * Bus (measured 2026-12-08): D[n] = bit n of port A, except D0-D3 = PB0-PB3
 * and D12 = PB12 (PA12 drives the buzzer). CS = PC7, RS = PC6, WR = PB15.
 *
 * This file may be distributed under the terms of the GNU GPLv3 license.
 */
#include <stdint.h>

#define REG(a)  (*(volatile uint32_t *)(a))
#define PA_PMD  REG(0x50004000)
#define PA_DOUT REG(0x50004008)
#define PB_PMD  REG(0x50004040)
#define PB_DOUT REG(0x50004048)
#define PC_PMD  REG(0x50004080)
#define PC_DOUT REG(0x50004088)

#define A_DATA  0xEFF0u         /* D4-D11, D13-D15 */
#define B_DATA  0x100Fu         /* D0-D3, D12 */
#define A_IDLE  0x000Fu         /* PA0-3 high (touch), PA12 low (buzzer off) */
#define B_IDLE  0xEFF0u         /* WR (PB15), PB4/PB5 (UART1), PB8 high */
#define B_WR    (1u << 15)
#define C_RS    (1u << 6)
#define C_CS    (1u << 7)
#define C_IDLE  0xFFFFu         /* CS, RS and the SPI flash pins high */

#ifndef MADCTL
#define MADCTL  0x28            /* MV (landscape) | BGR */
#endif
#define WIDTH   480
#define HEIGHT  320

static void delay_ms(uint32_t ms)
{
    /* About 4 cycles per turn at the 22.1184 MHz internal RC oscillator. */
    for (volatile uint32_t i = ms * 5500u; i; i--)
        ;
}

static inline void bus_write(uint32_t d)
{
    uint32_t b = B_IDLE | (d & B_DATA);
    PA_DOUT = A_IDLE | (d & A_DATA);
    PB_DOUT = b & ~B_WR;
    PB_DOUT = b;
}

static void cmd(uint8_t c)
{
    PC_DOUT = C_IDLE & ~(C_CS | C_RS);
    bus_write(c);
    PC_DOUT = C_IDLE & ~C_CS;
}

static void data(uint16_t d)
{
    bus_write(d);
}

static void window(uint16_t x0, uint16_t y0, uint16_t x1, uint16_t y1)
{
    cmd(0x2A);
    data(x0 >> 8); data(x0 & 0xFF); data(x1 >> 8); data(x1 & 0xFF);
    cmd(0x2B);
    data(y0 >> 8); data(y0 & 0xFF); data(y1 >> 8); data(y1 & 0xFF);
    cmd(0x2C);
}

static void fill(uint16_t x0, uint16_t y0, uint16_t w, uint16_t h,
                 uint16_t color)
{
    uint32_t n = (uint32_t)w * h;
    uint32_t b = B_IDLE | (color & B_DATA);

    window(x0, y0, x0 + w - 1, y0 + h - 1);
    PA_DOUT = A_IDLE | (color & A_DATA);
    while (n--) {
        PB_DOUT = b & ~B_WR;
        PB_DOUT = b;
    }
    PC_DOUT = C_IDLE;
}

static void run(void)
{
    static const uint16_t bars[8] = {
        0xFFFF, 0xFFE0, 0x07FF, 0x07E0,  /* white, yellow, cyan, green */
        0xF81F, 0xF800, 0x001F, 0x0000,  /* magenta, red, blue, black */
    };

    PA_DOUT = A_IDLE;
    PB_DOUT = B_IDLE;
    PC_DOUT = C_IDLE;
    PA_PMD = 0x575555FFu;       /* PA4-11, PA13-15 push-pull, rest quasi */
    PB_PMD = 0x7DFFFF55u;       /* PB0-3, PB12, PB15 push-pull */
    PC_PMD = 0xFFFF5FFFu;       /* PC6, PC7 push-pull */

    cmd(0x01);                  /* software reset */
    delay_ms(150);
    cmd(0x11);                  /* sleep out */
    delay_ms(150);
    cmd(0x3A); data(0x55);      /* 16 bit per pixel */
    cmd(0x36); data(MADCTL);
    cmd(0x29);                  /* display on */

    for (int i = 0; i < 8; i++)
        fill(i * (WIDTH / 8), 0, WIDTH / 8, HEIGHT, bars[i]);
    /* Orientation marker: black square at the origin (inside white bar),
     * red square at the far end of the first row. */
    fill(0, 0, 40, 40, 0x0000);
    fill(WIDTH - 40, 0, 40, 40, 0xF800);
}

__attribute__((section(".text.start"), noreturn)) void _start(void)
{
    run();
    for (;;)
        __asm__ volatile ("bkpt #0");
}
