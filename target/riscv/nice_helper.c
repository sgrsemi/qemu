/*
 * RISC-V Nuclei Custom Nice instructinos Helper for QEMU.
 *
 * Copyright (c) 2024 Nuclei
 *
 * This program is free software; you can redistribute it and/or modify it
 * under the terms and conditions of the GNU General Public License,
 * version 2 or later, as published by the Free Software Foundation.
 *
 * This program is distributed in the hope it will be useful, but WITHOUT
 * ANY WARRANTY; without even the implied warranty of MERCHANTABILITY or
 * FITNESS FOR A PARTICULAR PURPOSE.  See the GNU General Public License for
 * more details.
 *
 * You should have received a copy of the GNU General Public License along with
 * this program.  If not, see <http://www.gnu.org/licenses/>.
 */

#include "qemu/osdep.h"
#include "cpu.h"
#include "exec/exec-all.h"
#include "exec/helper-proto.h"
#include "exec/cpu_ldst.h"
#include "fpu/softfloat.h"
#include "internals.h"
#ifndef CONFIG_USER_ONLY
#include "exec/cpu-common.h"
#include "hw/intc/nuclei_eclic.h"
#include "qemu/timer.h"
#include <math.h>
#endif

/* Tasman RAE VCSR registers and ECLIC source (IRQ26 in RTL). */
#define TASMAN_RAE_VCSR_STATUS 1
#define TASMAN_RAE_VCSR_INT_STATUS 10
#define TASMAN_RAE_VCSR_INT_ENABLE 11
#define TASMAN_RAE_INT_STATUS_SCC (1u << 0)
#define TASMAN_RAE_IRQ 26
/* RAE/core clock is 40 MHz, matching the fixed mcycle rate. */
#define TASMAN_RAE_CYCLE_NS 25
#define TASMAN_RAE_FFT_TURNAROUND_CYCLES 10

uint32_t nice_buf[3] = {0};

static void tasman_rae_update_irq(CPURISCVState *env)
{
#ifndef CONFIG_USER_ONLY
    uint32_t status, enable;

    if (!env->eclic) {
        return;
    }
    status = env->tasman_rae_vcsr[TASMAN_RAE_VCSR_INT_STATUS];
    enable = env->tasman_rae_vcsr[TASMAN_RAE_VCSR_INT_ENABLE];
    /* RTL: rae_irq = |(INT_STATUS & INT_ENABLE), level-sensitive. */
    nuclei_eclic_irq_request(env, TASMAN_RAE_IRQ,
                             (status & enable & TASMAN_RAE_INT_STATUS_SCC) != 0);
#else
    (void)env;
#endif
}

static inline uint32_t nice_ld32(CPURISCVState *env, target_ulong addr,
                                 uintptr_t ra)
{
    return mo_endian_env(env) == MO_BE ?
           cpu_ldl_be_data_ra(env, addr, ra) :
           cpu_ldl_le_data_ra(env, addr, ra);
}

static inline void nice_st32(CPURISCVState *env, target_ulong addr,
                             uint32_t value, uintptr_t ra)
{
    if (mo_endian_env(env) == MO_BE) {
        cpu_stl_be_data_ra(env, addr, value, ra);
    } else {
        cpu_stl_le_data_ra(env, addr, value, ra);
    }
}

static float_status tasman_rae_float_status(CPURISCVState *env, uintptr_t ra);

static inline hwaddr nice_vec_addr(uint32_t addr, unsigned int element)
{
    return 0x20000000 + (hwaddr)addr * 16 + (element & 3) * 4;
}

static inline uint32_t nice_vec_ld(CPURISCVState *env, uint32_t addr,
                                   unsigned int element)
{
    uint8_t bytes[4];

    (void)env;
    cpu_physical_memory_read(nice_vec_addr(addr + element / 4, element), bytes,
                             sizeof(bytes));
    return ldl_le_p(bytes);
}

