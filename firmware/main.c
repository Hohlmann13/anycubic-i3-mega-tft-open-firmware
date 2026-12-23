/* Own firmware for the MEL007 display board (Anycubic i3 Mega, NUC120LC1BN).
 *
 * Turns the board into a simple graphics terminal: a host sends framed
 * commands over UART1 (J1, 1 Mbaud 8N1) or USB (J5, CDC serial port) to
 * fill rectangles, blit pixels, draw text, read the resistive touch and
 * play tones. Until a host sends the first byte A5, the firmware shows a
 * start screen and paints touch points. A watchdog starts it again when it
 * hangs. The protocol is described in docs/protocol.md.
 *
 * This file may be distributed under the terms of the GNU GPLv3 license.
 */
#include "nuc120.h"
#include "clock.h"
#include "panel.h"
#include "usb_cdc.h"

#ifndef FW_VERSION
#define FW_VERSION      "MEL007-FW 0.5.0-dev"
#endif
#ifdef HANG_TEST                        /* build/mel007_hangtest.bin */
#define FW_NAME         FW_VERSION "-hangtest"
#else
#define FW_NAME         FW_VERSION
#endif
#define UART_BAUD       1000000u
#define MADCTL_DEFAULT  0x28            /* landscape, BGR */
#define FRAME_TIMEOUT   100             /* ms between bytes inside a frame */

/* Protocol */
#define SYNC_HOST       0xA5
#define SYNC_DEV        0x5A
enum {
    CMD_PING = 0x01, CMD_FILL = 0x02, CMD_BLIT = 0x03, CMD_BLIT_RLE = 0x04,
    CMD_TOUCH = 0x05, CMD_RAW = 0x06, CMD_BEEP = 0x07, CMD_TEXT = 0x08,
    CMD_BOOTLOADER = 0x09, CMD_BLIT_PAL = 0x0A,
#ifdef HANG_TEST
    CMD_HANG = 0x7F,
#endif
};
enum {                                  /* 4 and 5 are reserved, never sent */
    ST_OK = 0, ST_CRC = 1, ST_UNKNOWN = 2, ST_ARGS = 3,
    ST_TIMEOUT = -1,            /* the rest of a frame is missing: no answer */
};

static volatile uint32_t ms_ticks;
static volatile uint32_t tone_left;     /* ms until the buzzer goes off, 0: it is */

static void buzzer_off(void);

/* ---- time ---- */

void SysTick_Handler(void)
{
    ms_ticks++;
    if (tone_left && !--tone_left)
        buzzer_off();
}

uint32_t millis(void)
{
    return ms_ticks;
}

void delay_ms(uint32_t ms)
{
    uint32_t t = ms_ticks;
    while ((uint32_t)(ms_ticks - t) < ms)
        ;
}

static void systick_start(void)
{
    SYST_RVR = hclk / 1000 - 1;
    SYST_CVR = 0;
    SYST_CSR = 7;               /* core clock, interrupt, enable */
}

/* CPU cycles since *last, which is a value of the SysTick counter and moves
 * on to the current one. Counted cycles do not depend on the compiler or on
 * the wait states of the flash, as those of an empty loop do. The counter
 * starts again every millisecond; if an interrupt takes longer than that,
 * whole milliseconds are missing here, so a wait gets longer, never shorter.
 * Needs systick_start(). */
static uint32_t cycles_since(uint32_t *last)
{
    uint32_t now = SYST_CVR, n = *last - now;   /* it counts down to 0 */

    if (now > *last)
        n += SYST_RVR + 1;
    *last = now;
    return n;
}

static void delay_us(uint32_t us)
{
    uint32_t last = SYST_CVR, n = 0;

    while (n < us * (hclk / 1000000u))
        n += cycles_since(&last);
}

/* ---- watchdog ----
 * If the main program gets no further, the chip restarts by itself. The
 * watchdog counts the clocks of its own 10 kHz oscillator, so it does not
 * need the crystal. That oscillator may be off by up to 50 %: the time-out of
 * 2^16 clocks is 6.6 s, but anything from 4.4 to 13.1 s is possible. Nothing
 * the firmware does takes that long.
 *
 * At the time-out comes an interrupt, which starts the firmware again. The
 * chip can make it the NMI, and that gets through where others do not: when
 * the interrupts are off, inside another handler, and after a HardFault. If
 * even this does not work, the watchdog resets the chip 1024 clocks later.
 * That is only the last resort, because then CONFIG0.CBS decides what starts,
 * like at power-on: a bootloader that comes first would take a finger on the
 * hanging screen for a call for help and stay ("rescue" in boot.c). */

#define WDT_ON      (WTCR_WTE | WTCR_WTIE | WTCR_WTRE | WTCR_2POW16)
#define WDT_FEED_MS 100

static uint8_t watchdog_on;
static uint8_t after_hang;              /* until a PING has reported it */
static uint32_t watchdog_fed;

void WDT_IRQHandler(void)
{
    HANG_MARK_ADDR = HANG_MARK;
    reboot_to(0);
}

