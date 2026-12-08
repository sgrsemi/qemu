/*
 * Tasman RV32 SoC and emulation board.
 *
 * SPDX-License-Identifier: GPL-2.0-or-later
 */

#include "qemu/osdep.h"
#include "qapi/error.h"
#include "qemu/error-report.h"
#include "qemu/log.h"
#include "qemu/module.h"
#include "qemu/host-utils.h"
#include "qemu/sockets.h"
#include "qemu/timer.h"
#include "hw/boards.h"
#include "hw/loader.h"
#include "hw/sysbus.h"
#include "hw/qdev-properties.h"
#include "hw/qdev-properties-system.h"
#include "hw/intc/nuclei_eclic.h"
#include "hw/intc/nuclei_systimer.h"
#include "hw/misc/nuclei_iregion.h"
#include "hw/misc/unimp.h"
#include "hw/riscv/boot.h"
#include "hw/riscv/riscv_hart.h"
#include "hw/riscv/tasman_rfpll.h"
#include "migration/vmstate.h"
#include "migration/blocker.h"
#include "target/riscv/cpu.h"
#include "fpu/softfloat.h"
#include "chardev/char-fe.h"
#include "sysemu/runstate.h"
#include "sysemu/sysemu.h"
#include "elf.h"

#define TYPE_TASMAN_CPU RISCV_CPU_TYPE_NAME("nuclei-tasman")
#define TYPE_TASMAN_UART "tasman-uart"
#define TYPE_TASMAN_SYSC "tasman-sysc"
#define TYPE_TASMAN_ADC "tasman-adc"
#define TYPE_TASMAN_MACHINE MACHINE_TYPE_NAME("tasman_emu")

#define TASMAN_BOOTROM_BASE 0x00000000
#define TASMAN_BOOTROM_SIZE 0x4000
#define TASMAN_FLASH_BASE   0x08000000
#define TASMAN_FLASH_SIZE   0x20000
#define TASMAN_SRAM_BASE    0x20000000
#define TASMAN_SRAM_SIZE    0x40000
#define TASMAN_DLM_BASE     0x90000000
#define TASMAN_DLM_SIZE     0x2000
#define TASMAN_IREGION_BASE 0x18000000
#define TASMAN_ECLIC_BASE   0x18020000
#define TASMAN_TIMER_BASE   0x18030000
#define TASMAN_UART_BASE    0x40002000
#define TASMAN_SYSC_BASE    0x40000000
#define TASMAN_ADC1_BASE    0x43000000
#define TASMAN_ADC2_BASE    0x43001000
#define TASMAN_RFPLL_BASE   0x40005000
#define TASMAN_MCFG_INFO_ECLIC (1 << 2)

/* Byte offsets in the SYSC MMIO region, matching the RTL register definitions. */
enum {
    MMR_OFFSET_SYSC_CHIP_ID = 0x000,
    MMR_OFFSET_SYSC_SR = 0x004,
    MMR_OFFSET_SYSC_SP = 0x008,
    MMR_OFFSET_SYSC_REV_ID = 0x00c,
    MMR_OFFSET_SYSC_LPC_CR = 0x010,
    MMR_OFFSET_SYSC_LPC_CR2 = 0x014,
    MMR_OFFSET_SYSC_SMR = 0x018,
    MMR_OFFSET_SYSC_PMR = 0x01c,
    MMR_OFFSET_SYSC_WTC = 0x020,
    MMR_OFFSET_SYSC_WTF = 0x024,
    MMR_OFFSET_SYSC_PMU_TRIM0 = 0xf00,
    MMR_OFFSET_SYSC_PMU_CR = 0xf04,
    MMR_OFFSET_SYSC_CKG_CR = 0xf0c,
    MMR_OFFSET_SYSC_CKG_TRIM = 0xf10,
};

enum {
    /* Dense indices into regs[]; unlike the enum above, these are not offsets. */
    SYSC_REG_ARRAY_INDEX_SP,
    SYSC_REG_ARRAY_INDEX_LPC_CR,
    SYSC_REG_ARRAY_INDEX_LPC_CR2,
    SYSC_REG_ARRAY_INDEX_SMR,
    SYSC_REG_ARRAY_INDEX_PMR,
    SYSC_REG_ARRAY_INDEX_WTC,
    SYSC_REG_ARRAY_INDEX_PMU_TRIM0,
    SYSC_REG_ARRAY_INDEX_PMU_CR,
    SYSC_REG_ARRAY_INDEX_CKG_CR,
    SYSC_REG_ARRAY_INDEX_CKG_TRIM,
    SYSC_REG_COUNT,
};

typedef struct TasmanSYSC {
    SysBusDevice parent_obj;
    MemoryRegion mmio;
    uint32_t regs[SYSC_REG_COUNT];
} TasmanSYSC;

OBJECT_DECLARE_SIMPLE_TYPE(TasmanSYSC, TASMAN_SYSC)

static int tasman_sysc_reg_index(hwaddr offset)
{
    switch (offset) {
    case MMR_OFFSET_SYSC_SP: return SYSC_REG_ARRAY_INDEX_SP;
    case MMR_OFFSET_SYSC_LPC_CR: return SYSC_REG_ARRAY_INDEX_LPC_CR;
    case MMR_OFFSET_SYSC_LPC_CR2: return SYSC_REG_ARRAY_INDEX_LPC_CR2;
    case MMR_OFFSET_SYSC_SMR: return SYSC_REG_ARRAY_INDEX_SMR;
    case MMR_OFFSET_SYSC_PMR: return SYSC_REG_ARRAY_INDEX_PMR;
    case MMR_OFFSET_SYSC_WTC: return SYSC_REG_ARRAY_INDEX_WTC;
    case MMR_OFFSET_SYSC_PMU_TRIM0: return SYSC_REG_ARRAY_INDEX_PMU_TRIM0;
    case MMR_OFFSET_SYSC_PMU_CR: return SYSC_REG_ARRAY_INDEX_PMU_CR;
    case MMR_OFFSET_SYSC_CKG_CR: return SYSC_REG_ARRAY_INDEX_CKG_CR;
    case MMR_OFFSET_SYSC_CKG_TRIM: return SYSC_REG_ARRAY_INDEX_CKG_TRIM;
    default: return -1;
    }
}