static inline void nice_vec_st(CPURISCVState *env, uint32_t addr,
                               unsigned int element, uint32_t value)
{
    uint8_t bytes[4];

    stl_le_p(bytes, value);
    cpu_physical_memory_write(nice_vec_addr(addr + element / 4, element), bytes,
                              sizeof(bytes));
}

static inline uint32_t nice_vec_get(CPURISCVState *env, uint32_t addr,
                                    unsigned int element, bool vrf)
{
    return vrf ? env->tasman_rae_vrf[addr + element] :
                 nice_vec_ld(env, addr, element);
}

static inline void nice_vec_put(CPURISCVState *env, uint32_t addr,
                                unsigned int element, uint32_t value, bool vrf)
{
    if (vrf) {
        env->tasman_rae_vrf[addr + element] = value;
    } else {
        nice_vec_st(env, addr, element, value);
    }
}

static inline unsigned int nice_vec_length(uint32_t rs1)
{
    return 1u << ((rs1 >> 14) & 3);
}

static inline uint32_t nice_vec_desc(CPURISCVState *env, uint32_t rs1,
                                     uint32_t rs2,
                                     uint32_t *next_rs2)
{
    uint32_t next;
    uint32_t dst = rs1 & 0x1fff;
    uint32_t src = (rs1 >> 16) & 0x1fff;
    uint32_t dst_incr = (env->tasman_rae_vcsr[0] >> 16) & 0xffff;
    uint32_t src_incr = env->tasman_rae_vcsr[0] & 0xffff;
    bool dst_vrf = (rs1 >> 30) & 1;
    bool src_vrf = (rs1 >> 31) & 1;

    if (dst_vrf) {
        dst_incr >>= 2;
    }
    if (src_vrf) {
        src_incr >>= 2;
    }
    dst = (dst + dst_incr) & 0x1fff;
    src = (src + src_incr) & 0x1fff;
    next = (rs1 & ~((uint32_t)0x1fff | ((uint32_t)0x1fff << 16))) |
           dst | (src << 16);
    *next_rs2 = (rs2 & ~((uint32_t)0x1fff << 8)) |
                (((((rs2 >> 8) & 0x1fff) + src_incr) & 0x1fff) << 8);
    return next;
}

static uint32_t nice_vector_op(CPURISCVState *env, uint32_t rs1, uint32_t rs2,
                               unsigned int operation, unsigned int stride,
                               uintptr_t ra,
                               uint32_t *next_rs2)
{
    float_status status = tasman_rae_float_status(env, ra);
    unsigned int length = nice_vec_length(rs1);
    uint32_t dst = rs1 & 0x1fff;
    uint32_t src1 = (rs1 >> 16) & 0x1fff;
    uint32_t src2 = (rs2 >> 8) & 0x1fff;
    bool broadcast = (rs1 >> 29) & 1;
    bool dst_vrf = (rs1 >> 30) & 1;
    bool src1_vrf = (rs1 >> 31) & 1;
    bool src2_vrf = (rs2 >> 31) & 1;

    for (unsigned int i = 0; i < length; i++) {
        uint32_t a = nice_vec_get(env, src1_vrf ? src1 + i * stride : src1,
                                  src1_vrf ? 0 : i, src1_vrf);
        uint32_t b = broadcast ? rs2 :
                     nice_vec_get(env, src2_vrf ? src2 + i * stride : src2,
                                  src2_vrf ? 0 : i, src2_vrf);
        uint32_t value;

        switch (operation) {
        case 0:
            value = float32_add(a, b, &status);
            break;
        case 1:
            value = float32_sub(a, b, &status);
            break;
        case 2:
            value = float32_mul(a, b, &status);
            break;
        case 4:
            value = int32_to_float32((int32_t)a, &status);
            break;
        case 5:
            value = float32_to_int32(a, &status);
            break;
        case 6:
            value = -(float32_sub(a, b, &status) >> 31);
            break;
        case 7:
            value = -(float32_sub(b, a, &status) >> 31);
            break;
        default:
            return rs1;
        }
        nice_vec_put(env, dst_vrf ? dst + i * stride : dst,
                     dst_vrf ? 0 : i, value, dst_vrf);
    }

    return nice_vec_desc(env, rs1, rs2, next_rs2);
}

