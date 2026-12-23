/* Vector table and reset handler for the NUC120 (Cortex-M0).
 *
 * This file may be distributed under the terms of the GNU GPLv3 license.
 */
#include <stddef.h>
#include <stdint.h>

/* The compiler may emit calls to these even without a C library. */
void *memcpy(void *dst, const void *src, size_t n)
{
    uint8_t *d = dst;
    const uint8_t *s = src;
    while (n--)
        *d++ = *s++;
    return dst;
}

void *memset(void *dst, int c, size_t n)
{
    uint8_t *d = dst;
    while (n--)
        *d++ = (uint8_t)c;
    return dst;
}

extern uint32_t _sidata, _sdata, _edata, _sbss, _ebss, _estack;
int main(void);

void Reset_Handler(void);
void Default_Handler(void);
void NMI_Handler(void) __attribute__((weak, alias("Default_Handler")));
void SysTick_Handler(void) __attribute__((weak, alias("Default_Handler")));
void WDT_IRQHandler(void) __attribute__((weak, alias("Default_Handler")));
void UART1_IRQHandler(void) __attribute__((weak, alias("Default_Handler")));
void USBD_IRQHandler(void) __attribute__((weak, alias("Default_Handler")));

void Default_Handler(void)
{
    for (;;)
        ;
}

#define D Default_Handler
__attribute__((section(".vectors"), used))
void (*const vectors[])(void) = {
    (void (*)(void))&_estack,
    Reset_Handler,
    NMI_Handler,
    D, 0, 0, 0, 0, 0, 0, 0,     /* HardFault, reserved */
    D, 0, 0, D,                 /* SVC, reserved, PendSV */
    SysTick_Handler,
#ifndef NO_IRQ_VECTORS          /* the bootloader runs without interrupts */
    /* IRQ 0-15 */
    D, WDT_IRQHandler, D, D, D, D, D, D, D, D, D, D, D, UART1_IRQHandler, D, D,
    /* IRQ 16-31 */
    D, D, D, D, D, D, D, USBD_IRQHandler, D, D, D, D, D, D, D, D,
#endif
};
#undef D

void Reset_Handler(void)
{
    uint32_t *src = &_sidata;
    uint32_t *dst = &_sdata;

    while (dst < &_edata)
        *dst++ = *src++;
    for (dst = &_sbss; dst < &_ebss; dst++)
        *dst = 0;
    main();
    for (;;)
        ;
}
