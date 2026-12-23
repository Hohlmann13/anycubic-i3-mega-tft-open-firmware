/* USB CDC-ACM device for the NUC120 (see usb_cdc.h).
 *
 * Hardware endpoints of the controller and their USB endpoints:
 *   HW 0  control IN   (EP 0)      HW 3  bulk OUT       (EP 0x02)
 *   HW 1  control OUT  (EP 0)      HW 4  interrupt IN   (EP 0x83, unused)
 *   HW 2  bulk IN      (EP 0x81)
 * USB SRAM: setup packet at 0, then 64 bytes per hardware endpoint and,
 * in the firmware, a second bulk OUT buffer after them.
 *
 * This file may be distributed under the terms of the GNU GPLv3 license.
 */
#include "nuc120.h"
#include "usb_cdc.h"

/* pid.codes test VID/PID: fine for development, not for a product */
#ifndef USB_VID
#define USB_VID         0x1209
#define USB_PID         0x0001
#endif

#define USBD(o)         REG32(0x40060000 + (o))
#define USB_INTEN       USBD(0x000)
#define USB_INTSTS      USBD(0x004)
#define USB_FADDR       USBD(0x008)
#define USB_EPSTS       USBD(0x00C)
#define USB_ATTR        USBD(0x010)
#define USB_FLDET       USBD(0x014)
#define USB_STBUFSEG    USBD(0x018)
#define USB_BUFSEG(n)   USBD(0x020 + 0x10 * (n))
#define USB_MXPLD(n)    USBD(0x024 + 0x10 * (n))
#define USB_CFG(n)      USBD(0x028 + 0x10 * (n))
#define USB_CFGP(n)     USBD(0x02C + 0x10 * (n))
#define USB_DRVSE0      USBD(0x090)
#define USB_SRAM        ((volatile uint8_t *)0x40060100)

#define INT_BUS         (1u << 0)
#define INT_USB         (1u << 1)
#define INT_FLDET       (1u << 2)
#define INT_WAKEUP      (1u << 3)
#define INT_EP(n)       (1u << (16 + (n)))
#define INT_SETUP       (1u << 31)
#define ATTR_USBRST     (1u << 0)
#define ATTR_RESUME     (1u << 2)
#define ATTR_USB_EN     (1u << 7)
/* byte access to the SRAM, PHY powered, D+ pull-up, controller and PHY on */
#define ATTR_ON         0x7D0u
#define CFG_OUT         (1u << 5)
#define CFG_IN          (2u << 5)
#define CFG_DSQ         (1u << 7)       /* next IN packet is DATA1 */
#define CFG_CSTALL      (1u << 9)       /* a SETUP clears the stall */
#define CFGP_CLRRDY     (1u << 0)
#define CFGP_SSTALL     (1u << 1)

enum { HW_CTRL_IN, HW_CTRL_OUT, HW_BULK_IN, HW_BULK_OUT, HW_INT_IN, HW_COUNT };
#define EP_BULK_IN      1
#define EP_BULK_OUT     2
#define EP_INT_IN       3
#define PKT             64
#define BUF(n)          (USB_SRAM + 8 + PKT * (n))
/* EPSTS of the bulk OUT endpoint: 2 = DATA0 received, 6 = DATA1 received */
#define BULK_OUT_PID()  ((USB_EPSTS >> (8 + 3 * HW_BULK_OUT)) & 7)

static const uint8_t dev_desc[18] = {
    18, 1, 0x00, 0x02,                  /* device, USB 2.0 */
    0x02, 0, 0, PKT,                    /* class CDC, 64 byte EP0 */
    USB_VID & 0xFF, USB_VID >> 8, USB_PID & 0xFF, USB_PID >> 8,
    0x00, 0x01,                         /* release 1.00 */
    0, 1, 0, 1,                         /* product string 1, 1 configuration */
};

