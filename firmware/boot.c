/* MEL007 bootloader for the 4 KB LDROM of the NUC120.
 *
 * Writes a new firmware into the APROM; it can never touch the LDROM or
 * the CONFIG words. Same frame format as the firmware (docs/protocol.md),
 * over UART1 on J1 at 1 Mbaud. Polling only, no interrupts.
 *
 * Entry:
 *  - the firmware sets BOOT_MAGIC_STAY and restarts into the LDROM
 *    (command 0x09): stay until RUN or 60 s without frames;
 *  - power-on with CONFIG0.CBS = 0: start the firmware after 300 ms unless
 *    a host byte arrives on J1;
 *  - power-on with CONFIG0.CBS = 0 and a finger on the screen: beep and
 *    stay without time limit ("rescue", PING flag bit 4), for a firmware
 *    that hangs; works over USB;
 *  - no valid firmware in the APROM: stay.
 *
 * Built with -DBOOT_USB -DUSB_POLLED (boot_usb.bin) it also answers on the
 * USB serial port at J5. This is the recommended variant (updates over USB
 * in about 2 s). USB comes up only after the decision
 * to stay, so the 300 ms power-on window works on J1 only, but a missing
 * or half-written firmware is reachable over USB.
 *
 * This file may be distributed under the terms of the GNU GPLv3 license.
 */
#include "nuc120.h"
#include "clock.h"
#include "panel.h"

#ifdef BOOT_USB
#include "usb_cdc.h"
#define BL_VERSION      "MEL007-BL 0.3U"
#else
#define BL_VERSION      "MEL007-BL 0.3"
#endif
#define FLAG_RESCUE     0x10            /* PING: held by a finger at power-on */
#define UART_BAUD       1000000u
#define FRAME_TIMEOUT   100
#define IDLE_TIMEOUT    60000
#define POWERON_WAIT    300

enum {
    CMD_PING = 0x01, CMD_BOOTLOADER = 0x09,
    CMD_ERASE = 0x20, CMD_WRITE = 0x21, CMD_READ = 0x22, CMD_RUN = 0x23,
};
enum { ST_OK = 0, ST_CRC = 1, ST_UNKNOWN = 2, ST_ARGS = 3, ST_FLASH = 6 };

static uint32_t ms;
static uint8_t rescue;

static void tick(void)
{
    if (SYST_CSR & (1u << 16))  /* COUNTFLAG, set once per millisecond */
        ms++;
}

void delay_ms(uint32_t n)
{
    uint32_t t = ms;
    while (ms - t < n)
        tick();
}

#ifdef BOOT_USB
/* ---- USB serial port, polled; received packets go through a ring ---- */

#define URX_SIZE 512u
static uint8_t urx[URX_SIZE];
static uint16_t urx_head, urx_tail;
static uint8_t from_usb;                /* the current frame came over USB */
static uint8_t usb_on;

uint32_t millis(void)
{
    tick();
    return ms;
}

unsigned usb_rx_space(void)
{
    return (urx_tail - urx_head - 1) & (URX_SIZE - 1);
}

void usb_rx_put(uint8_t b)
{
    urx[urx_head] = b;
    urx_head = (urx_head + 1) & (URX_SIZE - 1);
}
#endif

/* ---- UART1 (and USB), polled ---- */

static int rx(uint32_t timeout)
{
    uint32_t t = ms;
    for (;;) {
#ifdef BOOT_USB
        if (usb_on)
            usb_poll();
        if (urx_head != urx_tail) {
            uint8_t b = urx[urx_tail];
            urx_tail = (urx_tail + 1) & (URX_SIZE - 1);
            from_usb = 1;
            return b;
        }
#endif
        if (!(UA1_FSR & FSR_RX_EMPTY))
            break;
        tick();
        if (ms - t > timeout)
            return -1;
    }
#ifdef BOOT_USB
    from_usb = 0;
#endif
    return UA1_RBR & 0xFF;
}

static void tx(uint8_t b)
{
#ifdef BOOT_USB
    if (from_usb) {
        usb_putc(b);
        return;
    }
#endif
    uint32_t f;
    do
        f = UA1_FSR;
    while ((f & FSR_TX_FULL) || FSR_TX_POINTER(f) >= 14);
    UA1_THR = b;
}

static uint8_t crc8(uint8_t crc, uint8_t b)
{
    crc ^= b;
    for (int i = 0; i < 8; i++)
        crc = (crc & 0x80) ? (uint8_t)((crc << 1) ^ 0x07) : (uint8_t)(crc << 1);
    return crc;
}

static void reply(uint8_t cmd, uint8_t status, const uint8_t *p, uint16_t len)
{
    uint8_t hdr[4] = { cmd, status, len & 0xFF, len >> 8 };
    uint8_t crc = 0;

    tx(0x5A);
    for (int i = 0; i < 4; i++) {
        tx(hdr[i]);
        crc = crc8(crc, hdr[i]);
    }
    for (uint16_t i = 0; i < len; i++) {
        tx(p[i]);
        crc = crc8(crc, p[i]);
    }
    tx(crc);
#ifdef BOOT_USB
    if (from_usb)
        usb_flush();
#endif
}