static uint32_t nice_vector_move(CPURISCVState *env, uint32_t rs1,
                                 unsigned int stride,
                                 uint32_t *next_rs2)
{
    unsigned int length = nice_vec_length(rs1);
    uint32_t dst = rs1 & 0x1fff;
    uint32_t src = (rs1 >> 16) & 0x1fff;
    bool dst_vrf = (rs1 >> 30) & 1;
    bool src_vrf = (rs1 >> 31) & 1;
    unsigned int dst_base = dst_vrf && !src_vrf && dst == 0 ?
                            dst + (src & 3) : dst;

    for (unsigned int i = 0; i < length; i++) {
        uint32_t value = nice_vec_get(env, src_vrf ? src + i * stride : src,
                                      src_vrf ? 0 : i, src_vrf);
        nice_vec_put(env, dst_vrf ? dst_base + i * stride : dst,
                     dst_vrf ? 0 : i, value, dst_vrf);
    }
    return nice_vec_desc(env, rs1, 0, next_rs2);
}

static uint32_t nice_vector_reduce(CPURISCVState *env, uint32_t rs1,
                                    uint32_t rs2, uintptr_t ra)
{
    float_status status = tasman_rae_float_status(env, ra);
    unsigned int length = nice_vec_length(rs1);
    uint32_t src = (rs1 >> 16) & 0x1fff;
    uint32_t src2 = (rs2 >> 8) & 0x1fff;
    bool src_vrf = (rs1 >> 31) & 1;
    bool src2_vrf = (rs2 >> 31) & 1;
    uint32_t result = int32_to_float32(0, &status);

    for (unsigned int i = 0; i < length; i++) {
        uint32_t value = nice_vec_get(env, src, i, src_vrf);
        result = float32_add(result, value, &status);
    }
    if (src2) {
        for (unsigned int i = 0; i < length; i++) {
            uint32_t value = nice_vec_get(env, src2, i, src2_vrf);
            result = float32_add(result, value, &status);
        }
    }
    return result;
}

static uint32_t nice_vector_mac(CPURISCVState *env, uint32_t rs1, uint32_t rs2,
                                bool accumulate, unsigned int stride,
                                uintptr_t ra,
                                uint32_t *next_rs2)
{
    unsigned int length = nice_vec_length(rs1);
    uint32_t dst = rs1 & 0x1fff;
    uint32_t src1 = (rs1 >> 16) & 0x1fff;
    uint32_t src2 = (rs2 >> 8) & 0x1fff;
    bool broadcast = (rs1 >> 29) & 1;
    bool dst_vrf = (rs1 >> 30) & 1;
    bool src1_vrf = (rs1 >> 31) & 1;
    bool src2_vrf = (rs2 >> 31) & 1;
    float_status status = tasman_rae_float_status(env, ra);

    for (unsigned int i = 0; i < length; i++) {
        uint32_t a = nice_vec_get(env, src1_vrf ? src1 + i * stride : src1,
                                  src1_vrf ? 0 : i, src1_vrf);
        uint32_t b = broadcast ? rs2 :
                     nice_vec_get(env, src2_vrf ? src2 + i * stride : src2,
                                  src2_vrf ? 0 : i, src2_vrf);
        uint32_t product = float32_mul(a, b, &status);
        uint32_t value = accumulate ? env->tasman_rae_vec_acc[i & 3] :
            nice_vec_get(env, dst_vrf ? dst + i * stride : dst,
                         dst_vrf ? 0 : i, dst_vrf);

        value = float32_add(value, product, &status);
        env->tasman_rae_vec_acc[i & 3] = value;
        nice_vec_put(env, dst_vrf ? dst + i * stride : dst,
                     dst_vrf ? 0 : i, value, dst_vrf);
    }
    return nice_vec_desc(env, rs1, rs2, next_rs2);
}