static const uint8_t cfg_desc[67] = {
    9, 2, 67, 0, 2, 1, 0, 0x80, 50,     /* 2 interfaces, bus powered, 100 mA */
    /* interface 0: CDC control, ACM, no AT command protocol (keeps modem
     * managers away) */
    9, 4, 0, 0, 1, 0x02, 0x02, 0x00, 0,
    5, 0x24, 0x00, 0x10, 0x01,          /* header, CDC 1.10 */
    5, 0x24, 0x01, 0x00, 1,             /* call management: data on interface 1 */
    4, 0x24, 0x02, 0x02,                /* ACM: line coding, control line state */
    5, 0x24, 0x06, 0, 1,                /* union: control 0, data 1 */
    7, 5, 0x80 | EP_INT_IN, 0x03, 8, 0, 255,
    /* interface 1: CDC data */
    9, 4, 1, 0, 2, 0x0A, 0, 0, 0,
    7, 5, 0x80 | EP_BULK_IN, 0x02, PKT, 0, 0,
    7, 5, EP_BULK_OUT, 0x02, PKT, 0, 0,
};

static const uint8_t str_lang[4] = { 4, 3, 0x09, 0x04 };
static const uint8_t str_product[14] = {
    14, 3, 'M', 0, 'E', 0, 'L', 0, '0', 0, '0', 0, '7', 0,
};

/* 1000000 baud 8N1, only stored for the host */
static uint8_t line_coding[7] = { 0x40, 0x42, 0x0F, 0x00, 0, 0, 8 };

volatile uint8_t usb_rx_pending;
static volatile uint8_t config, tx_busy;
static uint8_t addr, addr_pending, line_out, rx_last_pid, small[2];
static uint8_t tx_buf[PKT], tx_len, tx_full;

#ifndef USB_POLLED
/* Bulk OUT receives into two packet buffers in turn (the second one sits
 * after the last endpoint's). When the ring has room for the next packet
 * too, the endpoint is armed on the other buffer before the received one
 * is copied, so the host does not meet a NAK between packets. This
 * matters: the Raspberry Pi 3's USB host waits a whole 1 ms frame after
 * every NAK, which held the link to one packet (64 bytes) per ms. */
#define RX_ALT          HW_COUNT
static uint8_t rx_seg = HW_BULK_OUT;    /* buffer the endpoint receives into */
static uint8_t rx_void;                 /* data_reset() was called */

static void rx_use(uint8_t seg)
{
    rx_seg = seg;
    USB_BUFSEG(HW_BULK_OUT) = 8 + PKT * seg;
}
#endif
static const uint8_t *ctl_ptr;
static uint8_t ctl_left;

static void arm_in(int ep, const uint8_t *p, unsigned n)
{
    volatile uint8_t *b = BUF(ep);
    for (unsigned i = 0; i < n; i++)
        b[i] = p[i];
    USB_MXPLD(ep) = n;
}

static void ctl_next(void)
{
    unsigned n = ctl_left > PKT ? PKT : ctl_left;
    arm_in(HW_CTRL_IN, ctl_ptr, n);
    ctl_ptr += n;
    ctl_left -= n;
}

/* zero-length DATA1 packet: status stage of a request without data */
static void status_in(void)
{
    USB_CFG(HW_CTRL_IN) |= CFG_DSQ;
    USB_MXPLD(HW_CTRL_IN) = 0;
}

static void data_reset(void)
{
    for (int i = HW_BULK_IN; i < HW_COUNT; i++) {
        USB_CFGP(i) = CFGP_CLRRDY;      /* also clears a stall */
        USB_CFG(i) &= ~CFG_DSQ;
    }
    tx_busy = 0;
    tx_len = 0;
    tx_full = 0;
    usb_rx_pending = 0;
    rx_last_pid = 0;
#ifndef USB_POLLED
    rx_use(HW_BULK_OUT);
    rx_void = 1;
#endif
    if (config)
        USB_MXPLD(HW_BULK_OUT) = PKT;   /* ready to receive */
}

static void bus_reset(void)
{
    config = 0;
    USB_CFG(HW_CTRL_IN) &= ~CFG_DSQ;
    USB_CFG(HW_CTRL_OUT) &= ~CFG_DSQ;
    data_reset();
    USB_FADDR = 0;
    addr_pending = 0;
    ctl_left = 0;
    line_out = 0;
}