static void tasman_sysc_reset(DeviceState *dev)
{
    TasmanSYSC *s = TASMAN_SYSC(dev);

    memset(s->regs, 0, sizeof(s->regs));
    s->regs[SYSC_REG_ARRAY_INDEX_PMU_TRIM0] = 0x01e00810;
    s->regs[SYSC_REG_ARRAY_INDEX_PMU_CR] = 1;
    s->regs[SYSC_REG_ARRAY_INDEX_CKG_CR] = 1;
}

static uint64_t tasman_sysc_read(void *opaque, hwaddr offset, unsigned size)
{
    TasmanSYSC *s = opaque;
    int index = tasman_sysc_reg_index(offset);

    if (index >= 0) {
        return s->regs[index];
    }
    switch (offset) {
    case MMR_OFFSET_SYSC_CHIP_ID:
        return 0x5555aaaa;
    case MMR_OFFSET_SYSC_REV_ID:
        return 1700;
    case MMR_OFFSET_SYSC_SR:
    case MMR_OFFSET_SYSC_WTF:
        return 0;
    default:
        qemu_log_mask(LOG_GUEST_ERROR, "tasman-sysc: invalid read 0x%"
                      HWADDR_PRIx "\n", offset);
        return 0;
    }
}

static void tasman_sysc_write(void *opaque, hwaddr offset, uint64_t value,
                              unsigned size)
{
    TasmanSYSC *s = opaque;
    int index = tasman_sysc_reg_index(offset);

    if (index == SYSC_REG_ARRAY_INDEX_SMR) {
        uint32_t toggle = 0x88;

        s->regs[index] = (value & ~toggle) |
                         ((s->regs[index] ^ value) & toggle);
    } else if (index >= 0) {
        s->regs[index] = value;
    } else if (offset != MMR_OFFSET_SYSC_CHIP_ID &&
               offset != MMR_OFFSET_SYSC_SR &&
               offset != MMR_OFFSET_SYSC_REV_ID &&
               offset != MMR_OFFSET_SYSC_WTF) {
        qemu_log_mask(LOG_GUEST_ERROR, "tasman-sysc: invalid write 0x%"
                      HWADDR_PRIx "\n", offset);
    }

    if (index >= 0 && index != SYSC_REG_ARRAY_INDEX_SP) {
        qemu_log_mask(LOG_UNIMP, "tasman-sysc: hardware effects of register "
                      "write 0x%" HWADDR_PRIx " are not modeled\n", offset);
    } else if (offset == MMR_OFFSET_SYSC_WTF) {
        qemu_log_mask(LOG_UNIMP, "tasman-sysc: watchdog feed not modeled\n");
    }
}

static const MemoryRegionOps tasman_sysc_ops = {
    .read = tasman_sysc_read,
    .write = tasman_sysc_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid.min_access_size = 4,
    .valid.max_access_size = 4,
};

static void tasman_sysc_init(Object *obj)
{
    TasmanSYSC *s = TASMAN_SYSC(obj);

    memory_region_init_io(&s->mmio, obj, &tasman_sysc_ops, s,
                          TYPE_TASMAN_SYSC, 0x1000);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->mmio);
}

static const VMStateDescription vmstate_tasman_sysc = {
    .name = TYPE_TASMAN_SYSC,
    .version_id = 1,
    .minimum_version_id = 1,
    .fields = (const VMStateField[]) {
        VMSTATE_UINT32_ARRAY(regs, TasmanSYSC, SYSC_REG_COUNT),
        VMSTATE_END_OF_LIST()
    },
};

static void tasman_sysc_class_init(ObjectClass *oc, void *data)
{
    DeviceClass *dc = DEVICE_CLASS(oc);

    dc->reset = tasman_sysc_reset;
    dc->vmsd = &vmstate_tasman_sysc;
}

typedef struct TasmanUART {
    SysBusDevice parent_obj;
    MemoryRegion mmio;
    CharBackend chr;
    qemu_irq irq;
    uint32_t ctrl;
    uint32_t int_en;
    uint32_t pending;
    uint32_t div;
} TasmanUART;

OBJECT_DECLARE_SIMPLE_TYPE(TasmanUART, TASMAN_UART)

enum {
    UART_DATA = 0x00,
    UART_STATUS = 0x04,
    UART_CTRL = 0x08,
    UART_INT_EN = 0x0c,
    UART_IP = 0x10,
    UART_DIV = 0x14,
    UART_HWINFO = 0x18,
};

static void tasman_uart_update_irq(TasmanUART *s)
{
    qemu_set_irq(s->irq, !!(s->int_en & (s->pending | 1)));
}

static void tasman_uart_reset(DeviceState *dev)
{
    TasmanUART *s = TASMAN_UART(dev);

    s->ctrl = 0;
    s->int_en = 0;
    s->pending = 0;
    s->div = 0;
    tasman_uart_update_irq(s);
}

static uint64_t tasman_uart_read(void *opaque, hwaddr offset, unsigned size)
{
    TasmanUART *s = opaque;

    switch (offset) {
    case UART_DATA:
        return 0;
    case UART_STATUS:
        return (1 << 0) | (1 << 2) | (1 << 8);
    case UART_CTRL:
        return s->ctrl;
    case UART_INT_EN:
        return s->int_en;
    case UART_IP:
        return s->pending | 1;
    case UART_DIV:
        return s->div;
    case UART_HWINFO:
        return 16;
    default:
        qemu_log_mask(LOG_GUEST_ERROR, "tasman-uart: invalid read 0x%"
                      HWADDR_PRIx "\n", offset);
        return 0;
    }
}

