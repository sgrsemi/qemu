/*
 * Tasman RFPLL emulation.
 *
 * The RFPLL is a fractional-N frequency synthesizer.  The reference/PFD
 * clock is 40 MHz and the fractional divider is 25 bits wide, so the
 * synthesized RF VCO frequency is
 *
 *     f_out = (INT_VALUE + FRAC_VALUE / 2^25) * f_ref
 *
 * When the PLL is enabled (MMD_EN, PFD_EN and CP_EN set) the model emits
 * one divider value per reference cycle, tagged with a QEMU virtual time
 * stamp.  The sequence is sent to an external model over a request/reply
 * socket protocol so that the external model can integrate the synthesized
 * frequency synchronously with the emulated SoC.  See
 * docs/system/riscv/tasman-rfpll.rst for the protocol and the control
 * sequence.
 *
 * SPDX-License-Identifier: GPL-2.0-or-later
 */

#include "qemu/osdep.h"
#include "qapi/error.h"
#include "qemu/bswap.h"
#include "qemu/error-report.h"
#include "qemu/host-utils.h"
#include "qemu/log.h"
#include "qemu/module.h"
#include "qemu/sockets.h"
#include "qemu/timer.h"
#include "hw/qdev-properties.h"
#include "hw/riscv/tasman_rfpll.h"
#include "migration/blocker.h"
#include "migration/vmstate.h"
#include "sysemu/runstate.h"

#include <netdb.h>
#include <sys/socket.h>

#define RFPLL_MMIO_SIZE       0x1000
#define RFPLL_REG_BYTES       0x80
#define RFPLL_REG_WORDS       (RFPLL_REG_BYTES / 4)

#define RFPLL_MAX_BATCH       1024
#define RFPLL_PROTO_VERSION   1
#define RFPLL_IO_TIMEOUT_NS   (5 * NANOSECONDS_PER_SECOND)

/* Register word offsets (32-bit accesses, see the register map in docs). */
enum {
    RFPLL_CR   = 0x04,
    RFPLL_NFR  = 0x08,
    RFPLL_NIR  = 0x0c,
    RFPLL_RCR  = 0x10,
    RFPLL_RKR  = 0x14,
    RFPLL_DTR  = 0x18,
    RFPLL_DOR  = 0x20,
    RFPLL_SOR  = 0x24,
    RFPLL_D1R  = 0x28,
    RFPLL_S1R  = 0x2c,
    RFPLL_CRX  = 0x30,
    RFPLL_WAR  = 0x34,
    RFPLL_WDR  = 0x38,
};

/* CR fields. */
#define RFPLL_CR_RAMP_ON       (1u << 7)
#define RFPLL_CR_MMD_EN        (1u << 11)
#define RFPLL_CR_CP_EN         (1u << 18)
#define RFPLL_CR_PFD_EN        (1u << 19)
#define RFPLL_CR_PLL_MASK      (RFPLL_CR_MMD_EN | RFPLL_CR_CP_EN | \
                                RFPLL_CR_PFD_EN)
#define RFPLL_RCR_STATUS_MASK  (0x1fu << 11) /* RAMP_STATUS[4:0] */

#define RFPLL_NFR_FRAC_MASK    0x01ffffffu
#define RFPLL_NIR_INT_MASK     0x00000fffu
#define RFPLL_SOR_STEP_MASK    0x000fffffu

struct TasmanRFPLL {
    SysBusDevice parent_obj;

    MemoryRegion mmio;
    QEMUTimer timer;

    /* Indexed by byte offset / 4 for offsets 0x00..0x7f. */
    uint32_t regs[RFPLL_REG_WORDS];

    char *model;
    uint32_t clock_hz;
    uint32_t batch_size;
    int64_t period_ns;
    Error *migration_blocker;

    int socket;
    uint8_t *tx;
    uint32_t sequence;

    bool running;
    int64_t epoch_ns;
    uint64_t emitted;
    uint64_t ramp_step;
};