void HELPER(lbuf)(CPURISCVState *env, target_ulong rs1)
{
#ifndef CONFIG_USER_ONLY
    nice_buf[0] = nice_ld32(env, rs1, GETPC());
    nice_buf[1] = nice_ld32(env, rs1 + 4, GETPC());
    nice_buf[2] = nice_ld32(env, rs1 + 8, GETPC());
#endif
}

void HELPER(sbuf)(CPURISCVState *env, target_ulong rs1)
{
#ifndef CONFIG_USER_ONLY
    nice_st32(env, rs1, nice_buf[0], GETPC());
    nice_st32(env, rs1 + 4, nice_buf[1], GETPC());
    nice_st32(env, rs1 + 8, nice_buf[2], GETPC());
#endif
}

target_ulong HELPER(rowsum)(CPURISCVState *env, target_ulong rs1)
{
#ifndef CONFIG_USER_ONLY
    uint32_t temp_buf[3] = {0};

    temp_buf[0] = nice_ld32(env, rs1, GETPC());
    nice_buf[0] = nice_buf[0] + temp_buf[0];
    temp_buf[1] = nice_ld32(env, rs1 + 4, GETPC());
    nice_buf[1] = nice_buf[1] + temp_buf[1];
    temp_buf[2] = nice_ld32(env, rs1 + 8, GETPC());
    nice_buf[2] = nice_buf[2] + temp_buf[2];

    return temp_buf[0] + temp_buf[1] + temp_buf[2];
#endif
    return 0;
}

static const FloatRoundMode tasman_rae_round_modes[] = {
    float_round_nearest_even, float_round_to_zero, float_round_up,
    float_round_down, float_round_ties_away,
};

static float_status tasman_rae_float_status_mode(unsigned int mode)
{
    float_status status = { 0 };

    set_default_nan_mode(true, &status);
    set_float_rounding_mode(tasman_rae_round_modes[mode], &status);
    return status;
}

static float_status tasman_rae_float_status(CPURISCVState *env, uintptr_t ra)
{
    unsigned int mode = env->tasman_rae_vcsr[6] & 7;

    if (mode >= ARRAY_SIZE(tasman_rae_round_modes)) {
        riscv_raise_exception(env, RISCV_EXCP_ILLEGAL_INST, ra);
    }
    return tasman_rae_float_status_mode(mode);
}

#ifndef CONFIG_USER_ONLY
static float32 tasman_rae_fft_float64_to_float32(double value,
                                                 float_status *status)
{
    float64 bits;

    memcpy(&bits, &value, sizeof(bits));
    return float64_to_float32(bits, status);
}

static hwaddr tasman_rae_fft_addr(unsigned int base, unsigned int sample)
{
    unsigned int row = ((((base >> 2) + sample / 2) & 0x7ff) << 2) |
                       (base & 3);

    return 0x20000000 + row * 16 + (sample & 1) * 8;
}