static void setup(void)
{
    volatile uint8_t *s = USB_SRAM;     /* STBUFSEG = 0 */
    unsigned type = s[0], req = s[1], val = s[2], desc = s[3];
    unsigned len = s[6] | (s[7] << 8);
    const uint8_t *d = small;
    unsigned n = 0;

    USB_CFGP(HW_CTRL_IN) = CFGP_CLRRDY;
    USB_CFGP(HW_CTRL_OUT) = CFGP_CLRRDY;
    ctl_left = 0;
    line_out = 0;
    small[0] = small[1] = 0;

    if ((type & 0x60) == 0x00) {        /* standard requests */
        switch (req) {
        case 0x00:                      /* GET_STATUS */
            n = 2;
            break;
        case 0x0A:                      /* GET_INTERFACE */
            n = 1;
            break;
        case 0x08:                      /* GET_CONFIGURATION */
            small[0] = config;
            n = 1;
            break;
        case 0x01:                      /* CLEAR_FEATURE: endpoint halt */
            if ((type & 0x1F) == 2)
                data_reset();
            break;
        case 0x03:                      /* SET_FEATURE */
        case 0x0B:                      /* SET_INTERFACE */
            break;
        case 0x05:                      /* SET_ADDRESS: after the status stage */
            addr = val & 0x7F;
            addr_pending = 1;
            break;
        case 0x06:                      /* GET_DESCRIPTOR */
            if (desc == 1) {
                d = dev_desc;
                n = sizeof(dev_desc);
            } else if (desc == 2) {
                d = cfg_desc;
                n = sizeof(cfg_desc);
            } else if (desc == 3 && val == 0) {
                d = str_lang;
                n = sizeof(str_lang);
            } else if (desc == 3 && val == 1) {
                d = str_product;
                n = sizeof(str_product);
            } else
                goto stall;
            break;
        case 0x09:                      /* SET_CONFIGURATION */
            config = val;
            data_reset();
            break;
        default:
            goto stall;
        }
    } else if ((type & 0x60) == 0x20) { /* CDC class requests */
        switch (req) {
        case 0x20:                      /* SET_LINE_CODING: 7 bytes follow */
            line_out = 1;
            USB_MXPLD(HW_CTRL_OUT) = PKT;
            return;
        case 0x21:                      /* GET_LINE_CODING */
            d = line_coding;
            n = sizeof(line_coding);
            break;
        case 0x22:                      /* SET_CONTROL_LINE_STATE */
        case 0x23:                      /* SEND_BREAK */
            break;
        default:
            goto stall;
        }
    } else
        goto stall;

    if (type & 0x80) {                  /* data to the host, then OUT status */
        ctl_ptr = d;
        ctl_left = n < len ? n : len;
        USB_CFG(HW_CTRL_IN) |= CFG_DSQ;
        ctl_next();
        USB_MXPLD(HW_CTRL_OUT) = PKT;
    } else
        status_in();
    return;
stall:
    USB_CFGP(HW_CTRL_IN) = CFGP_SSTALL;
    USB_CFGP(HW_CTRL_OUT) = CFGP_SSTALL;
}

void usb_rx_kick(void)
{
    if (!usb_rx_pending)
        return;
    unsigned n = USB_MXPLD(HW_BULK_OUT);    /* received length */
    unsigned space = usb_rx_space();
    if (space < n)
        return;
#ifdef USB_POLLED
    volatile uint8_t *b = BUF(HW_BULK_OUT);
    for (unsigned i = 0; i < n; i++)
        usb_rx_put(b[i]);
    usb_rx_pending = 0;
    USB_MXPLD(HW_BULK_OUT) = PKT;
#else
    /* Callers run with interrupts off (USB interrupt or usb_kick), so the
     * next packet's event waits until this copy is done. */
    volatile uint8_t *b = BUF(rx_seg);
    usb_rx_pending = 0;
    int early = space >= n + PKT;
    if (early) {
        rx_use(rx_seg == HW_BULK_OUT ? RX_ALT : HW_BULK_OUT);
        USB_MXPLD(HW_BULK_OUT) = PKT;
    }
    for (unsigned i = 0; i < n; i++)
        usb_rx_put(b[i]);
    if (!early)
        USB_MXPLD(HW_BULK_OUT) = PKT;
#endif
}