static void tasman_uart_write(void *opaque, hwaddr offset, uint64_t value,
                              unsigned size)
{
    TasmanUART *s = opaque;
    uint8_t ch = value;

    switch (offset) {
    case UART_DATA:
        if (s->ctrl & 1) {
            if (qemu_chr_fe_write_all(&s->chr, &ch, 1) < 0) {
                error_report("tasman-uart: failed to write to serial backend");
            }
            s->pending |= 2;
        }
        break;
    case UART_CTRL:
        if (value & (1 << 7)) {
            tasman_uart_reset(DEVICE(s));
        } else {
            s->ctrl = value & 0x7f;
        }
        break;
    case UART_INT_EN:
        s->int_en = value & 0xf;
        break;
    case UART_IP:
        s->pending &= value;
        break;
    case UART_DIV:
        s->div = value & 0xffff;
        break;
    default:
        qemu_log_mask(LOG_GUEST_ERROR, "tasman-uart: invalid write 0x%"
                      HWADDR_PRIx "\n", offset);
        break;
    }
    tasman_uart_update_irq(s);
}

static const MemoryRegionOps tasman_uart_ops = {
    .read = tasman_uart_read,
    .write = tasman_uart_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid.min_access_size = 4,
    .valid.max_access_size = 4,
};

static void tasman_uart_init(Object *obj)
{
    TasmanUART *s = TASMAN_UART(obj);

    memory_region_init_io(&s->mmio, obj, &tasman_uart_ops, s,
                          TYPE_TASMAN_UART, 0x1000);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->mmio);
    sysbus_init_irq(SYS_BUS_DEVICE(obj), &s->irq);
}

static Property tasman_uart_properties[] = {
    DEFINE_PROP_CHR("chardev", TasmanUART, chr),
    DEFINE_PROP_END_OF_LIST(),
};

static int tasman_uart_post_load(void *opaque, int version_id)
{
    tasman_uart_update_irq(opaque);
    return 0;
}

static const VMStateDescription vmstate_tasman_uart = {
    .name = TYPE_TASMAN_UART,
    .version_id = 1,
    .minimum_version_id = 1,
    .post_load = tasman_uart_post_load,
    .fields = (const VMStateField[]) {
        VMSTATE_UINT32(ctrl, TasmanUART),
        VMSTATE_UINT32(int_en, TasmanUART),
        VMSTATE_UINT32(pending, TasmanUART),
        VMSTATE_UINT32(div, TasmanUART),
        VMSTATE_END_OF_LIST()
    },
};

static void tasman_uart_class_init(ObjectClass *oc, void *data)
{
    DeviceClass *dc = DEVICE_CLASS(oc);

    dc->reset = tasman_uart_reset;
    dc->vmsd = &vmstate_tasman_uart;
    device_class_set_props(dc, tasman_uart_properties);
}

enum {
    ADC_CR,
    ADC_CH0_TRFL,
    ADC_CH0_TRFT,
    ADC_CH0_TRCLT,
    ADC_CH0_TRCFG,
    ADC_CH0_DST_BASE,
    ADC_CH0_DST_INCR,
    ADC_CH0_DST_INCRX,
    ADC_CH0_STATUS,
    ADC_TRIM0,
    ADC_ABCR,
    ADC_REG_COUNT,
};

enum {
    ADC_SR_OFFSET = 0x00,
    ADC_CR_OFFSET = 0x04,
    ADC_DR_OFFSET = 0x08,
    ADC_CH0_STATUS_OFFSET = 0x3c,
};

typedef struct TasmanADC {
    SysBusDevice parent_obj;
    MemoryRegion mmio;
    qemu_irq irq;
    uint32_t regs[ADC_REG_COUNT];
    bool connected;
    char *stimulus;
    uint32_t clock_hz;
    uint32_t vref_uv;
    Error *migration_blocker;
    int socket;
    QEMUTimer timer;
    int64_t epoch_ns;
    uint64_t cycle;
    uint32_t period;
    uint32_t samples;
    uint32_t transferred;
    uint32_t chirps;
    uint32_t row;
    uint32_t increment_index;
    uint16_t fifo[8];
    uint8_t fifo_head;
    uint8_t fifo_count;
    int16_t first;
    uint16_t last;
    bool failed;
    uint32_t sequence;
    uint32_t buffered;
    uint32_t buffer_pos;
    int32_t voltage[64];
} TasmanADC;

OBJECT_DECLARE_SIMPLE_TYPE(TasmanADC, TASMAN_ADC)

enum {
    ADC_EN = 1 << 0,
    ADC_CONT = 1 << 1,
    ADC_BUF = 1 << 2,
    ADC_DMA_PAUSE = 1 << 3,
    ADC_SEXT = 1 << 5,
    ADC_DMA_EN = 1 << 6,
    ADC_IE = 1 << 7,
};

static void tasman_adc_update_irq(TasmanADC *s)
{
    qemu_set_irq(s->irq, !!((s->regs[ADC_CR] & ADC_IE) &&
                            (s->regs[ADC_CH0_STATUS] & 3)));
}

static void tasman_adc_disconnect(TasmanADC *s)
{
    if (s->socket >= 0) {
        close(s->socket);
        s->socket = -1;
    }
    s->buffered = s->buffer_pos = 0;
}

static bool tasman_adc_socket_wait(int fd, bool write, int64_t deadline)
{
    GPollFD pfd = { .fd = fd, .events = write ? G_IO_OUT : G_IO_IN };

    for (;;) {
        int64_t remaining = deadline - g_get_monotonic_time();
        int ret;

        if (remaining <= 0) {
            errno = ETIMEDOUT;
            return false;
        }
        ret = qemu_poll_ns(&pfd, 1, remaining * 1000);
        if (ret > 0) {
            return true;
        }
        if (ret == 0) {
            errno = ETIMEDOUT;
            return false;
        }
        if (errno != EINTR) {
            return false;
        }
    }
}