/* ---- flash through the ISP interface (registers stay unlocked) ---- */

static int isp(uint32_t cmd, uint32_t addr, uint32_t *data)
{
    FMC_ISPCMD = cmd;
    FMC_ISPADR = addr;
    if (cmd == ISPCMD_PROGRAM)
        FMC_ISPDAT = *data;
    FMC_ISPTRG = 1;
    __asm__ volatile ("isb" ::: "memory");
    while (FMC_ISPTRG & 1)
        ;
    if (FMC_ISPCON & ISPCON_ISPFF) {
        FMC_ISPCON |= ISPCON_ISPFF;
        return -1;
    }
    if (cmd == ISPCMD_READ)
        *data = FMC_ISPDAT;
    return 0;
}

static int app_valid(void)
{
    uint32_t sp, pc;
    if (isp(ISPCMD_READ, 0, &sp) || isp(ISPCMD_READ, 4, &pc))
        return 0;
    return sp > 0x20000000u && sp <= 0x20001000u
           && (pc & 1) && pc > 8 && pc < APROM_SIZE;
}

/* ---- rescue: finger on the screen at power-on ---- */

/* Layer A (PA0/PA2) driven low; layer B (PA1, pull-up on the board) reads
 * low while pressed. Same as touch_idle() in main.c. */
static int finger_down(void)
{
    GPIO_PDIO(PORTA, 0) = 0;
    GPIO_PDIO(PORTA, 2) = 0;
    GPIO_PMD(PORTA) = (GPIO_PMD(PORTA) & ~0xFFu) | 0x11;
    delay_ms(5);
    return !(GPIO_PIN(PORTA) & (1u << 1));
}

/* About 0.2 s on the buzzer (PA12, push-pull); the pitch is rough. */
static void beep(void)
{
    GPIO_PMD(PORTA) = (GPIO_PMD(PORTA) & ~(3u << 24)) | (1u << 24);
    for (uint32_t n = 0; n < 1000; n++) {
        GPIO_PDIO(PORTA, 12) = n & 1;
        for (volatile uint32_t i = 0; i < 1000; i++)
            ;
    }
    GPIO_PDIO(PORTA, 12) = 0;
}

/* ---- screen ---- */

#ifdef BOOT_USB
/* The USB driver leaves no room for the panel driver in 4 KB: the screen
 * keeps its last picture, the host tool shows the progress. */
static void screen(void)
{
}

static void progress(uint32_t addr)
{
    (void)addr;
}
#else
/* No text (the font does not fit): an orange bar marks the bootloader,
 * a grey bar below fills green while writing. */
static void screen(void)
{
    panel_gpio_init();
    panel_init(0x28);
    panel_fill(0, 0, PANEL_W, PANEL_H, 0x0000);
    panel_fill(0, 0, PANEL_W, 44, 0xFC00);
    panel_fill(20, 200, 440, 24, 0x4208);
}

static void progress(uint32_t addr)
{
    uint32_t w = addr * 440 / APROM_SIZE;
    if (w)
        panel_fill(20, 200, w > 440 ? 440 : w, 24, 0x07E0);
}
#endif

/* ---- frames ---- */

static uint32_t get32(const uint8_t *p)
{
    return p[0] | (p[1] << 8) | (p[2] << 16) | ((uint32_t)p[3] << 24);
}