static bool rfpll_is_valid_reg(hwaddr offset)
{
    if (offset & 3) {
        return false;
    }
    switch (offset) {
    case RFPLL_CR:
    case RFPLL_NFR:
    case RFPLL_NIR:
    case RFPLL_RCR:
    case RFPLL_RKR:
    case RFPLL_DTR:
    case RFPLL_DOR:
    case RFPLL_SOR:
    case RFPLL_D1R:
    case RFPLL_S1R:
    case RFPLL_CRX:
    case RFPLL_WAR:
    case RFPLL_WDR:
        return true;
    default:
        return false;
    }
}

static bool rfpll_pll_is_on(uint32_t cr)
{
    return (cr & RFPLL_CR_PLL_MASK) == RFPLL_CR_PLL_MASK;
}

static int64_t rfpll_base_divider_q25(TasmanRFPLL *s)
{
    int64_t integer = s->regs[RFPLL_NIR / 4] & RFPLL_NIR_INT_MASK;
    int64_t fraction = s->regs[RFPLL_NFR / 4] & RFPLL_NFR_FRAC_MASK;

    return (integer << 25) | fraction;
}

static uint32_t rfpll_ramp_steps(TasmanRFPLL *s)
{
    return s->regs[RFPLL_SOR / 4] & RFPLL_SOR_STEP_MASK;
}

static int64_t rfpll_deviation_q25(TasmanRFPLL *s)
{
    return (int32_t)s->regs[RFPLL_DOR / 4];
}

/*
 * Produce the next divider value, in units of 2^-25, advancing the ramp.
 * A sawtooth starts at the INT_VALUE/FRAC_VALUE divider and adds
 * DEVIATION0_WORD for every following reference cycle, wrapping after
 * STEP0_WORD cycles.
 */
static int64_t rfpll_next_divider_q25(TasmanRFPLL *s)
{
    int64_t divider = rfpll_base_divider_q25(s);
    uint32_t steps = rfpll_ramp_steps(s);

    if ((s->regs[RFPLL_CR / 4] & RFPLL_CR_RAMP_ON) && steps) {
        divider += (int64_t)s->ramp_step * rfpll_deviation_q25(s);
        if (++s->ramp_step >= steps) {
            s->ramp_step = 0;
        }
    }
    return divider;
}

static int64_t rfpll_sample_time(TasmanRFPLL *s, uint64_t index)
{
    return s->epoch_ns + (int64_t)(index * s->period_ns);
}

/* Number of reference cycles whose time stamp is at or before @now. */
static uint64_t rfpll_samples_at(TasmanRFPLL *s, int64_t now)
{
    int64_t delta;
    uint64_t count;

    if (now < s->epoch_ns) {
        return 0;
    }
    delta = now - s->epoch_ns;
    count = delta / s->period_ns + 1;
    return count;
}

static void rfpll_disconnect(TasmanRFPLL *s)
{
    if (s->socket >= 0) {
        close(s->socket);
        s->socket = -1;
    }
}

static bool rfpll_socket_wait(int fd, bool write, int64_t deadline)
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

static int rfpll_connect_addr(int family, int socktype, int protocol,
                              const struct sockaddr *addr, socklen_t addrlen)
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
        if (!rfpll_socket_wait(fd, true, g_get_monotonic_time() +
                                              RFPLL_IO_TIMEOUT_NS / 1000)) {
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

static int rfpll_connect_tcp(const char *spec, Error **errp)
{
    struct addrinfo hints = { .ai_socktype = SOCK_STREAM };
    struct addrinfo *res = NULL, *ai;
    g_autofree char *host = NULL;
    const char *colon = strrchr(spec, ':');
    int fd = -1, err = 0, one = 1;

    if (!colon || colon == spec || !colon[1]) {
        error_setg(errp, "tasman-rfpll: expected 'tcp:HOST:PORT', got '%s'",
                   spec);
        return -1;
    }
    host = g_strndup(spec, colon - spec);
    if (!host[0]) {
        error_setg(errp, "tasman-rfpll: empty host in '%s'", spec);
        return -1;
    }
    if (host[0] == '[' && strlen(host) >= 2 &&
        host[strlen(host) - 1] == ']') {
        memmove(host, host + 1, strlen(host) - 2);
        host[strlen(host) - 2] = '\0';
    }
    err = getaddrinfo(host, colon + 1, &hints, &res);
    if (err) {
        error_setg(errp, "tasman-rfpll: cannot resolve '%s': %s", spec,
                   gai_strerror(err));
        return -1;
    }
    err = 0;
    for (ai = res; ai; ai = ai->ai_next) {
        fd = rfpll_connect_addr(ai->ai_family, ai->ai_socktype,
                                ai->ai_protocol, ai->ai_addr, ai->ai_addrlen);
        if (fd >= 0) {
            break;
        }
        err = errno;
    }
    freeaddrinfo(res);
    if (fd < 0) {
        error_setg_errno(errp, err, "tasman-rfpll: cannot connect to '%s'",
                         spec);
        return -1;
    }
    setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof(one));
    return fd;
}