static int tasman_adc_connect_addr(int family, int socktype, int protocol,
                                   const struct sockaddr *addr,
                                   socklen_t addrlen)
{
    int fd, result, socket_errno;
    socklen_t len = sizeof(socket_errno);

    fd = qemu_socket(family, socktype, protocol);
    if (fd < 0) {
        return -1;
    }
    if (qemu_socket_try_set_nonblock(fd) < 0) {
        goto fail;
    }
    result = connect(fd, addr, addrlen);
    if (result < 0 && errno == EINPROGRESS) {
        if (!tasman_adc_socket_wait(fd, true, g_get_monotonic_time() +
                                             5000000)) {
            goto fail;
        }
        if (getsockopt(fd, SOL_SOCKET, SO_ERROR, &socket_errno, &len) < 0) {
            goto fail;
        }
        if (socket_errno) {
            errno = socket_errno;
            goto fail;
        }
    } else if (result < 0) {
        goto fail;
    }
    return fd;

fail:
    result = errno;
    close(fd);
    errno = result;
    return -1;
}

static int tasman_adc_connect_tcp(const char *spec, Error **errp)
{
    struct addrinfo hints = { .ai_socktype = SOCK_STREAM };
    struct addrinfo *res = NULL, *ai;
    g_autofree char *host = NULL;
    const char *colon = strrchr(spec, ':');
    int fd = -1, err = 0, one = 1;

    if (!colon || colon == spec || !colon[1]) {
        error_setg(errp, "tasman-adc: expected 'tcp:HOST:PORT', got '%s'",
                   spec);
        return -1;
    }
    host = g_strndup(spec, colon - spec);
    if (host[0] == '[' && host[strlen(host) - 1] == ']') {
        memmove(host, host + 1, strlen(host) - 2);
        host[strlen(host) - 2] = '\0';
    }
    err = getaddrinfo(host, colon + 1, &hints, &res);
    if (err) {
        error_setg(errp, "tasman-adc: cannot resolve '%s': %s", spec,
                   gai_strerror(err));
        return -1;
    }
    err = 0;
    for (ai = res; ai; ai = ai->ai_next) {
        fd = tasman_adc_connect_addr(ai->ai_family, ai->ai_socktype,
                                     ai->ai_protocol, ai->ai_addr,
                                     ai->ai_addrlen);
        if (fd >= 0) {
            break;
        }
        err = errno;
    }
    freeaddrinfo(res);
    if (fd < 0) {
        error_setg_errno(errp, err, "tasman-adc: cannot connect to '%s'",
                         spec);
        return -1;
    }
    setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof(one));
    return fd;
}

/* "tcp:HOST:PORT" selects TCP; anything else is a Unix socket path. */
static int tasman_adc_connect(const char *path, Error **errp)
{
    struct sockaddr_un addr = { .sun_family = AF_UNIX };
    int fd;

    if (g_str_has_prefix(path, "tcp:")) {
        return tasman_adc_connect_tcp(path + 4, errp);
    }
    if (strlen(path) >= sizeof(addr.sun_path)) {
        error_setg(errp, "tasman-adc: stimulus socket path is too long");
        return -1;
    }
    g_strlcpy(addr.sun_path, path, sizeof(addr.sun_path));
    fd = tasman_adc_connect_addr(PF_UNIX, SOCK_STREAM, 0,
                                 (struct sockaddr *)&addr, sizeof(addr));
    if (fd < 0) {
        error_setg_errno(errp, errno, "tasman-adc: cannot connect to '%s'",
                         path);
    }
    return fd;
}

static bool tasman_adc_socket_io(int fd, uint8_t *buf, size_t size, bool write)
{
    int64_t deadline = g_get_monotonic_time() + 5000000;

    while (size) {
        ssize_t n;

        if (!tasman_adc_socket_wait(fd, write, deadline)) {
            return false;
        }
        n = write ? send(fd, buf, size, 0) : recv(fd, buf, size, 0);
        if (n <= 0) {
            if (n < 0 && (errno == EINTR || errno == EAGAIN ||
                          errno == EWOULDBLOCK)) {
                continue;
            }
            return false;
        }
        buf += n;
        size -= n;
    }
    return true;
}

static int64_t tasman_adc_time(TasmanADC *s, uint64_t cycle)
{
    return s->epoch_ns + muldiv64(cycle, NANOSECONDS_PER_SECOND, s->clock_hz);
}

static bool tasman_adc_stimulus(TasmanADC *s, uint16_t *sample)
{
    if (s->buffer_pos == s->buffered) {
        uint8_t request[16 + 64 * 8];
        uint8_t response[16 + 64 * 4];
        uint32_t count = 64;
        uint32_t limit = (s->regs[ADC_CR] >> 11) & 0x1ff;
        Error *err = NULL;

        if (limit) {
            count = MIN(count, limit - s->samples);
        }
        if (s->socket < 0) {
            s->socket = tasman_adc_connect(s->stimulus, &err);
            if (s->socket < 0) {
                error_report_err(err);
                goto fail;
            }
        }
        memcpy(request, "TADC", 4);
        stl_le_p(request + 4, 1);
        stl_le_p(request + 8, count);
        stl_le_p(request + 12, s->sequence);
        for (unsigned int i = 0; i < count; i++) {
            stq_le_p(request + 16 + i * 8,
                     tasman_adc_time(s, s->cycle + (uint64_t)i * s->period));
        }
        if (!tasman_adc_socket_io(s->socket, request, 16 + count * 8, true) ||
            !tasman_adc_socket_io(s->socket, response, 16 + count * 4, false) ||
            memcmp(response, "TADR", 4) || ldl_le_p(response + 4) != 1 ||
            ldl_le_p(response + 8) != count ||
            ldl_le_p(response + 12) != s->sequence) {
            error_report("tasman-adc: stimulus connection failed or returned "
                         "an invalid response");
            goto fail;
        }
        for (unsigned int i = 0; i < count; i++) {
            s->voltage[i] = (int32_t)ldl_le_p(response + 16 + i * 4);
        }
        s->sequence++;
        s->buffered = count;
        s->buffer_pos = 0;
    }
    int32_t uv = s->voltage[s->buffer_pos++];

    *sample = uv <= 0 ? 0 : (uint32_t)uv >= s->vref_uv ? 4095 :
              (uint64_t)uv * 4096 / s->vref_uv;
    return true;

fail:
    tasman_adc_disconnect(s);
    s->failed = true;
    qemu_system_vmstop_request_prepare();
    qemu_system_vmstop_request(RUN_STATE_IO_ERROR);
    return false;
}