void NMI_Handler(void) __attribute__((alias("WDT_IRQHandler")));

/* Another write between the three of reg_unlock(), for example that of an
 * interrupt, would void them. */
static void unlock_quietly(void)
{
    __asm__ volatile ("cpsid i" ::: "memory");
    reg_unlock();
    __asm__ volatile ("cpsie i" ::: "memory");
}

static void watchdog_write(uint32_t wtcr)
{
    unlock_quietly();
    WDT_WTCR = wtcr;
    reg_lock();
}

/* Last step of the start. Without its oscillator there is no watchdog. */
static void watchdog_start(void)
{
    uint32_t t = ms_ticks;

    unlock_quietly();
    CLK_PWRCON |= PWRCON_OSC10K_EN;
    CLK_CLKSEL1 |= CLKSEL1_WDT_10K;
    CLK_APBCLK |= APBCLK_WDT_EN;
    reg_lock();
    while (!(CLK_CLKSTATUS & CLKSTATUS_OSC10K_STB))
        if ((uint32_t)(ms_ticks - t) > 100)
            return;
    unlock_quietly();
    WDT_WTCR = WDT_ON | WTCR_WTR | WTCR_WTIF | WTCR_WTRF;
    /* For the manual of this chip the number of the interrupt is all there is
     * in NMI_SEL. Nuvoton's header for the whole family also has a bit in there
     * that turns the NMI on, and it is write-protected. Which one is right is
     * not known, and a chip without that bit should ignore it. */
    INT_NMI_SEL = NMI_SEL_EN | WDT_IRQ;
    reg_lock();
    watchdog_fed = ms_ticks;
    watchdog_on = 1;
    NVIC_ISER = 1u << WDT_IRQ;
}

/* Only the main program may call this, never an interrupt: those often go on
 * while the main program hangs. */
static void watchdog_feed(void)
{
    uint32_t now = ms_ticks;

    if (watchdog_on && (uint32_t)(now - watchdog_fed) >= WDT_FEED_MS) {
        watchdog_fed = now;
        watchdog_write(WDT_ON | WTCR_WTR);
    }
}

/* The reset into the bootloader stops the watchdog, too. But it must not cut
 * off an update, so better make sure. */
static void watchdog_stop(void)
{
    if (watchdog_on)
        watchdog_write(0);
    watchdog_on = 0;
}

#ifdef HANG_TEST
/* mark found, RSTSRC, and whether NMI_SEL_EN exists */
static uint8_t last_start[3];
#endif

/* The interrupt leaves the mark, the reset the bit. */
static int restarted_after_hang(void)
{
    int mark = HANG_MARK_ADDR == HANG_MARK;
    uint32_t source = GCR_RSTSRC;

#ifdef HANG_TEST
    last_start[0] = mark;
    last_start[1] = source;
#endif
    HANG_MARK_ADDR = 0;
    GCR_RSTSRC = RSTSRC_WDT;
    return mark || (source & RSTSRC_WDT);
}

#ifdef HANG_TEST
/* Ways to hang, for testing the watchdog on the display. The test image is
 * never part of a release. */
static volatile uint8_t hang_in_usb;

static void hang(uint8_t how)
{
    switch (how) {
    case 2:                             /* with interrupts off */
        __asm__ volatile ("cpsid i" ::: "memory");
        break;
    case 3:                             /* HardFault: undefined instruction */
        __asm__ volatile ("udf #0");
        break;
    case 4:                             /* inside the USB interrupt */
        hang_in_usb = 1;
        NVIC_ISER = 1u << USBD_IRQ;
        NVIC_ISPR = 1u << USBD_IRQ;
        break;
    case 5:                             /* only the reset can help */
        watchdog_write(WDT_ON & ~WTCR_WTIE);
        break;
    }
    for (;;)                            /* 1: just here */
        ;
}
#endif

/* ---- receive ring, filled by UART1 on J1 (PB4 RX, PB5 TX) and USB ----
 * Both interrupts have the same priority, so they never interleave a
 * byte. A host should use one of the two links at a time; the answer goes
 * to the link the last byte came from. */

#define RX_SIZE 1024u
static volatile uint8_t rx_buf[RX_SIZE];
static volatile uint16_t rx_head, rx_tail;
static volatile uint8_t rx_overflow, rx_from_usb;

static void rx_store(uint8_t b)
{
    uint16_t next = (rx_head + 1) & (RX_SIZE - 1);
    if (next == rx_tail)
        rx_overflow = 1;
    else {
        rx_buf[rx_head] = b;
        rx_head = next;
    }
}

void UART1_IRQHandler(void)
{
    while (!(UA1_FSR & FSR_RX_EMPTY)) {
        rx_from_usb = 0;
        rx_store(UA1_RBR);
    }
    uint32_t err = UA1_FSR & FSR_ERRORS;
    if (err)
        UA1_FSR = err;
}

/* USB: the driver only stores a packet when it fits completely, so USB
 * never overflows the ring; the host is held off with NAK instead. */
void USBD_IRQHandler(void)
{
#ifdef HANG_TEST
    while (hang_in_usb)
        ;
#endif
    usb_poll();
}