static void handle(int cmd, uint8_t *p, uint16_t len)
{
    static uint8_t out[256];
    uint32_t addr = len >= 4 ? get32(p) : 0;

    switch (cmd) {
    case CMD_PING: {
        static const char v[] = BL_VERSION;
        unsigned i;
        for (i = 0; i < sizeof(v); i++)
            out[i] = v[i];
        /* bit 2: bootloader, bit 4: rescue */
        out[i++] = 4 | (xtal_ok ? 1 : 0) | (rescue ? FLAG_RESCUE : 0);
        reply(cmd, ST_OK, out, i);
        return;
    }
    case CMD_BOOTLOADER:
        reply(cmd, ST_OK, 0, 0);
        return;
    case CMD_ERASE: {
        uint32_t n = len == 8 ? get32(p + 4) : 0;
        if (!n || addr % FLASH_PAGE || addr >= APROM_SIZE
            || n > APROM_SIZE - addr) {
            reply(cmd, ST_ARGS, 0, 0);
            return;
        }
        for (uint32_t a = addr; a < addr + n; a += FLASH_PAGE)
            if (isp(ISPCMD_ERASE, a, 0)) {
                reply(cmd, ST_FLASH, 0, 0);
                return;
            }
        reply(cmd, ST_OK, 0, 0);
        return;
    }
    case CMD_WRITE: {
        uint32_t n = len - 4;
        if (len < 8 || n % 4 || addr % 4 || addr >= APROM_SIZE
            || n > APROM_SIZE - addr) {
            reply(cmd, ST_ARGS, 0, 0);
            return;
        }
        for (uint32_t i = 0; i < n; i += 4) {
            uint32_t w = get32(p + 4 + i);
            if (isp(ISPCMD_PROGRAM, addr + i, &w)) {
                reply(cmd, ST_FLASH, 0, 0);
                return;
            }
        }
        progress(addr + n);
        reply(cmd, ST_OK, 0, 0);
        return;
    }
    case CMD_READ: {
        uint32_t n = len == 6 ? (p[4] | (p[5] << 8)) : 0;
        if (!n || n > sizeof(out) || n % 4 || addr % 4 || addr >= APROM_SIZE
            || n > APROM_SIZE - addr) {
            reply(cmd, ST_ARGS, 0, 0);
            return;
        }
        for (uint32_t i = 0; i < n; i += 4) {
            uint32_t w;
            if (isp(ISPCMD_READ, addr + i, &w)) {
                reply(cmd, ST_FLASH, 0, 0);
                return;
            }
            out[i] = w; out[i + 1] = w >> 8;
            out[i + 2] = w >> 16; out[i + 3] = w >> 24;
        }
        reply(cmd, ST_OK, out, n);
        return;
    }
    case CMD_RUN:
        if (!app_valid()) {
            reply(cmd, ST_ARGS, 0, 0);
            return;
        }
        reply(cmd, ST_OK, 0, 0);
        while (!(UA1_FSR & FSR_TE_FLAG))
            ;
        reboot_to(0);
        return;
    default:
        reply(cmd, ST_UNKNOWN, 0, 0);
        return;
    }
}

int main(void)
{
    static uint8_t p[4 + 256];
    uint32_t magic = BOOT_MAGIC_ADDR;

    BOOT_MAGIC_ADDR = 0;
    clock_init();
    /* constants instead of divisions keep libgcc out of the 4 KB */
    SYST_RVR = xtal_ok ? 48000 - 1 : 22118 - 1;
    SYST_CVR = 0;
    SYST_CSR = 5;               /* core clock, no interrupt */
    reg_unlock();
    CLK_AHBCLK |= AHBCLK_ISP_EN;
    FMC_ISPCON |= ISPCON_ISPEN;

    GCR_GPB_MFP |= (1u << 4) | (1u << 5);
    UA1_FCR = FCR_RFR | FCR_TFR;
    UA1_LCR = 3;
    /* 1 Mbaud: 12 MHz / (10 + 2), or 22.1184 MHz / (20 + 2) */
    UA1_BAUD = BAUD_MODE2 | (xtal_ok ? 10 : 20);

    int app_ok = app_valid();
    if (magic != BOOT_MAGIC_STAY && app_ok) {
        /* power-on entry: a finger on the screen keeps the bootloader,
         * otherwise wait briefly for a host on J1 */
        rescue = finger_down();
        if (rescue)
            beep();
        else if (rx(POWERON_WAIT) < 0)
            reboot_to(0);
    }
#ifdef BOOT_USB
    if (xtal_ok) {
        usb_init();             /* 100 ms disconnect, then enumeration */
        usb_on = 1;
    }
#endif
    screen();

    uint32_t last = ms;
    for (;;) {
        if (UA1_FSR & FSR_ERRORS)
            UA1_FSR = UA1_FSR & FSR_ERRORS;
        int b = rx(1000);
        if (b < 0) {
            if (app_ok && !rescue && ms - last > IDLE_TIMEOUT)
                reboot_to(0);
            continue;
        }
        if (b != 0xA5)
            continue;
        int cmd = rx(FRAME_TIMEOUT), l0 = rx(FRAME_TIMEOUT),
            l1 = rx(FRAME_TIMEOUT);
        if (cmd < 0 || l0 < 0 || l1 < 0)
            continue;
        uint16_t len = l0 | (l1 << 8);
        uint8_t crc = crc8(crc8(crc8(0, cmd), l0), l1);
        int ok = 1;
        for (uint16_t i = 0; i < len; i++) {
            int c = rx(FRAME_TIMEOUT);
            if (c < 0) {
                ok = 0;
                break;
            }
            crc = crc8(crc, c);
            if (i < sizeof(p))
                p[i] = c;
        }
        if (!ok)
            continue;
        int c = rx(FRAME_TIMEOUT);
        if (c < 0)
            continue;
        last = ms;
        if (c != crc)
            reply(cmd, ST_CRC, 0, 0);
        else if (len > sizeof(p))
            reply(cmd, ST_ARGS, 0, 0);
        else {
            handle(cmd, p, len);
            app_ok = app_valid();
        }
    }
}