static uint32_t tasman_adc_period(uint32_t cr)
{
    switch ((cr >> 8) & 7) {
    case 0:
    case 1:
    case 2:
        return 8;
    case 3:
        return 4;
    case 4:
        return 16;
    case 5:
        return 32;
    case 6:
        return (cr >> 20) ? (cr >> 20) + 1 : 65536;
    default:
        return 0;
    }
}

static uint64_t tasman_adc_align(uint64_t cycle, uint32_t period)
{
    return ((cycle + period - 1) / period) * period;
}

static void tasman_adc_schedule(TasmanADC *s)
{
    timer_mod_ns(&s->timer, tasman_adc_time(s, s->cycle));
}

static void tasman_adc_start(TasmanADC *s)
{
    uint32_t cr = s->regs[ADC_CR];
    uint64_t leading = 0;

    timer_del(&s->timer);
    s->buffered = s->buffer_pos = 0;
    s->samples = s->transferred = s->chirps = 0;
    s->row = s->regs[ADC_CH0_DST_BASE] & 0x1fff;
    s->increment_index = 0;
    s->period = tasman_adc_period(cr);
    if (!s->connected || !s->stimulus || !(cr & ADC_EN) || s->failed) {
        return;
    }
    if (!s->period) {
        qemu_log_mask(LOG_GUEST_ERROR, "tasman-adc: invalid sample mode\n");
        return;
    }
    s->epoch_ns = qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL);
    if (cr & ADC_DMA_EN) {
        leading = (uint64_t)s->regs[ADC_CH0_TRFL] +
                  (s->regs[ADC_CH0_TRCFG] >> 16) +
                  (s->regs[ADC_CH0_TRCLT] & 0xffff) + 2;
    }
    s->cycle = tasman_adc_align(leading + 1, s->period);
    tasman_adc_schedule(s);
}

static void tasman_adc_dma_drain(TasmanADC *s)
{
    uint32_t cr = s->regs[ADC_CR];
    float_status status = { 0 };

    while ((cr & ADC_DMA_EN) && !(cr & ADC_DMA_PAUSE) && s->fifo_count) {
        uint16_t raw = s->fifo[s->fifo_head];
        int32_t value = (cr & ADC_SEXT) ? (int32_t)raw - 2048 : raw;

        s->fifo_head = (s->fifo_head + 1) % ARRAY_SIZE(s->fifo);
        s->fifo_count--;
        if (!(s->transferred & 1)) {
            s->first = value;
        } else {
            uint32_t row = (s->row + (s->transferred / 2) *
                            (s->regs[ADC_CH0_DST_INCR] & 0x1fff)) & 0x1fff;
            uint8_t data[16];

            stl_le_p(data, int32_to_float32(s->first, &status));
            stl_le_p(data + 4, 0);
            stl_le_p(data + 8, int32_to_float32(value, &status));
            stl_le_p(data + 12, 0);
            cpu_physical_memory_write(TASMAN_SRAM_BASE + row * 16,
                                      data, sizeof(data));
        }
        s->transferred++;
    }
}

static void tasman_adc_timer(void *opaque)
{
    TasmanADC *s = opaque;
    uint32_t cr = s->regs[ADC_CR];
    uint32_t limit = (cr >> 11) & 0x1ff;
    uint16_t sample;

    if (!tasman_adc_stimulus(s, &sample)) {
        return;
    }
    s->last = sample;
    if ((cr & (ADC_BUF | ADC_CONT)) == (ADC_BUF | ADC_CONT)) {
        if (s->fifo_count < ARRAY_SIZE(s->fifo)) {
            s->fifo[(s->fifo_head + s->fifo_count) % ARRAY_SIZE(s->fifo)] =
                sample;
            s->fifo_count++;
        } else {
            qemu_log_mask(LOG_GUEST_ERROR, "tasman-adc: sample FIFO overflow\n");
            s->regs[ADC_CH0_STATUS] |= 2;
        }
    }
    tasman_adc_dma_drain(s);
    s->samples++;
    if (!(cr & ADC_CONT)) {
        return;
    }
    if ((cr & ADC_DMA_EN) && limit && s->samples == limit) {
        uint32_t cfg = s->regs[ADC_CH0_TRCFG];
        uint32_t incrx = s->regs[ADC_CH0_DST_INCRX];
        uint32_t incr = (s->regs[ADC_CH0_DST_INCR] >> 16) & 0x1fff;
        uint64_t gap = (s->regs[ADC_CH0_TRCLT] >> 16) +
                       (s->regs[ADC_CH0_TRCLT] & 0xffff) + 2;

        if (s->fifo_count || s->transferred != s->samples ||
            (s->transferred & 1)) {
            qemu_log_mask(LOG_GUEST_ERROR,
                          "tasman-adc: incomplete or odd-length DMA chirp\n");
            s->regs[ADC_CH0_STATUS] |= 2;
            tasman_adc_update_irq(s);
            return;
        }
        s->chirps++;
        s->regs[ADC_CH0_STATUS] =
            (s->regs[ADC_CH0_STATUS] & 0xe000ffff) |
            (s->row << 16) | 1 |
            (s->chirps >= (cfg & 0xffff) ? 4 : 0);
        if (incrx && s->increment_index) {
            incr = (incrx >> ((s->increment_index - 1) * 10)) & 0x3ff;
        }
        s->increment_index = (s->increment_index + 1) & 3;
        s->row = (s->row + incr) & 0x1fff;
        if (s->chirps >= (cfg & 0xffff)) {
            gap += (uint64_t)s->regs[ADC_CH0_TRFT] +
                   s->regs[ADC_CH0_TRFL] + 2;
            s->chirps = 0;
            s->row = s->regs[ADC_CH0_DST_BASE] & 0x1fff;
            s->increment_index = 0;
        }
        s->samples = s->transferred = 0;
        s->buffered = s->buffer_pos = 0;
        s->cycle = tasman_adc_align(s->cycle + gap, s->period);
    } else {
        if (limit && s->samples == limit) {
            s->samples = 0;
            s->buffered = s->buffer_pos = 0;
        }
        s->cycle += s->period;
    }
    tasman_adc_update_irq(s);
    tasman_adc_schedule(s);
}