unsigned usb_rx_space(void)
{
    return (rx_tail - rx_head - 1) & (RX_SIZE - 1);
}

/* One tight loop: the copy has to be over before the next packet is there
 * (about 50 us), otherwise the host meets a NAK. */
void usb_rx_write(const volatile uint8_t *b, unsigned n)
{
    const volatile uint8_t *end = b + n;
    unsigned h = rx_head;

    if (!n)                     /* an empty packet: no byte came over USB */
        return;
    while (b != end) {
        rx_buf[h] = *b++;
        h = (h + 1) & (RX_SIZE - 1);
    }
    rx_head = h;
    rx_from_usb = 1;
}

static void usb_kick(void)
{
    __asm__ volatile ("cpsid i" ::: "memory");
    usb_rx_kick();
    __asm__ volatile ("cpsie i" ::: "memory");
}

static void uart_init(void)
{
    GCR_GPB_MFP |= (1u << 4) | (1u << 5);
    UA1_FCR = FCR_RFR | FCR_TFR;        /* RX trigger level 1 byte */
    UA1_LCR = 3;                        /* 8N1 */
    UA1_BAUD = uart_divider(UART_BAUD);
    UA1_IER = IER_RDA_IEN;
    NVIC_ISER = 1u << UART1_IRQ;
}

static int rx_avail(void)
{
    return rx_head != rx_tail;
}

/* The next byte of a frame, or -1 when none comes for FRAME_TIMEOUT.
 *
 * A packet that did not fit into the ring waits in the USB controller, and
 * the host gets NAKs until it is fetched. rx_get() does that as soon as the
 * ring is half empty: early enough that the ring does not run dry, and
 * without a try after every byte. Nothing can get stuck:
 *  - A packet only has to wait while fewer than 64 bytes are free, so there
 *    are at least 960 bytes in the ring then.
 *  - Only rx_get() takes bytes out, one at a time. The first call that finds
 *    fewer than 512 takes the slow path, and the packet fits for sure.
 * So while a packet waits, there are never fewer than 511 bytes in the ring:
 * the main loop does not have to look for it, not even at the end of a frame.
 * Bytes from the UART only add to them. A bus reset or a new configuration
 * drops the packet and arms the endpoint again (data_reset() in usb_cdc.c).
 *
 * A slow host can take minutes for a frame, so the watchdog has to be fed
 * here. But only for a byte that really came: waiting is no progress. A frame
 * that never gets here is one whose bytes come faster than the firmware takes
 * them, and is over in less than a second. */
static __attribute__((noinline)) int rx_get_slow(void)
{
    uint32_t t = ms_ticks;

    if (usb_rx_pending)
        usb_kick();
    while (rx_head == rx_tail)
        if ((uint32_t)(ms_ticks - t) > FRAME_TIMEOUT)
            return -1;
    watchdog_feed();
    uint8_t b = rx_buf[rx_tail];
    rx_tail = (rx_tail + 1) & (RX_SIZE - 1);
    return b;
}

static inline __attribute__((always_inline)) int rx_get(void)
{
    unsigned t = rx_tail, used = (rx_head - t) & (RX_SIZE - 1);

    if (!used || (usb_rx_pending && used < RX_SIZE / 2))
        return rx_get_slow();
    uint8_t b = rx_buf[t];
    rx_tail = (t + 1) & (RX_SIZE - 1);
    return b;
}

static uint8_t reply_usb;               /* answer the current frame over USB */

static void uart_put(uint8_t b)
{
    uint32_t f;
    do
        f = UA1_FSR;
    while ((f & FSR_TX_FULL) || FSR_TX_POINTER(f) >= 14);
    UA1_THR = b;
}

static void tx_put(uint8_t b)
{
    if (reply_usb)
        usb_putc(b);
    else
        uart_put(b);
}

/* ---- CRC-8, polynomial 0x07, initial value 0 ---- */

/* one lookup per byte instead of eight shifts: the CRC runs over every
 * received byte, so this matters for the pixel throughput */
