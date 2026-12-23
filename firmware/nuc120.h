/* Minimal register definitions for the NUC120LC1BN (NUC100/NUC120 TRM V2.02).
 * Only what the MEL007 firmware uses.
 *
 * This file may be distributed under the terms of the GNU GPLv3 license.
 */
#ifndef NUC120_H
#define NUC120_H

#include <stdint.h>

#define REG32(a)        (*(volatile uint32_t *)(a))

/* Global control */
#define GCR_RSTSRC      REG32(0x50000004)       /* writing 1 clears a bit */
#define RSTSRC_WDT      (1u << 2)       /* reset by the watchdog */
#define GCR_IPRSTC2     REG32(0x5000000C)
#define IPRSTC2_USBD_RST (1u << 27)
#define IPRSTC2_PWM03_RST (1u << 20)
#define GCR_GPA_MFP     REG32(0x50000030)
#define GPA_MFP_PWM0    (1u << 12)      /* PA12 */
#define GCR_GPB_MFP     REG32(0x50000034)
#define GCR_REGWRPROT   REG32(0x50000100)
#define INT_NMI_SEL     REG32(0x50000380)       /* IRQ that is the NMI, too */
#define NMI_SEL_EN      (1u << 8)       /* not in the manual, see main.c */

/* Clock controller */
#define CLK_PWRCON      REG32(0x50000200)
#define CLK_APBCLK      REG32(0x50000208)
#define CLK_CLKSTATUS   REG32(0x5000020C)
#define CLK_CLKSEL0     REG32(0x50000210)
#define CLK_CLKSEL1     REG32(0x50000214)
#define CLK_CLKDIV      REG32(0x50000218)
#define CLK_PLLCON      REG32(0x50000220)

#define PWRCON_XTL12M_EN        (1u << 0)
#define PWRCON_OSC10K_EN        (1u << 3)
#define CLKSTATUS_XTL12M_STB    (1u << 0)
#define CLKSTATUS_PLL_STB       (1u << 2)
#define CLKSTATUS_OSC10K_STB    (1u << 3)
#define APBCLK_WDT_EN           (1u << 0)
#define APBCLK_UART1_EN         (1u << 17)
#define APBCLK_PWM01_EN         (1u << 20)
#define APBCLK_USBD_EN          (1u << 27)
#define APBCLK_ADC_EN           (1u << 28)
#define CLKSEL1_WDT_10K         (3u << 0)
#define USBD_IRQ                23
#define PLLCON_48MHZ_FROM_12MHZ 0x0000C22Eu  /* NF 48, NR 3, NO 4 */

/* GPIO: port n at 0x50004000 + 0x40 * n */
#define GPIO_PMD(p)     REG32(0x50004000 + 0x40 * (p))
#define GPIO_OFFD(p)    REG32(0x50004004 + 0x40 * (p))
#define GPIO_DOUT(p)    REG32(0x50004008 + 0x40 * (p))
#define GPIO_DMASK(p)   REG32(0x5000400C + 0x40 * (p))
#define GPIO_PIN(p)     REG32(0x50004010 + 0x40 * (p))
#define GPIO_PDIO(p, n) REG32(0x50004200 + 0x40 * (p) + 4 * (n))
#define PORTA 0
#define PORTB 1
#define PORTC 2

/* UART1 */
#define UA1_RBR         REG32(0x40150000)
#define UA1_THR         REG32(0x40150000)
#define UA1_IER         REG32(0x40150004)
#define UA1_FCR         REG32(0x40150008)
#define UA1_LCR         REG32(0x4015000C)
#define UA1_FSR         REG32(0x40150018)
#define UA1_BAUD        REG32(0x40150024)

#define FSR_RX_EMPTY    (1u << 14)
#define FSR_TX_POINTER(f) (((f) >> 16) & 0x3F)
#define FSR_TX_FULL     (1u << 23)
#define FSR_TE_FLAG     (1u << 28)
#define FSR_ERRORS      0x71u          /* RX overflow, parity, frame, break */
#define IER_RDA_IEN     (1u << 0)
#define FCR_RFR         (1u << 1)
#define FCR_TFR         (1u << 2)
#define BAUD_MODE2      ((1u << 29) | (1u << 28))  /* baud = clk / (BRD + 2) */
#define UART1_IRQ       13