/* "tcp:HOST:PORT" selects TCP; anything else is a Unix socket path. */
static int rfpll_connect(TasmanRFPLL *s, Error **errp)
{
    struct sockaddr_un addr = { .sun_family = AF_UNIX };
    int fd;

    if (g_str_has_prefix(s->model, "tcp:")) {
        return rfpll_connect_tcp(s->model + 4, errp);
    }
    if (strlen(s->model) >= sizeof(addr.sun_path)) {
        error_setg(errp, "tasman-rfpll: model socket path is too long");
        return -1;
    }
    g_strlcpy(addr.sun_path, s->model, sizeof(addr.sun_path));
    fd = rfpll_connect_addr(PF_UNIX, SOCK_STREAM, 0,
                            (struct sockaddr *)&addr, sizeof(addr));
    if (fd < 0) {
        error_setg_errno(errp, errno, "tasman-rfpll: cannot connect to '%s'",
                         s->model);
    }
    return fd;
}

static bool rfpll_socket_io(int fd, uint8_t *buf, size_t size, bool write)
{
    int64_t deadline = g_get_monotonic_time() + RFPLL_IO_TIMEOUT_NS / 1000;

    while (size) {
        ssize_t n;

        if (!rfpll_socket_wait(fd, write, deadline)) {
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

static bool rfpll_stop_vm(TasmanRFPLL *s, const char *msg)
{
    error_report("%s", msg);
    rfpll_disconnect(s);
    s->running = false;
    timer_del(&s->timer);
    qemu_system_vmstop_request_prepare();
    qemu_system_vmstop_request(RUN_STATE_IO_ERROR);
    return false;
}

/*
 * Send one batch and wait for the external model to acknowledge it.  The
 * reply is a fixed-size acknowledgement: "TRFA", version, count, sequence.
 */
static bool rfpll_send_batch(TasmanRFPLL *s, uint32_t count)
{
    uint8_t ack[16];
    uint32_t sequence = s->sequence;

    if (s->socket < 0) {
        Error *err = NULL;

        s->socket = rfpll_connect(s, &err);
        if (s->socket < 0) {
            error_report_err(err);
            return rfpll_stop_vm(s, "tasman-rfpll: model connection failed");
        }
    }

    memcpy(s->tx, "TRFP", 4);
    stl_le_p(s->tx + 4, RFPLL_PROTO_VERSION);
    stl_le_p(s->tx + 8, count);
    stl_le_p(s->tx + 12, sequence);
    for (uint32_t i = 0; i < count; i++) {
        uint8_t *record = s->tx + 16 + i * 16;

        stq_le_p(record, rfpll_sample_time(s, s->emitted + i));
        stq_le_p(record + 8, rfpll_next_divider_q25(s));
    }

    if (!rfpll_socket_io(s->socket, s->tx, 16 + count * 16, true) ||
        !rfpll_socket_io(s->socket, ack, sizeof(ack), false)) {
        return rfpll_stop_vm(s, "tasman-rfpll: model connection failed");
    }
    if (memcmp(ack, "TRFA", 4) ||
        ldl_le_p(ack + 4) != RFPLL_PROTO_VERSION ||
        ldl_le_p(ack + 8) != count ||
        ldl_le_p(ack + 12) != sequence) {
        return rfpll_stop_vm(s,
            "tasman-rfpll: model returned an invalid acknowledgement");
    }
    s->sequence++;
    return true;
}

/* Emit every reference cycle whose time stamp is at or before @now. */
static bool rfpll_flush(TasmanRFPLL *s, int64_t now)
{
    uint64_t target = rfpll_samples_at(s, now);

    while (s->emitted < target) {
        uint32_t count = MIN((uint64_t)s->batch_size, target - s->emitted);

        if (!rfpll_send_batch(s, count)) {
            return false;
        }
        s->emitted += count;
    }
    return true;
}

static void rfpll_schedule(TasmanRFPLL *s)
{
    uint64_t next;
    int64_t when;

    if (!s->running) {
        return;
    }
    next = (s->emitted / s->batch_size + 1) * s->batch_size;
    /*
     * Wake half a reference period before the next grid point.  The next
     * grid point itself belongs to the following sample, so this keeps
     * each batch at exactly batch_size samples.
     */
    when = rfpll_sample_time(s, next) - s->period_ns / 2;
    timer_mod_ns(&s->timer, when);
}

static void rfpll_timer(void *opaque)
{
    TasmanRFPLL *s = opaque;

    if (!rfpll_flush(s, qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL))) {
        return;
    }
    rfpll_schedule(s);
}

static void rfpll_stop(TasmanRFPLL *s)
{
    if (!s->running) {
        s->ramp_step = 0;
        return;
    }
    rfpll_flush(s, qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL));
    timer_del(&s->timer);
    s->running = false;
    s->emitted = 0;
    s->ramp_step = 0;
}

static void rfpll_start(TasmanRFPLL *s)
{
    int64_t now = qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL);
    uint64_t period = s->period_ns;

    if (!s->model) {
        return;
    }
    s->epoch_ns = ((now / period) + 1) * period;
    s->emitted = 0;
    s->ramp_step = 0;
    s->running = true;
    rfpll_schedule(s);
}