static const uint8_t crc_table[256] = {
    0x00, 0x07, 0x0E, 0x09, 0x1C, 0x1B, 0x12, 0x15, 0x38, 0x3F, 0x36, 0x31,
    0x24, 0x23, 0x2A, 0x2D, 0x70, 0x77, 0x7E, 0x79, 0x6C, 0x6B, 0x62, 0x65,
    0x48, 0x4F, 0x46, 0x41, 0x54, 0x53, 0x5A, 0x5D, 0xE0, 0xE7, 0xEE, 0xE9,
    0xFC, 0xFB, 0xF2, 0xF5, 0xD8, 0xDF, 0xD6, 0xD1, 0xC4, 0xC3, 0xCA, 0xCD,
    0x90, 0x97, 0x9E, 0x99, 0x8C, 0x8B, 0x82, 0x85, 0xA8, 0xAF, 0xA6, 0xA1,
    0xB4, 0xB3, 0xBA, 0xBD, 0xC7, 0xC0, 0xC9, 0xCE, 0xDB, 0xDC, 0xD5, 0xD2,
    0xFF, 0xF8, 0xF1, 0xF6, 0xE3, 0xE4, 0xED, 0xEA, 0xB7, 0xB0, 0xB9, 0xBE,
    0xAB, 0xAC, 0xA5, 0xA2, 0x8F, 0x88, 0x81, 0x86, 0x93, 0x94, 0x9D, 0x9A,
    0x27, 0x20, 0x29, 0x2E, 0x3B, 0x3C, 0x35, 0x32, 0x1F, 0x18, 0x11, 0x16,
    0x03, 0x04, 0x0D, 0x0A, 0x57, 0x50, 0x59, 0x5E, 0x4B, 0x4C, 0x45, 0x42,
    0x6F, 0x68, 0x61, 0x66, 0x73, 0x74, 0x7D, 0x7A, 0x89, 0x8E, 0x87, 0x80,
    0x95, 0x92, 0x9B, 0x9C, 0xB1, 0xB6, 0xBF, 0xB8, 0xAD, 0xAA, 0xA3, 0xA4,
    0xF9, 0xFE, 0xF7, 0xF0, 0xE5, 0xE2, 0xEB, 0xEC, 0xC1, 0xC6, 0xCF, 0xC8,
    0xDD, 0xDA, 0xD3, 0xD4, 0x69, 0x6E, 0x67, 0x60, 0x75, 0x72, 0x7B, 0x7C,
    0x51, 0x56, 0x5F, 0x58, 0x4D, 0x4A, 0x43, 0x44, 0x19, 0x1E, 0x17, 0x10,
    0x05, 0x02, 0x0B, 0x0C, 0x21, 0x26, 0x2F, 0x28, 0x3D, 0x3A, 0x33, 0x34,
    0x4E, 0x49, 0x40, 0x47, 0x52, 0x55, 0x5C, 0x5B, 0x76, 0x71, 0x78, 0x7F,
    0x6A, 0x6D, 0x64, 0x63, 0x3E, 0x39, 0x30, 0x37, 0x22, 0x25, 0x2C, 0x2B,
    0x06, 0x01, 0x08, 0x0F, 0x1A, 0x1D, 0x14, 0x13, 0xAE, 0xA9, 0xA0, 0xA7,
    0xB2, 0xB5, 0xBC, 0xBB, 0x96, 0x91, 0x98, 0x9F, 0x8A, 0x8D, 0x84, 0x83,
    0xDE, 0xD9, 0xD0, 0xD7, 0xC2, 0xC5, 0xCC, 0xCB, 0xE6, 0xE1, 0xE8, 0xEF,
    0xFA, 0xFD, 0xF4, 0xF3,
};

static inline uint8_t crc8(uint8_t crc, uint8_t b)
{
    return crc_table[crc ^ b];
}

static void reply(uint8_t cmd, uint8_t status, const uint8_t *p, uint16_t len)
{
    uint8_t hdr[5] = { SYNC_DEV, cmd, status, len & 0xFF, len >> 8 };
    uint8_t crc = 0;

    for (int i = 0; i < 5; i++) {
        tx_put(hdr[i]);
        if (i)
            crc = crc8(crc, hdr[i]);
    }
    for (uint16_t i = 0; i < len; i++) {
        tx_put(p[i]);
        crc = crc8(crc, p[i]);
    }
    tx_put(crc);
    if (reply_usb)
        usb_flush();
}

/* ---- buzzer on PA12 (drives Q1) ----
 * The PWM plays the tones while the display goes on working. PA12 belongs to
 * the PWM only while a tone plays. Else it is a GPIO that drives low: the
 * output of a PWM that stands still is high, and that would be a current
 * through the buzzer all the time. */

#define BEEP_MAX_MS     2000
#define BEEP_MIN_HZ     100
#define BEEP_MAX_HZ     5000
#define PWM_PRESCALE    8       /* 100 Hz fit into 16 bits; 1 would stop the clock */

static void buzzer_init(void)
{
    CLK_CLKSEL1 = (CLK_CLKSEL1 & ~(3u << 28)) | (2u << 28);     /* from HCLK */
    CLK_APBCLK |= APBCLK_PWM01_EN;
}

/* Also called by SysTick_Handler(), so whoever changes GCR_GPA_MFP while a
 * tone plays has to keep that interrupt out. */
static void buzzer_off(void)
{
    GCR_GPA_MFP &= ~GPA_MFP_PWM0;
    PWMA_PCR = 0;
}

/* Starts a tone in place of the one that may be playing; ms = 0 is silence.
 * It ends in SysTick_Handler(), up to 1 ms late. A tone that is shorter than
 * its period gets one period, in whole ms: it starts low, so it could be over
 * before anything is heard. */