/* ADC */
#define ADC_ADDR(n)     REG32(0x400E0000 + 4 * (n))
#define ADC_ADCR        REG32(0x400E0020)
#define ADC_ADCHER      REG32(0x400E0024)
#define ADC_ADSR        REG32(0x400E0030)
#define ADCR_ADEN       (1u << 0)
#define ADCR_ADST       (1u << 11)
#define ADSR_ADF        (1u << 0)

/* PWM channel 0, output PA12 */
#define PWMA_PPR        REG32(0x40040000)
#define PWMA_CSR        REG32(0x40040004)
#define PWMA_PCR        REG32(0x40040008)
#define PWMA_CNR0       REG32(0x4004000C)
#define PWMA_CMR0       REG32(0x40040010)
#define PWMA_POE        REG32(0x4004007C)
#define CSR0_DIV1       4u
#define PCR_CH0EN       (1u << 0)
#define PCR_CH0MOD      (1u << 3)       /* auto-reload; a change clears CNR0, CMR0 */
#define POE_POE0        (1u << 0)

/* Watchdog. All of WTCR is write-protected, see reg_unlock(). */
#define WDT_WTCR        REG32(0x40004000)
#define WTCR_WTR        (1u << 0)       /* count from 0 again */
#define WTCR_WTRE       (1u << 1)       /* reset 1024 clocks after the time-out */
#define WTCR_WTRF       (1u << 2)       /* it did reset the chip; 1 clears it */
#define WTCR_WTIF       (1u << 3)       /* time-out; 1 clears it */
#define WTCR_WTIE       (1u << 6)       /* interrupt at the time-out */
#define WTCR_WTE        (1u << 7)       /* on */
#define WTCR_2POW16     (6u << 8)       /* time-out after 2^16 clocks */
#define WDT_IRQ         1

/* Flash memory controller (ISP) */
#define CLK_AHBCLK      REG32(0x50000204)
#define AHBCLK_ISP_EN   (1u << 2)
#define FMC_ISPCON      REG32(0x5000C000)
#define FMC_ISPADR      REG32(0x5000C004)
#define FMC_ISPDAT      REG32(0x5000C008)
#define FMC_ISPCMD      REG32(0x5000C00C)
#define FMC_ISPTRG      REG32(0x5000C010)
#define ISPCON_ISPEN    (1u << 0)
#define ISPCON_BS       (1u << 1)       /* next boot / booted from LDROM */
#define ISPCON_ISPFF    (1u << 6)
#define ISPCMD_READ     0x00
#define ISPCMD_PROGRAM  0x21
#define ISPCMD_ERASE    0x22
#define APROM_SIZE      0x8000u
#define FLASH_PAGE      512u

/* Hand-over between firmware and bootloader: the top 16 bytes of SRAM are
 * left out of both stacks and survive a system reset. */
#define BOOT_MAGIC_ADDR REG32(0x20000FF8)
#define BOOT_MAGIC_STAY 0x4D454C42u     /* "MELB": stay in the bootloader */
#define HANG_MARK_ADDR  REG32(0x20000FFC)
#define HANG_MARK       0x474E4148u     /* "HANG": restarted by the watchdog */

/* Cortex-M0 core */
#define NVIC_ISER       REG32(0xE000E100)
#define NVIC_ISPR       REG32(0xE000E200)
#define SYST_CSR        REG32(0xE000E010)
#define SYST_RVR        REG32(0xE000E014)
#define SYST_CVR        REG32(0xE000E018)
#define SCB_AIRCR       REG32(0xE000ED0C)
#define AIRCR_SYSRESET  0x05FA0004u

/* Select the next boot source and reset the chip (system reset keeps BS). */
static inline void reboot_to(int ldrom)
{
    GCR_REGWRPROT = 0x59;
    GCR_REGWRPROT = 0x16;
    GCR_REGWRPROT = 0x88;
    if (ldrom)
        FMC_ISPCON |= ISPCON_ISPEN | ISPCON_BS;
    else
        FMC_ISPCON = (FMC_ISPCON | ISPCON_ISPEN) & ~ISPCON_BS;
    __asm__ volatile ("dsb" ::: "memory");
    SCB_AIRCR = AIRCR_SYSRESET;
    for (;;)
        ;
}

static inline void reg_unlock(void)
{
    GCR_REGWRPROT = 0x59;
    GCR_REGWRPROT = 0x16;
    GCR_REGWRPROT = 0x88;
}

static inline void reg_lock(void)
{
    GCR_REGWRPROT = 0;
}

#endif