static void tasman_rae_fft_compute(CPURISCVState *env, unsigned int base,
                                   unsigned int log2_length,
                                   unsigned int window,
                                   unsigned int rounding)
{
    float32 real[256], imag[256];
    float_status status = tasman_rae_float_status_mode(rounding);
    unsigned int count = 1u << log2_length;

    for (unsigned int i = 0; i < count; i++) {
        uint8_t bytes[8];
        uint32_t bits;
        unsigned int coefficient = i << (10 - log2_length);
        double window_value = 1.0;
        float32 factor;

        if (window == 1) {
            window_value = 0.54 - 0.46 * cos(2 * M_PI * coefficient / 1024);
        } else if (window == 2) {
            window_value = 0.5 - 0.5 * cos(2 * M_PI * coefficient / 1024);
        }

        factor = tasman_rae_fft_float64_to_float32(window_value, &status);
        cpu_physical_memory_read(tasman_rae_fft_addr(base, i), bytes, 8);
        bits = ldl_le_p(bytes);
        real[i] = float32_mul(bits, factor, &status);
        bits = ldl_le_p(bytes + 4);
        imag[i] = float32_mul(bits, factor, &status);
    }

    for (unsigned int length = count; length >= 2; length >>= 1) {
        for (unsigned int start = 0; start < count; start += length) {
            for (unsigned int j = 0; j < length / 2; j++) {
                unsigned int a = start + j, b = a + length / 2;
                double angle = -2 * M_PI * j / length;
                float32 wr = tasman_rae_fft_float64_to_float32(cos(angle),
                                                               &status);
                float32 wi = tasman_rae_fft_float64_to_float32(sin(angle),
                                                               &status);
                float32 real_a = real[a], imag_a = imag[a];
                float32 real_b = real[b], imag_b = imag[b];
                float32 diff_real = float32_sub(real_a, real_b, &status);
                float32 diff_imag = float32_sub(imag_a, imag_b, &status);
                float32 product_rr = float32_mul(diff_real, wr, &status);
                float32 product_ii = float32_mul(diff_imag, wi, &status);
                float32 product_ri = float32_mul(diff_real, wi, &status);
                float32 product_ir = float32_mul(diff_imag, wr, &status);

                real[a] = float32_add(real_a, real_b, &status);
                imag[a] = float32_add(imag_a, imag_b, &status);
                real[b] = float32_sub(product_rr, product_ii, &status);
                imag[b] = float32_add(product_ri, product_ir, &status);
            }
        }
    }

    for (unsigned int i = 0; i < count; i++) {
        uint8_t bytes[8];
        unsigned int reverse = 0;

        for (unsigned int bit = 0; bit < log2_length; bit++) {
            reverse = (reverse << 1) | ((i >> bit) & 1);
        }
        stl_le_p(bytes, real[reverse]);
        stl_le_p(bytes + 4, imag[reverse]);
        cpu_physical_memory_write(tasman_rae_fft_addr(base, i), bytes, 8);
    }
}

/*
 * Cycle latency of the RTL sequencer from latching VFFF (trigger edge) until
 * sqr_idle returns high:
 *
 *   SHPE (N) + BREV (N)
 *   + m rounds of BUTT (N/2) + TWDL (N)
 *   + (2*m + 2) turnarounds of TURNAROUND_CYCLE cycles.
 */
static uint64_t tasman_rae_fft_cycles(unsigned int log2_length)
{
    uint64_t count = 1ULL << log2_length;

    return 2 * count + (count / 2 + count) * log2_length +
           2 * (log2_length + 1) * TASMAN_RAE_FFT_TURNAROUND_CYCLES;
}

static void tasman_rae_fft_complete(void *opaque)
{
    CPURISCVState *env = opaque;

    if (!env->tasman_rae_fft_busy) {
        return;
    }
    tasman_rae_fft_compute(env, env->tasman_rae_fft_base,
                           env->tasman_rae_fft_log2_length,
                           env->tasman_rae_fft_window,
                           env->tasman_rae_fft_rounding);
    env->tasman_rae_fft_busy = false;
    /* INT_STATUS.SCC is set on the rising edge of sqr_idle, one clock
     * after the sequencer reports idle. */
    timer_mod_ns(env->tasman_rae_fft_scc_timer,
                 qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) + TASMAN_RAE_CYCLE_NS);
}

static void tasman_rae_fft_scc(void *opaque)
{
    CPURISCVState *env = opaque;

    env->tasman_rae_vcsr[TASMAN_RAE_VCSR_INT_STATUS] |=
        TASMAN_RAE_INT_STATUS_SCC;
    tasman_rae_update_irq(env);
}

void riscv_tasman_rae_init(CPURISCVState *env)
{
    env->tasman_rae_fft_timer = timer_new_ns(QEMU_CLOCK_VIRTUAL,
                                             tasman_rae_fft_complete, env);
    env->tasman_rae_fft_scc_timer = timer_new_ns(QEMU_CLOCK_VIRTUAL,
                                                 tasman_rae_fft_scc, env);
}