static void beep(uint32_t ms, uint32_t freq)
{
    tone_left = 0;              /* the interrupt stays away from the buzzer now */
    buzzer_off();
    if (!ms)
        return;
    if (!freq)
        freq = 2700;
    if (freq < BEEP_MIN_HZ)
        freq = BEEP_MIN_HZ;
    if (freq > BEEP_MAX_HZ)
        freq = BEEP_MAX_HZ;
    if (ms > BEEP_MAX_MS)
        ms = BEEP_MAX_MS;
    if (ms * freq < 1000)
        ms = (999 + freq) / freq;
    uint32_t period = (hclk / PWM_PRESCALE + freq / 2) / freq;

    /* The reset makes every tone start like the first one: where a channel
     * goes on that was stopped in a period is not documented. The order is the
     * one of the chip's manual. PCR gets CH0MOD before the period is set and
     * CH0EN after it, because a change of CH0MOD clears CNR0 and CMR0. Only
     * the pin comes last: until the start the output is high, and then it is
     * low for half a period. */
    GCR_IPRSTC2 |= IPRSTC2_PWM03_RST;
    GCR_IPRSTC2 &= ~IPRSTC2_PWM03_RST;
    PWMA_CSR = CSR0_DIV1;
    PWMA_PPR = PWM_PRESCALE - 1;
    PWMA_PCR = PCR_CH0MOD;
    PWMA_CMR0 = period / 2 - 1;
    PWMA_CNR0 = period - 1;
    PWMA_POE = POE_POE0;
    PWMA_PCR = PCR_CH0MOD | PCR_CH0EN;
    GCR_GPA_MFP |= GPA_MFP_PWM0;
    tone_left = ms + 1;         /* the first tick may come at once */
}

/* ---- resistive touch: layer A = PA0/PA2, layer B = PA1/PA3 (pull-up) ---- */

/* The accuracy of the touch was measured on the display with a delay of 100
 * that lasts about 300 us in the simulator. It stays about that long. */
#define TOUCH_SETTLE_US 330

static void touch_mode(uint32_t pmd, uint32_t analog, int hi, int lo)
{
    /* SysTick_Handler() writes this register at the end of a tone. Between the
     * read and the write here that would be lost: PA12 would stay on the PWM. */
    __asm__ volatile ("cpsid i" ::: "memory");
    GCR_GPA_MFP = (GCR_GPA_MFP & ~0xFu) | analog;
    __asm__ volatile ("cpsie i" ::: "memory");
    GPIO_OFFD(PORTA) = (GPIO_OFFD(PORTA) & ~(0xFu << 16)) | (analog << 16);
    if (hi >= 0)
        GPIO_PDIO(PORTA, hi) = 1;
    if (lo >= 0)
        GPIO_PDIO(PORTA, lo) = 0;
    GPIO_PMD(PORTA) = (GPIO_PMD(PORTA) & ~0xFFu) | pmd;
}

/* Layer A driven low, layer B pulled up: B reads low when pressed. */
static void touch_idle(void)
{
    GPIO_PDIO(PORTA, 0) = 0;
    touch_mode(0x11, 0, -1, 2);
}

static uint16_t adc_read(int ch)
{
    uint32_t sum = 0;

    ADC_ADCHER = 1u << ch;
    for (int i = 0; i < 4; i++) {
        ADC_ADSR = ADSR_ADF;
        ADC_ADCR = ADCR_ADEN | ADCR_ADST;
        while (!(ADC_ADSR & ADSR_ADF))
            ;
        sum += ADC_ADDR(ch) & 0xFFF;
    }
    return sum / 4;
}

/* Returns 1 and the raw 12 bit readings when the screen is pressed.
 * a: position along layer A (PA0 high, PA2 low, sensed on PA1)
 * b: position along layer B (PA1 high, PA3 low, sensed on PA0) */
static int touch_read(uint16_t *a, uint16_t *b)
{
    touch_idle();
    delay_us(TOUCH_SETTLE_US);
    if (GPIO_PIN(PORTA) & (1u << 1))
        return 0;
    touch_mode(0x11, 1u << 1, 0, 2);
    delay_us(TOUCH_SETTLE_US);
    *a = adc_read(1);
    touch_mode(0x44, 1u << 0, 1, 3);
    delay_us(TOUCH_SETTLE_US);
    *b = adc_read(0);
    touch_idle();
    delay_us(TOUCH_SETTLE_US);
    return !(GPIO_PIN(PORTA) & (1u << 1));
}

static void touch_init(void)
{
    ADC_ADCR = ADCR_ADEN;
    touch_idle();
}

/* ---- start screen ---- */

#define C_BLACK 0x0000
#define C_WHITE 0xFFFF
#define C_GREY  0x8410
#define C_BLUE  0x001F
#define C_GREEN 0x07E0
#define C_RED   0xF800
#define C_YELLOW 0xFFE0

static void put_dec(char *p, uint32_t v, int digits)
{
    for (int i = digits - 1; i >= 0; i--) {
        p[i] = '0' + v % 10;
        v /= 10;
    }
}

