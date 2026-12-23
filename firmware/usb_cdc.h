/* USB CDC-ACM ("virtual serial port") on the NUC120 full-speed device
 * controller, for the Mini-USB socket J5 of the MEL007 board.
 *
 * Written from the NUC100 TRM V2.02 (chapter 5.4); the overall structure
 * follows the usual layout of Nuvoton's USBD sample drivers. Tested on
 * hardware: Windows and Linux bind it without a driver, firmware 0.3 took
 * about 173 KB/s from a PC and 0.3.3 about 109 KB/s from a Raspberry Pi 3.
 * How fast it is since 0.5.0 is only simulated yet, see docs/protocol.md.
 *
 * Interrupt use: call usb_poll() from USBD_IRQHandler. Polled use (the
 * bootloader): define USB_POLLED and call usb_poll() in the main loop.
 *
 * This file may be distributed under the terms of the GNU GPLv3 license.
 */
#ifndef MEL007_USB_CDC_H
#define MEL007_USB_CDC_H

#include <stdint.h>

void usb_init(void);            /* after clock_init(), needs the 48 MHz PLL;
                                 * leaves the protected registers unlocked */
void usb_poll(void);            /* handles all pending USB events */
void usb_rx_kick(void);         /* moves a held-back packet into the ring */
int usb_ready(void);            /* a host has configured the device */
void usb_putc(uint8_t b);       /* queue one byte for the host */
void usb_flush(void);           /* send the queue and wait until it is taken */

/* set while a received packet waits for room in the ring */
extern volatile uint8_t usb_rx_pending;

/* supplied by the user of the driver */
unsigned usb_rx_space(void);    /* free bytes in the receive ring */
#ifdef USB_POLLED
void usb_rx_put(uint8_t b);     /* store one received byte */
#else
/* store a received packet, which fits; b points into the USB SRAM */
void usb_rx_write(const volatile uint8_t *b, unsigned n);
#endif
uint32_t millis(void);
void delay_ms(uint32_t ms);

#endif