static void rfpll_reset(DeviceState *dev)
{
    TasmanRFPLL *s = TASMAN_RFPLL(dev);

    timer_del(&s->timer);
    rfpll_disconnect(s);
    memset(s->regs, 0, sizeof(s->regs));
    s->sequence = 0;
    s->running = false;
    s->emitted = 0;
    s->ramp_step = 0;
}

static uint64_t rfpll_read(void *opaque, hwaddr offset, unsigned size)
{
    TasmanRFPLL *s = opaque;

    if (!rfpll_is_valid_reg(offset)) {
        if (offset >= 0x70 && offset < RFPLL_REG_BYTES) {
            return 0;
        }
        qemu_log_mask(LOG_GUEST_ERROR, "tasman-rfpll: invalid read 0x%"
                      HWADDR_PRIx "\n", offset);
        return 0;
    }
    return s->regs[offset / 4];
}

static void rfpll_write(void *opaque, hwaddr offset, uint64_t value,
                        unsigned size)
{
    TasmanRFPLL *s = opaque;
    uint32_t old_cr, new_cr;
    bool was_on, is_on;

    if (!rfpll_is_valid_reg(offset)) {
        if (offset < 0x70) {
            qemu_log_mask(LOG_GUEST_ERROR, "tasman-rfpll: invalid write 0x%"
                          HWADDR_PRIx "\n", offset);
        }
        return;
    }

    /* Samples before this write must use the old configuration. */
    if (s->running &&
        !rfpll_flush(s, qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL))) {
        return;
    }

    old_cr = s->regs[RFPLL_CR / 4];
    was_on = rfpll_pll_is_on(old_cr);

    if (offset == RFPLL_RCR) {
        /* RAMP_STATUS is read-only. */
        value &= ~RFPLL_RCR_STATUS_MASK;
    }
    s->regs[offset / 4] = value;
    new_cr = s->regs[RFPLL_CR / 4];
    is_on = rfpll_pll_is_on(new_cr);

    if (was_on && !is_on) {
        rfpll_stop(s);
        return;
    }
    if (!was_on && is_on) {
        rfpll_start(s);
        return;
    }
    if (!s->running) {
        return;
    }

    /*
     * A new ramp shape starts from the beginning of its sawtooth; a new
     * base divider applies to the remainder of the current ramp.
     */
    if (offset == RFPLL_DOR || offset == RFPLL_SOR ||
        (offset == RFPLL_CR &&
         (old_cr ^ new_cr) & (RFPLL_CR_RAMP_ON | RFPLL_CR_PLL_MASK))) {
        s->ramp_step = 0;
    }
    rfpll_schedule(s);
}