static void start_screen(void)
{
    panel_fill(0, 0, PANEL_W, PANEL_H, C_BLACK);
    panel_fill(0, 0, PANEL_W, 44, C_BLUE);
    panel_text(12, 8, "MEL007 OPEN FIRMWARE", 3, C_WHITE, C_BLUE);
    panel_text(12, 60, FW_NAME, 2, C_GREEN, C_BLACK);
    panel_text(12, 90, xtal_ok ? "CLOCK: XTAL 12 MHZ, PLL 48 MHZ"
                               : "CLOCK: RC 22 MHZ (NO XTAL)",
               2, xtal_ok ? C_WHITE : C_YELLOW, C_BLACK);
    panel_text(12, 120, "J1: UART 1000000 BAUD 8N1", 2, C_WHITE, C_BLACK);
    panel_text(12, 150, xtal_ok ? "J5: USB SERIAL (CDC)"
                                : "J5: USB OFF (NEEDS XTAL)",
               2, C_WHITE, C_BLACK);
    panel_text(12, 180, "TOUCH: PRESS TO DRAW", 2, C_WHITE, C_BLACK);
    if (after_hang)
        panel_text(12, 250, "RESTARTED BY WATCHDOG", 2, C_YELLOW, C_BLACK);
    /* colour strip and corner markers to check orientation */
    static const uint16_t bars[8] = {
        0xFFFF, 0xFFE0, 0x07FF, 0x07E0, 0xF81F, 0xF800, 0x001F, 0x0000,
    };
    for (int i = 0; i < 8; i++)
        panel_fill(i * 60, 290, 60, 30, bars[i]);
    panel_fill(PANEL_W - 12, 0, 12, 12, C_RED);
}

static void touch_demo(void)
{
    static uint32_t last;
    uint16_t a, b;
    char line[] = "A 0000 B 0000";

    if ((uint32_t)(ms_ticks - last) < 20)
        return;
    last = ms_ticks;
    if (!touch_read(&a, &b))
        return;
    put_dec(line + 2, a, 4);
    put_dec(line + 9, b, 4);
    panel_text(12, 220, line, 2, C_YELLOW, C_BLACK);
    /* Measured on one display (five-point calibration): layer A gives x,
     * about 596 at x = 40 and 3188 at x = 440; layer B gives y mirrored,
     * about 2870 at y = 40 and 827 at y = 280. Good to some pixels. */
    int32_t x = 40 + ((int32_t)a - 596) * 400 / 2592;
    int32_t y = 40 + (2870 - (int32_t)b) * 240 / 2043;
    x = x < 0 ? 0 : x > PANEL_W - 4 ? PANEL_W - 4 : x;
    y = y < 0 ? 0 : y > PANEL_H - 4 ? PANEL_H - 4 : y;
    panel_fill(x, y, 4, 4, C_RED);
}

/* ---- command handling ---- */

static uint16_t get16(const uint8_t *p)
{
    return p[0] | (p[1] << 8);
}

static int rect_ok(uint16_t x, uint16_t y, uint16_t w, uint16_t h)
{
    return w && h && x < PANEL_W && y < PANEL_H
           && x + w <= PANEL_W && y + h <= PANEL_H;
}

/* Reads n bytes of the payload; returns 0 if they do not come. */
static int get_payload(uint8_t *p, unsigned n, uint8_t *crc)
{
    int b;

    while (n--) {
        if ((b = rx_get()) < 0)
            return 0;
        *p++ = b;
        *crc = crc8(*crc, b);
    }
    return 1;
}

/* Reads the rest of a frame and the CRC. st is what the payload deserves so
 * far. All commands end their frame here, so that errors always count in the
 * same order: no answer to half a frame, then a wrong CRC, then st. */
static int finish(uint16_t left, uint8_t *crc, int st)
{
    int b;

    while (left--) {
        if ((b = rx_get()) < 0)
            return ST_TIMEOUT;
        *crc = crc8(*crc, b);
    }
    if ((b = rx_get()) < 0)
        return ST_TIMEOUT;
    return b == *crc ? st : ST_CRC;
}

/* The next three read the payload after the rectangle and the CRC, and
 * stream the pixels straight into the window on the panel. At the end of the
 * window the panel would start again at its top, so pixels that are too many
 * are not drawn. */

static int blit_raw(uint16_t len, uint32_t pixels, uint8_t *crc)
{
    int st = len == pixels * 2 ? ST_OK : ST_ARGS, lo, hi;
    uint16_t extra = len > pixels * 2 ? len - pixels * 2 : 0;

    for (len -= extra; len >= 2; len -= 2) {
        if ((lo = rx_get()) < 0 || (hi = rx_get()) < 0)
            return ST_TIMEOUT;
        *crc = crc8(crc8(*crc, lo), hi);
        panel_pixel(lo | (hi << 8));
    }
    return finish(len + extra, crc, st);
}

static int blit_rle(uint16_t len, uint32_t pixels, uint8_t *crc)
{
    int st = ST_OK, b, lo, hi;

    for (; len >= 3; len -= 3) {
        if ((b = rx_get()) < 0 || (lo = rx_get()) < 0 || (hi = rx_get()) < 0)
            return ST_TIMEOUT;
        *crc = crc8(crc8(crc8(*crc, b), lo), hi);
        uint32_t n = b + 1;
        if (n > pixels) {
            st = ST_ARGS;
            n = pixels;
        }
        pixels -= n;
        panel_repeat(lo | (hi << 8), n);
    }
    if (len || pixels)
        st = ST_ARGS;
    return finish(len, crc, st);
}