void usb_poll(void)
{
    uint32_t sts = USB_INTSTS;

    /* Clear what was seen; USB_STS (bit 1) clears together with the
     * endpoint and setup flags. Writing it would also clear endpoint
     * events that arrive in the meantime. */
    USB_INTSTS = sts & ~INT_USB;

    if (sts & INT_FLDET) {
        if (USB_FLDET & 1)
            USB_ATTR |= ATTR_ON;
        else {
            USB_ATTR &= ~ATTR_USB_EN;
            bus_reset();
        }
    }
    if (sts & INT_BUS) {
        uint32_t a = USB_ATTR;
        if (a & (ATTR_USBRST | ATTR_RESUME))
            USB_ATTR |= ATTR_ON;
        if (a & ATTR_USBRST)
            bus_reset();
    }
    if (sts & INT_SETUP)
        setup();                        /* older control events are stale */
    else {
        if (sts & INT_EP(HW_CTRL_IN)) {
            if (ctl_left)
                ctl_next();
            else if (addr_pending) {
                USB_FADDR = addr;
                addr_pending = 0;
            }
        }
        if ((sts & INT_EP(HW_CTRL_OUT)) && line_out) {
            unsigned n = USB_MXPLD(HW_CTRL_OUT);
            volatile uint8_t *b = BUF(HW_CTRL_OUT);
            for (unsigned i = 0; i < n && i < sizeof(line_coding); i++)
                line_coding[i] = b[i];
            line_out = 0;
            status_in();
        }
    }
    if (sts & INT_EP(HW_BULK_IN))
        tx_busy = 0;
#ifndef USB_POLLED
    /* A packet that arrived just before the bus reset or the new
     * configuration handled above is void. Its data PID must not be
     * remembered either: the first new packet would look like a repeat. */
    if (rx_void) {
        rx_void = 0;
        sts &= ~INT_EP(HW_BULK_OUT);
    }
#endif
    if (sts & INT_EP(HW_BULK_OUT)) {
        /* A packet with the same data PID as the last one is a repeat
         * (the host missed our ACK): take it again, keep the old data. */
        unsigned pid = BULK_OUT_PID();
        if ((pid == 2 || pid == 6) && pid == rx_last_pid)
            USB_MXPLD(HW_BULK_OUT) = PKT;
        else {
            rx_last_pid = pid;
            usb_rx_pending = 1;
        }
    }
    usb_rx_kick();
}

int usb_ready(void)
{
    return config != 0;
}

/* Waits until the bulk IN buffer is free; gives up after 100 ms (nobody
 * reads) and drops the packet that was waiting. */
static void tx_wait(void)
{
    uint32_t t = millis();
    while (tx_busy) {
#ifdef USB_POLLED
        usb_poll();
#endif
        if (!config || millis() - t > 100) {
            USB_CFGP(HW_BULK_IN) = CFGP_CLRRDY;
            tx_busy = 0;
        }
    }
}

static void tx_packet(void)
{
    tx_wait();
    if (config) {
        tx_full = tx_len == PKT;
        tx_busy = 1;
        arm_in(HW_BULK_IN, tx_buf, tx_len);
    }
    tx_len = 0;
}

void usb_putc(uint8_t b)
{
    if (!config)
        return;
    tx_buf[tx_len++] = b;
    if (tx_len == PKT)
        tx_packet();
}

void usb_flush(void)
{
    /* after a full packet, a zero-length packet ends the transfer */
    if (tx_len || tx_full)
        tx_packet();
    tx_wait();
}

void usb_init(void)
{
    reg_unlock();
    CLK_APBCLK |= APBCLK_USBD_EN;
    GCR_IPRSTC2 |= IPRSTC2_USBD_RST;
    GCR_IPRSTC2 &= ~IPRSTC2_USBD_RST;

    USB_ATTR = ATTR_ON;
    USB_DRVSE0 = 1;                     /* look disconnected while setting up */
    USB_STBUFSEG = 0;
    USB_CFG(HW_CTRL_IN) = CFG_CSTALL | CFG_IN;
    USB_CFG(HW_CTRL_OUT) = CFG_CSTALL | CFG_OUT;
    USB_CFG(HW_BULK_IN) = CFG_IN | EP_BULK_IN;
    USB_CFG(HW_BULK_OUT) = CFG_OUT | EP_BULK_OUT;
    USB_CFG(HW_INT_IN) = CFG_IN | EP_INT_IN;
    for (int i = 0; i < HW_COUNT; i++)
        USB_BUFSEG(i) = 8 + PKT * i;
    bus_reset();
    delay_ms(100);                      /* the host notices the disconnect */
    USB_DRVSE0 = 0;
    USB_INTSTS = INT_SETUP | (0x3Fu << 16) | INT_WAKEUP | INT_FLDET | INT_BUS;
    USB_INTEN = INT_BUS | INT_USB | INT_FLDET;
}