static const MemoryRegionOps rfpll_ops = {
    .read = rfpll_read,
    .write = rfpll_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid.min_access_size = 4,
    .valid.max_access_size = 4,
};

static void rfpll_init(Object *obj)
{
    TasmanRFPLL *s = TASMAN_RFPLL(obj);

    s->socket = -1;
    s->tx = g_malloc(16 + RFPLL_MAX_BATCH * 16);
    timer_init_ns(&s->timer, QEMU_CLOCK_VIRTUAL, rfpll_timer, s);
    memory_region_init_io(&s->mmio, obj, &rfpll_ops, s,
                          TYPE_TASMAN_RFPLL, RFPLL_MMIO_SIZE);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->mmio);
}

static void rfpll_realize(DeviceState *dev, Error **errp)
{
    TasmanRFPLL *s = TASMAN_RFPLL(dev);

    if (!s->clock_hz || s->clock_hz > NANOSECONDS_PER_SECOND ||
        NANOSECONDS_PER_SECOND % s->clock_hz) {
        error_setg(errp, "tasman-rfpll: clock-hz must divide 1 GHz");
        return;
    }
    if (!s->batch_size || s->batch_size > RFPLL_MAX_BATCH) {
        error_setg(errp, "tasman-rfpll: batch-size must be 1..%d",
                   RFPLL_MAX_BATCH);
        return;
    }
    s->period_ns = NANOSECONDS_PER_SECOND / s->clock_hz;
    if (!s->period_ns) {
        error_setg(errp, "tasman-rfpll: clock frequency is too high");
        return;
    }
    if (s->model) {
        error_setg(&s->migration_blocker,
                   "tasman-rfpll: external frequency model cannot be migrated");
        if (migrate_add_blocker(&s->migration_blocker, errp) < 0) {
            return;
        }
    }
}

static void rfpll_unrealize(DeviceState *dev)
{
    TasmanRFPLL *s = TASMAN_RFPLL(dev);

    timer_del(&s->timer);
    rfpll_disconnect(s);
    g_free(s->tx);
    s->tx = NULL;
    if (s->migration_blocker) {
        migrate_del_blocker(&s->migration_blocker);
    }
}

static Property rfpll_properties[] = {
    DEFINE_PROP_STRING("model", TasmanRFPLL, model),
    DEFINE_PROP_UINT32("clock-hz", TasmanRFPLL, clock_hz, 40000000),
    DEFINE_PROP_UINT32("batch-size", TasmanRFPLL, batch_size, 256),
    DEFINE_PROP_END_OF_LIST(),
};

static const VMStateDescription vmstate_tasman_rfpll = {
    .name = TYPE_TASMAN_RFPLL,
    .version_id = 1,
    .minimum_version_id = 1,
    .fields = (const VMStateField[]) {
        VMSTATE_UINT32_ARRAY(regs, TasmanRFPLL, RFPLL_REG_WORDS),
        VMSTATE_END_OF_LIST()
    },
};

static void rfpll_class_init(ObjectClass *oc, void *data)
{
    DeviceClass *dc = DEVICE_CLASS(oc);

    dc->reset = rfpll_reset;
    dc->realize = rfpll_realize;
    dc->unrealize = rfpll_unrealize;
    dc->vmsd = &vmstate_tasman_rfpll;
    device_class_set_props(dc, rfpll_properties);
}

static const TypeInfo tasman_rfpll_type = {
    .name = TYPE_TASMAN_RFPLL,
    .parent = TYPE_SYS_BUS_DEVICE,
    .instance_size = sizeof(TasmanRFPLL),
    .instance_init = rfpll_init,
    .class_init = rfpll_class_init,
};

static void tasman_rfpll_register_types(void)
{
    type_register_static(&tasman_rfpll_type);
}

type_init(tasman_rfpll_register_types)