/* BLIT_PAL: palette size (1, at most 128), palette (2 bytes per colour),
 * then codes:
 *   0x00-0x7F       one pixel of palette colour i
 *   0x80-0xBF       the last colour again, 1-64 times (low 6 bits + 1)
 *   0xC0-0xDF, b    the last colour again, 1-8192 times ((low 5 bits << 8
 *                   | b) + 1)
 *   0xFF, lo, hi    one pixel of this colour
 * Anti-aliased text makes single pixels of a few colours, which cost one
 * byte here instead of three with BLIT_RLE. */
static int blit_pal(uint16_t len, uint32_t pixels, uint8_t *crc)
{
    static uint16_t pal[128];
    int st = ST_OK, b, lo, hi, n_pal;
    uint16_t last = 0;

    if (len < 1)
        return finish(0, crc, ST_ARGS);
    if ((n_pal = rx_get()) < 0)
        return ST_TIMEOUT;
    *crc = crc8(*crc, n_pal);
    len--;
    if (n_pal > 128 || len < 2 * n_pal) {
        n_pal = 0;
        st = ST_ARGS;
    }
    if (!get_payload((uint8_t *)pal, 2 * n_pal, crc))
        return ST_TIMEOUT;
    len -= 2 * n_pal;
    while (len && st == ST_OK) {
        if ((b = rx_get()) < 0)
            return ST_TIMEOUT;
        *crc = crc8(*crc, b);
        len--;
        uint32_t n = 1;
        if (b < 0x80) {
            if (b >= n_pal) {
                st = ST_ARGS;
                break;
            }
            last = pal[b];
        } else if (b < 0xC0) {
            n = (b & 0x3F) + 1;
        } else if (b < 0xE0 && len >= 1) {
            if ((lo = rx_get()) < 0)
                return ST_TIMEOUT;
            *crc = crc8(*crc, lo);
            len--;
            n = (((uint32_t)b & 0x1F) << 8 | lo) + 1;
        } else if (b == 0xFF && len >= 2) {
            if ((lo = rx_get()) < 0 || (hi = rx_get()) < 0)
                return ST_TIMEOUT;
            *crc = crc8(crc8(*crc, lo), hi);
            len -= 2;
            last = lo | (hi << 8);
        } else {
            st = ST_ARGS;
            break;
        }
        if (n > pixels) {
            st = ST_ARGS;
            n = pixels;
        }
        pixels -= n;
        panel_repeat(last, n);
    }
    if (st == ST_OK && pixels)
        st = ST_ARGS;
    return finish(len, crc, st);
}

static int do_blit(uint8_t cmd, uint16_t len, uint8_t *crc)
{
    uint8_t p[8];
    int st;

    if (len < sizeof(p))
        return finish(len, crc, ST_ARGS);
    if (!get_payload(p, sizeof(p), crc))
        return ST_TIMEOUT;
    len -= sizeof(p);
    uint16_t x = get16(p), y = get16(p + 2), w = get16(p + 4), h = get16(p + 6);
    uint32_t pixels = (uint32_t)w * h;
    if (!rect_ok(x, y, w, h))
        return finish(len, crc, ST_ARGS);
    panel_window(x, y, w, h);
    if (cmd == CMD_BLIT)
        st = blit_raw(len, pixels, crc);
    else if (cmd == CMD_BLIT_RLE)
        st = blit_rle(len, pixels, crc);
    else
        st = blit_pal(len, pixels, crc);
    panel_end();
    return st;
}