static int tasman_adc_reg_index(hwaddr offset)
{
    switch (offset) {
    case ADC_CR_OFFSET: return ADC_CR;
    case 0x20: return ADC_CH0_TRFL;
    case 0x24: return ADC_CH0_TRFT;
    case 0x28: return ADC_CH0_TRCLT;
    case 0x2c: return ADC_CH0_TRCFG;
    case 0x30: return ADC_CH0_DST_BASE;
    case 0x34: return ADC_CH0_DST_INCR;
    case 0x38: return ADC_CH0_DST_INCRX;
    case ADC_CH0_STATUS_OFFSET: return ADC_CH0_STATUS;
    case 0xf00: return ADC_TRIM0;
    case 0xf04: return ADC_ABCR;
    default: return -1;
    }
}

static void tasman_adc_reset(DeviceState *dev)
{
    TasmanADC *s = TASMAN_ADC(dev);

    timer_del(&s->timer);
    tasman_adc_disconnect(s);
    memset(s->regs, 0, sizeof(s->regs));
    s->regs[ADC_CR] = 1 << 5;
    s->fifo_head = s->fifo_count = 0;
    s->last = 0;
    s->failed = false;
    s->sequence = 0;
    tasman_adc_update_irq(s);
}

static uint64_t tasman_adc_read(void *opaque, hwaddr offset, unsigned size)
{
    TasmanADC *s = opaque;
    int index = tasman_adc_reg_index(offset);

    if (index >= 0) {
        return s->regs[index];
    }
    if (offset == ADC_DR_OFFSET && s->stimulus && s->connected) {
        uint32_t cr = s->regs[ADC_CR];

        if (cr & ADC_BUF) {
            uint32_t value;

            if (!s->fifo_count) {
                return 0;
            }
            value = s->fifo[s->fifo_head];
            s->fifo_head = (s->fifo_head + 1) % ARRAY_SIZE(s->fifo);
            s->fifo_count--;
            if (cr & ADC_SEXT) {
                value = (value - 2048) & 0xfff;
            }
            return (1 << 16) | value;
        }
        return (cr & ADC_SEXT) && (s->last & 0x800) ?
               s->last | 0xfffff000 : s->last;
    }
    if (offset != ADC_SR_OFFSET && offset != ADC_DR_OFFSET) {
        qemu_log_mask(LOG_GUEST_ERROR, "tasman-adc: invalid read 0x%"
                      HWADDR_PRIx "\n", offset);
    }
    return 0;
}

static void tasman_adc_write(void *opaque, hwaddr offset, uint64_t value,
                             unsigned size)
{
    TasmanADC *s = opaque;
    int index = tasman_adc_reg_index(offset);

    if (index == ADC_CH0_STATUS) {
        s->regs[index] &= ~(value & 3);
    } else if (index >= 0) {
        uint32_t old = s->regs[index];

        s->regs[index] = value;
        if (s->stimulus && s->connected && index == ADC_CR) {
            if ((old ^ value) & ~(ADC_IE | ADC_DMA_PAUSE)) {
                tasman_adc_start(s);
            } else if ((old & ADC_DMA_PAUSE) && !(value & ADC_DMA_PAUSE)) {
                tasman_adc_dma_drain(s);
            }
        } else if (!s->stimulus || !s->connected) {
            qemu_log_mask(LOG_UNIMP, "tasman-adc: hardware effects of register "
                          "write 0x%" HWADDR_PRIx " are not modeled\n", offset);
        }
    } else if (offset != ADC_SR_OFFSET && offset != ADC_DR_OFFSET) {
        qemu_log_mask(LOG_GUEST_ERROR, "tasman-adc: invalid write 0x%"
                      HWADDR_PRIx "\n", offset);
    }
    tasman_adc_update_irq(s);
}

static const MemoryRegionOps tasman_adc_ops = {
    .read = tasman_adc_read,
    .write = tasman_adc_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid.min_access_size = 4,
    .valid.max_access_size = 4,
};

static void tasman_adc_init(Object *obj)
{
    TasmanADC *s = TASMAN_ADC(obj);

    s->socket = -1;
    timer_init_ns(&s->timer, QEMU_CLOCK_VIRTUAL, tasman_adc_timer, s);
    memory_region_init_io(&s->mmio, obj, &tasman_adc_ops, s,
                          TYPE_TASMAN_ADC, 0x1000);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->mmio);
    sysbus_init_irq(SYS_BUS_DEVICE(obj), &s->irq);
}

static void tasman_adc_realize(DeviceState *dev, Error **errp)
{
    TasmanADC *s = TASMAN_ADC(dev);

    if (!s->clock_hz || s->clock_hz > NANOSECONDS_PER_SECOND || !s->vref_uv) {
        error_setg(errp, "tasman-adc: invalid clock frequency or reference");
        return;
    }
    if (s->connected && s->stimulus) {
        error_setg(&s->migration_blocker,
                   "tasman-adc: external stimulus cannot be migrated");
        if (migrate_add_blocker(&s->migration_blocker, errp) < 0) {
            return;
        }
    }
}