void riscv_tasman_rae_reset(CPURISCVState *env)
{
    if (env->tasman_rae_fft_timer) {
        timer_del(env->tasman_rae_fft_timer);
    }
    if (env->tasman_rae_fft_scc_timer) {
        timer_del(env->tasman_rae_fft_scc_timer);
    }
    env->tasman_rae_fft_busy = false;
    env->tasman_rae_fft_base = 0;
    env->tasman_rae_fft_log2_length = 0;
    env->tasman_rae_fft_window = 0;
    env->tasman_rae_fft_rounding = 0;
}
#endif

bool riscv_tasman_rae_exec(CPURISCVState *env, uint32_t insn, uintptr_t ra)
{
    unsigned int op = insn & 0x7f;
    unsigned int funct3 = extract32(insn, 12, 3);
    unsigned int funct7 = extract32(insn, 25, 7);
    unsigned int rd = extract32(insn, 7, 5);
    unsigned int rs1 = extract32(insn, 15, 5);
    unsigned int rs2 = extract32(insn, 20, 5);
    uint32_t a = rs1 ? env->gpr[rs1] : 0;
    uint32_t b = rs2 ? env->gpr[rs2] : 0;
    uint32_t result;

    if (funct3 != 7 && !(op == 0x2b && funct3 == 6)) {
        return false;
    }

    if (op == 0x0b && funct7 <= 7) {
        float_status status = tasman_rae_float_status(env, ra);

        switch (funct7) {
        case 0:
            result = float32_add(a, b, &status);
            break;
        case 1:
            result = float32_sub(a, b, &status);
            break;
        case 2:
            result = float32_mul(a, b, &status);
            break;
        case 3:
            result = float32_div(a, b, &status);
            break;
        case 4:
            result = int32_to_float32((int32_t)a, &status);
            break;
        case 5:
            result = float32_to_int32(a, &status);
            break;
        case 6:
            result = -(float32_sub(a, b, &status) >> 31);
            break;
        case 7:
            result = -(float32_sub(b, a, &status) >> 31);
            break;
        default:
            g_assert_not_reached();
        }
    } else if (op == 0x0b && funct7 >= 0x40 && funct7 <= 0x7f) {
#ifndef CONFIG_USER_ONLY
        uint32_t next_rs2;

        result = nice_vector_op(env, a, b, funct7 & 7,
                                ((funct7 >> 3) & 7) + 1, ra, &next_rs2);
#else
        return false;
#endif
    } else if (op == 0x2b && funct7 == 0x04) {
#ifndef CONFIG_USER_ONLY
        unsigned int base = a & 0x1fff;
        unsigned int length = (a >> 13) & 7;
        unsigned int window = (a >> 29) & 1 ? 2 : (b >> 30) & 3;
        unsigned int rounding = env->tasman_rae_vcsr[6] & 7;

        if (length > 3 || window > 2 ||
            ((a >> 16) & 3) == (base & 3)) {
            return false;
        }
        if (rounding >= ARRAY_SIZE(tasman_rae_round_modes)) {
            riscv_raise_exception(env, RISCV_EXCP_ILLEGAL_INST, ra);
        }
        if (!env->tasman_rae_fft_busy) {
            uint64_t cycles = tasman_rae_fft_cycles(length + 5);
            uint64_t now = qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL);

            env->tasman_rae_fft_base = base;
            env->tasman_rae_fft_log2_length = length + 5;
            env->tasman_rae_fft_window = window;
            env->tasman_rae_fft_rounding = rounding;
            env->tasman_rae_fft_busy = true;
            timer_mod_ns(env->tasman_rae_fft_timer,
                         now + cycles * TASMAN_RAE_CYCLE_NS);
        }
        result = 0;
#else
        return false;
#endif
    } else if (op == 0x2b && funct7 >= 0x40 &&
               (funct7 & 7) == 1) {
#ifndef CONFIG_USER_ONLY
        uint32_t next_rs2;

        result = nice_vector_move(env, a, ((funct7 >> 3) & 7) + 1,
                                  &next_rs2);
#else
        return false;
#endif
    } else if (op == 0x2b && funct7 == 0x4b && b == 0) {
#ifndef CONFIG_USER_ONLY
        unsigned int length = nice_vec_length(a);
        unsigned int src = (a >> 16) & 0x1fff;
        bool src_vrf = (a >> 31) & 1;

        for (unsigned int i = 0; i < length && i < ARRAY_SIZE(env->tasman_rae_vec_acc);
             i++) {
            env->tasman_rae_vec_acc[i] = nice_vec_get(env, src, i, src_vrf);
        }
        result = nice_vec_desc(env, a, b, &b);
#else
        return false;
#endif
    } else if (op == 0x2b && funct7 >= 0x40 &&
               ((funct7 & 7) == 2 || (funct7 & 7) == 3)) {
#ifndef CONFIG_USER_ONLY
        uint32_t next_rs2;

        result = nice_vector_mac(env, a, b, (funct7 & 7) == 3,
                                 ((funct7 >> 3) & 7) + 1, ra, &next_rs2);
#else
        return false;
#endif
    } else if (op == 0x2b && (funct7 & 7) == 0 &&
               funct7 <= 0x38) {
#ifndef CONFIG_USER_ONLY
        result = nice_vector_reduce(env, a, b, ra);
#else
        return false;
#endif
    } else if (op == 0x2b && funct7 == 0x03) {
        float_status status = tasman_rae_float_status(env, ra);

        result = float32_mul(a, b, &status);
        result = float32_add(result, env->tasman_rae_acc, &status);
        env->tasman_rae_acc = result;
    } else if (op == 0x2b && funct7 == 0x0b) {
        env->tasman_rae_acc = a;
        result = 0;
    } else if (op == 0x2b && (funct7 == 0x0c || funct7 == 0x14)) {
#ifndef CONFIG_USER_ONLY
        float input, output;

        memcpy(&input, &a, sizeof(input));
        output = funct7 == 0x0c ? sinf(input) : cosf(input);
        memcpy(&result, &output, sizeof(result));
#else
        return false;
#endif
    } else if (op == 0x2b && (funct7 & 7) == 7 &&
               !(funct7 & 0x20)) {
        unsigned int index = (funct7 >> 3) & 3;

        if (index == 3) {
            index = b & 0xff;
        }
        result = index < ARRAY_SIZE(env->tasman_rae_vcsr) ?
                 env->tasman_rae_vcsr[index] : 0;
        if (index == TASMAN_RAE_VCSR_STATUS) {
            result = env->tasman_rae_fft_busy ? 1 : 0;
        }
        if (funct7 & 0x40) {
            switch (index) {
            case 0:
            case 6:
            case 7:
            case 8:
            case 9:
                env->tasman_rae_vcsr[index] = a;
                break;
            case 5:
                env->tasman_rae_vcsr[index] = a & 0xffff;
                break;
            case 10:
                /* Write-one-to-clear completion status. */
                env->tasman_rae_vcsr[index] &= ~a;
                tasman_rae_update_irq(env);
                break;
            case 11:
                env->tasman_rae_vcsr[index] = a;
                tasman_rae_update_irq(env);
                break;
            }
        }
    } else if (op == 0x2b &&
               (funct7 == 0x0e || funct7 == 0x4e ||
                funct7 == 0x16 || funct7 == 0x56)) {
        unsigned int bank_a, bank_b;

        if (funct7 & 0x40) {
            bank_a = a >> 16 ? (a >> 4) & 3 : a & 3;
            bank_b = b >> 16 ? (b >> 4) & 3 : b & 3;
        } else {
            bank_a = (a >> 16) & 3;
            bank_b = (b >> 8) & 3;
        }
        if (funct7 & 0x10) {
            result = -((a >> 16 && (a & 15)) ||
                       (b >> 16 && (b & 15)) || bank_a == bank_b);
        } else {
            unsigned int bank = (bank_a + 1) & 3;

            if (bank == bank_b) {
                bank = (bank + 1) & 3;
            }
            result = (env->tasman_rae_vcsr[9] & 0x1ffc) | bank;
        }
    } else {
        return false;
    }

    if (rd) {
        env->gpr[rd] = (target_ulong)(target_long)(int32_t)result;
    }
    return true;
}