static void handle_frame(void)
{
    static uint8_t p[64];
    uint8_t out[8];
    int cmd, l0, l1, st;
    uint8_t crc = 0;

    if ((cmd = rx_get()) < 0 || (l0 = rx_get()) < 0 || (l1 = rx_get()) < 0)
        return;
    crc = crc8(crc8(crc8(crc, cmd), l0), l1);
    uint16_t len = l0 | (l1 << 8);

    if (cmd == CMD_BLIT || cmd == CMD_BLIT_RLE || cmd == CMD_BLIT_PAL) {
        st = do_blit(cmd, len, &crc);
        if (st != ST_TIMEOUT)
            reply(cmd, st, 0, 0);
        return;
    }
    /* of a longer payload p holds the start; the commands check len */
    uint16_t kept = len < sizeof(p) ? len : sizeof(p);
    if (!get_payload(p, kept, &crc))
        return;
    st = finish(len - kept, &crc, ST_OK);
    if (st == ST_TIMEOUT)
        return;
    if (st != ST_OK) {
        reply(cmd, st, 0, 0);
        return;
    }

    switch (cmd) {
    case CMD_PING: {
        static const char v[] = FW_NAME;
        uint8_t r[sizeof(v) + 1];
        for (unsigned i = 0; i < sizeof(v) - 1; i++)
            r[i] = v[i];
        r[sizeof(v) - 1] = 0;
        /* bit 0 crystal, 1 receive overflow, 3 configured by a USB host,
         * 5 knows BLIT_PAL, 6 BEEP plays in the background, 7 restarted by the
         * watchdog */
        r[sizeof(v)] = (xtal_ok ? 1 : 0) | (rx_overflow ? 2 : 0)
                       | (usb_ready() ? 8 : 0) | 0x20 | 0x40
                       | (after_hang ? 0x80 : 0);
        rx_overflow = 0;
        after_hang = 0;
        reply(cmd, ST_OK, r, sizeof(r));
        break;
    }
    case CMD_FILL:
        if (len != 10 || !rect_ok(get16(p), get16(p + 2), get16(p + 4),
                                  get16(p + 6))) {
            reply(cmd, ST_ARGS, 0, 0);
            break;
        }
        panel_fill(get16(p), get16(p + 2), get16(p + 4), get16(p + 6),
                   get16(p + 8));
        reply(cmd, ST_OK, 0, 0);
        break;
    case CMD_TOUCH: {
        uint16_t a = 0, b = 0;
        out[0] = touch_read(&a, &b);
        out[1] = a & 0xFF; out[2] = a >> 8;
        out[3] = b & 0xFF; out[4] = b >> 8;
        reply(cmd, ST_OK, out, 5);
        break;
    }
    case CMD_RAW:
        if (len < 1 || len > sizeof(p)) {
            reply(cmd, ST_ARGS, 0, 0);
            break;
        }
        panel_cmd(p[0]);
        for (uint16_t i = 1; i < len; i++)
            panel_data(p[i]);
        panel_end();
        reply(cmd, ST_OK, 0, 0);
        break;
    case CMD_BEEP:
        if (len != 4) {
            reply(cmd, ST_ARGS, 0, 0);
            break;
        }
        beep(get16(p), get16(p + 2));
        reply(cmd, ST_OK, 0, 0);
        break;
    case CMD_TEXT: {
        /* x, y, scale, fg, bg, then the text (no terminator). A line that
         * is too long ends at the right edge, but in height it has to fit:
         * outside the screen the panel may draw anywhere. */
        uint16_t x = get16(p), y = get16(p + 2), n = len - 9;
        uint8_t scale = p[4];
        char s[52];
        if (len < 10 || n >= sizeof(s) || !rect_ok(x, y, 1, 8 * scale)) {
            reply(cmd, ST_ARGS, 0, 0);
            break;
        }
        for (uint16_t i = 0; i < n; i++)
            s[i] = p[9 + i];
        s[n] = 0;
        x = panel_text(x, y, s, scale, get16(p + 5), get16(p + 7));
        out[0] = x & 0xFF;
        out[1] = x >> 8;
        reply(cmd, ST_OK, out, 2);
        break;
    }
    case CMD_BOOTLOADER:
        if (len > sizeof(p)) {  /* must be a mistake: do not restart for it */
            reply(cmd, ST_ARGS, 0, 0);
            break;
        }
        beep(0, 0);             /* a tone ends here, not with the reset */
        /* Answer first (reply() waits for USB), then restart into the
         * bootloader in the LDROM; the reset also drops the USB link. */
        reply(cmd, ST_OK, 0, 0);
        while (!(UA1_FSR & FSR_TE_FLAG))
            ;
        watchdog_stop();
        BOOT_MAGIC_ADDR = BOOT_MAGIC_STAY;
        /* An interrupt between the three writes that unlock FMC_ISPCON would
         * void them: the chip would come back with this firmware. */
        __asm__ volatile ("cpsid i" ::: "memory");
        reboot_to(1);
        break;
#ifdef HANG_TEST
    case CMD_HANG:              /* 1 to 5: see hang(), 0: only the answer */
        if (len != 1 || p[0] > 5) {
            reply(cmd, ST_ARGS, 0, 0);
            break;
        }
        last_start[2] = INT_NMI_SEL >> 8;
        reply(cmd, ST_OK, last_start, sizeof(last_start));
        if (p[0])
            hang(p[0]);
        break;
#endif
    default:
        reply(cmd, ST_UNKNOWN, 0, 0);
        break;
    }
}

int main(void)
{
    int host_seen = 0;

    after_hang = restarted_after_hang();
    clock_init();
    systick_start();
    panel_gpio_init();
    touch_init();
    buzzer_init();
    uart_init();
    if (xtal_ok) {              /* USB needs the 48 MHz from the crystal PLL */
        usb_init();             /* includes 100 ms of USB disconnect */
        reg_lock();
        NVIC_ISER = 1u << USBD_IRQ;
    } else
        delay_ms(120);          /* panel power-on reset time */
    panel_init(MADCTL_DEFAULT);
    start_screen();
    beep(60, 2700);
    watchdog_start();

    for (;;) {
        watchdog_feed();
        if (rx_avail()) {
            int b = rx_get();
            if (b == SYNC_HOST) {
                reply_usb = rx_from_usb;
                host_seen = 1;
                handle_frame();
            }
        } else if (!host_seen) {
            touch_demo();
        }
    }
}