static void tasman_adc_unrealize(DeviceState *dev)
{
    TasmanADC *s = TASMAN_ADC(dev);

    timer_del(&s->timer);
    tasman_adc_disconnect(s);
    if (s->migration_blocker) {
        migrate_del_blocker(&s->migration_blocker);
    }
}

static Property tasman_adc_properties[] = {
    DEFINE_PROP_BOOL("connected", TasmanADC, connected, false),
    DEFINE_PROP_STRING("stimulus", TasmanADC, stimulus),
    DEFINE_PROP_UINT32("clock-hz", TasmanADC, clock_hz, 40000000),
    DEFINE_PROP_UINT32("vref-uv", TasmanADC, vref_uv, 1200000),
    DEFINE_PROP_END_OF_LIST(),
};

static const VMStateDescription vmstate_tasman_adc = {
    .name = TYPE_TASMAN_ADC,
    .version_id = 1,
    .minimum_version_id = 1,
    .fields = (const VMStateField[]) {
        VMSTATE_UINT32_ARRAY(regs, TasmanADC, ADC_REG_COUNT),
        VMSTATE_END_OF_LIST()
    },
};

static void tasman_adc_class_init(ObjectClass *oc, void *data)
{
    DeviceClass *dc = DEVICE_CLASS(oc);

    dc->reset = tasman_adc_reset;
    dc->realize = tasman_adc_realize;
    dc->unrealize = tasman_adc_unrealize;
    dc->vmsd = &vmstate_tasman_adc;
    device_class_set_props(dc, tasman_adc_properties);
}

static void tasman_cpu_init(Object *obj)
{
    RISCVCPU *cpu = RISCV_CPU(obj);

    riscv_cpu_set_misa_ext(&cpu->env, RVI | RVM | RVA | RVU);
    cpu->cfg.tasman_rae = true;
    cpu->cfg.tasman_mcycle_freq = 40000000;
    cpu->cfg.smpu = false;
    cpu->cfg.ext_smrnmi = false;
    cpu->cfg.ext_smdbltrp = false;
    cpu->cfg.ext_ssdbltrp = false;
    cpu->cfg.ext_sstc = false;
    cpu->cfg.ext_svadu = false;
    cpu->cfg.ext_zicsr = true;
    cpu->cfg.ext_zicntr = true;
    cpu->cfg.ext_zifencei = true;
    cpu->cfg.ext_zca = true;
    cpu->cfg.ext_zcb = true;
    cpu->cfg.ext_zcmp = true;
    cpu->cfg.ext_zcmt = true;
    cpu->cfg.ext_zba = true;
    cpu->cfg.ext_zbb = true;
    cpu->cfg.ext_zbc = true;
    cpu->cfg.ext_zbs = true;
    cpu->cfg.ext_zicond = true;
    cpu->cfg.ext_smepmp = true;
}

typedef struct TasmanMachineState {
    MachineState parent_obj;
    RISCVHartArrayState harts;
    MemoryRegion bootrom;
    MemoryRegion flash;
    MemoryRegion dlm;
} TasmanMachineState;

OBJECT_DECLARE_SIMPLE_TYPE(TasmanMachineState, TASMAN_MACHINE)

