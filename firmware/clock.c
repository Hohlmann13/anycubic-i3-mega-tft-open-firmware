/* Clock setup shared by firmware and bootloader:
 * 12 MHz crystal -> PLL 48 MHz (also the USB clock), fall back to the RC.
 *
 * This file may be distributed under the terms of the GNU GPLv3 license.
 */
#include "clock.h"

uint32_t hclk = 22118400;
int xtal_ok;

void clock_init(void)
{
    uint32_t n;

    reg_unlock();
    CLK_PWRCON |= PWRCON_XTL12M_EN;
    for (n = 0; n < 200000 && !(CLK_CLKSTATUS & CLKSTATUS_XTL12M_STB); n++)
        ;
    if (CLK_CLKSTATUS & CLKSTATUS_XTL12M_STB) {
        CLK_PLLCON = PLLCON_48MHZ_FROM_12MHZ;
        for (n = 0; n < 200000 && !(CLK_CLKSTATUS & CLKSTATUS_PLL_STB); n++)
            ;
        if (CLK_CLKSTATUS & CLKSTATUS_PLL_STB) {
            CLK_CLKDIV &= ~0xFFu;                       /* HCLK_N, USB_N = 0 */
            CLK_CLKSEL0 = (CLK_CLKSEL0 & ~7u) | 2u;     /* HCLK = PLL */
            hclk = 48000000;
            xtal_ok = 1;
        }
    }
    /* UART and ADC from the crystal if it runs, else from the RC */
    uint32_t src = xtal_ok ? 0u : 3u;
    CLK_CLKSEL1 = (CLK_CLKSEL1 & ~((3u << 24) | (3u << 2)))
                  | (src << 24) | (src << 2);
    /* UART_N = 0, ADC_N = 5 (2 MHz from 12 MHz) */
    CLK_CLKDIV = (CLK_CLKDIV & ~((0xFu << 8) | (0xFFu << 16))) | (5u << 16);
    CLK_APBCLK |= APBCLK_UART1_EN | APBCLK_ADC_EN;
    reg_lock();
}

uint32_t uart_divider(uint32_t baud)
{
    uint32_t clk = xtal_ok ? 12000000u : 22118400u;
    return BAUD_MODE2 | ((clk + baud / 2) / baud - 2);
}