static void tasman_machine_init(MachineState *machine)
{
    TasmanMachineState *s = TASMAN_MACHINE(machine);
    MemoryRegion *memory = get_system_memory();
    DeviceState *eclic, *uart, *sysc, *adc, *rfpll;
    uint64_t entry;
    ssize_t loaded;
    const char *image = machine->kernel_filename;
    static const struct {
        const char *name;
        hwaddr base;
    } stubs[] = {
        { "tasman.fmc",   0x40001000 },
        { "tasman.spi",   0x40003000 },
        { "tasman.wdt",   0x40004000 },
        { "tasman.uartx0", 0x4000e000 },
        { "tasman.gpio",  0x43002000 },
    };

    if (machine->ram_size != TASMAN_SRAM_SIZE) {
        error_report("tasman_emu requires 256 KiB SRAM");
        exit(EXIT_FAILURE);
    }
    if (machine->firmware && strcmp(machine->firmware, "none")) {
        if (image) {
            error_report("tasman_emu accepts either -bios or -kernel, not both");
            exit(EXIT_FAILURE);
        }
        image = machine->firmware;
    }

    object_initialize_child(OBJECT(machine), "harts", &s->harts,
                            TYPE_RISCV_HART_ARRAY);
    object_property_set_str(OBJECT(&s->harts), "cpu-type", machine->cpu_type,
                            &error_fatal);
    object_property_set_int(OBJECT(&s->harts), "resetvec", TASMAN_BOOTROM_BASE,
                            &error_fatal);
    sysbus_realize(SYS_BUS_DEVICE(&s->harts), &error_fatal);
    s->harts.harts[0].env.mirgb_info = TASMAN_IREGION_BASE | 0xf;
    s->harts.harts[0].env.mcfg_info |= TASMAN_MCFG_INFO_ECLIC;

    memory_region_init_rom(&s->bootrom, OBJECT(&s->harts), "tasman.bootrom",
                           TASMAN_BOOTROM_SIZE, &error_fatal);
    memory_region_add_subregion(memory, TASMAN_BOOTROM_BASE, &s->bootrom);
    memory_region_init_rom(&s->flash, OBJECT(&s->harts), "tasman.flash",
                           TASMAN_FLASH_SIZE, &error_fatal);
    memory_region_add_subregion(memory, TASMAN_FLASH_BASE, &s->flash);
    memory_region_add_subregion(memory, TASMAN_SRAM_BASE, machine->ram);
    memory_region_init_ram(&s->dlm, OBJECT(&s->harts), "tasman.dlm",
                           TASMAN_DLM_SIZE, &error_fatal);
    memory_region_add_subregion(memory, TASMAN_DLM_BASE, &s->dlm);

    eclic = nuclei_eclic_create(TASMAN_ECLIC_BASE, 0x10000, true, 1, 35,
                                NUCLEI_ECLIC_DEFAULT_INTCTLBITS, 0);
    nuclei_systimer_create(TASMAN_TIMER_BASE, 0x10000, 0, 1, eclic, 65616,
                           false);
    nuclei_iregion_create(TASMAN_IREGION_BASE, &s->harts.harts[0], false);

    sysc = qdev_new(TYPE_TASMAN_SYSC);
    sysbus_realize_and_unref(SYS_BUS_DEVICE(sysc), &error_fatal);
    sysbus_mmio_map(SYS_BUS_DEVICE(sysc), 0, TASMAN_SYSC_BASE);

    uart = qdev_new(TYPE_TASMAN_UART);
    qdev_prop_set_chr(uart, "chardev", serial_hd(0));
    sysbus_realize_and_unref(SYS_BUS_DEVICE(uart), &error_fatal);
    sysbus_mmio_map(SYS_BUS_DEVICE(uart), 0, TASMAN_UART_BASE);
    sysbus_connect_irq(SYS_BUS_DEVICE(uart), 0,
                       nuclei_eclic_get_irq(eclic, 19, 0));
    adc = qdev_new(TYPE_TASMAN_ADC);
    qdev_prop_set_bit(adc, "connected", true);
    sysbus_realize_and_unref(SYS_BUS_DEVICE(adc), &error_fatal);
    sysbus_mmio_map(SYS_BUS_DEVICE(adc), 0, TASMAN_ADC1_BASE);
    sysbus_connect_irq(SYS_BUS_DEVICE(adc), 0,
                       nuclei_eclic_get_irq(eclic, 24, 0));
    adc = qdev_new(TYPE_TASMAN_ADC);
    sysbus_realize_and_unref(SYS_BUS_DEVICE(adc), &error_fatal);
    sysbus_mmio_map(SYS_BUS_DEVICE(adc), 0, TASMAN_ADC2_BASE);
    rfpll = qdev_new(TYPE_TASMAN_RFPLL);
    sysbus_realize_and_unref(SYS_BUS_DEVICE(rfpll), &error_fatal);
    sysbus_mmio_map(SYS_BUS_DEVICE(rfpll), 0, TASMAN_RFPLL_BASE);
    for (size_t i = 0; i < ARRAY_SIZE(stubs); i++) {
        create_unimplemented_device(stubs[i].name, stubs[i].base, 0x1000);
    }

    if (image) {
        uint8_t header[EI_NIDENT];
        int64_t image_size = get_image_size(image);
        bool short_raw = image_size > 0 && image_size < EI_NIDENT &&
            load_image_size(image, header, sizeof(header)) == image_size &&
            (image_size < SELFMAG || memcmp(header, ELFMAG, SELFMAG));

        riscv_check_elf_compatible(image, &s->harts);
        loaded = load_elf_ram(image, NULL, NULL, NULL, &entry, NULL, NULL,
                              NULL, 0, EM_RISCV, 1, 0, NULL, true);
        if (loaded > 0) {
            s->harts.harts[0].env.resetvec = (uint32_t)entry;
        } else if (loaded == ELF_LOAD_NOT_ELF || short_raw) {
            loaded = load_image_targphys(image, TASMAN_FLASH_BASE,
                                         TASMAN_FLASH_SIZE);
            if (loaded <= 0) {
                error_report("could not load Tasman image '%s'", image);
                exit(EXIT_FAILURE);
            }
            s->harts.harts[0].env.resetvec = TASMAN_FLASH_BASE;
        } else {
            error_report("could not load Tasman ELF image '%s'", image);
            exit(EXIT_FAILURE);
        }
    }
}

static void tasman_machine_class_init(ObjectClass *oc, void *data)
{
    MachineClass *mc = MACHINE_CLASS(oc);
    static const char * const valid_cpus[] = { TYPE_TASMAN_CPU, NULL };

    mc->desc = "Tasman RV32 emulation board";
    mc->init = tasman_machine_init;
    mc->max_cpus = 1;
    mc->default_cpu_type = TYPE_TASMAN_CPU;
    mc->default_serial = "stdio";
    mc->valid_cpu_types = valid_cpus;
    mc->default_ram_id = "tasman.sram";
    mc->default_ram_size = TASMAN_SRAM_SIZE;
}

static const TypeInfo tasman_types[] = {
    {
        .name = TYPE_TASMAN_CPU,
        .parent = TYPE_RISCV_CPU_NUCLEI_N205,
        .instance_init = tasman_cpu_init,
    }, {
        .name = TYPE_TASMAN_SYSC,
        .parent = TYPE_SYS_BUS_DEVICE,
        .instance_size = sizeof(TasmanSYSC),
        .instance_init = tasman_sysc_init,
        .class_init = tasman_sysc_class_init,
    }, {
        .name = TYPE_TASMAN_UART,
        .parent = TYPE_SYS_BUS_DEVICE,
        .instance_size = sizeof(TasmanUART),
        .instance_init = tasman_uart_init,
        .class_init = tasman_uart_class_init,
    }, {
        .name = TYPE_TASMAN_ADC,
        .parent = TYPE_SYS_BUS_DEVICE,
        .instance_size = sizeof(TasmanADC),
        .instance_init = tasman_adc_init,
        .class_init = tasman_adc_class_init,
    }, {
        .name = TYPE_TASMAN_MACHINE,
        .parent = TYPE_MACHINE,
        .instance_size = sizeof(TasmanMachineState),
        .class_init = tasman_machine_class_init,
    },
};

DEFINE_TYPES(tasman_types)
