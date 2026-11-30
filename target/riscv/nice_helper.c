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
#include <math.h>
#endif

uint32_t nice_buf[3] = {0};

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

static float_status tasman_rae_float_status(CPURISCVState *env, uintptr_t ra)
{
    static const FloatRoundMode modes[] = {
        float_round_nearest_even, float_round_to_zero, float_round_up,
        float_round_down, float_round_ties_away,
    };
    unsigned int mode = env->tasman_rae_vcsr[6] & 7;
    float_status status = { 0 };

    if (mode >= ARRAY_SIZE(modes)) {
        riscv_raise_exception(env, RISCV_EXCP_ILLEGAL_INST, ra);
    }
    set_default_nan_mode(true, &status);
    set_float_rounding_mode(modes[mode], &status);
    return status;
}

#ifndef CONFIG_USER_ONLY
static hwaddr tasman_rae_fft_addr(unsigned int base, unsigned int sample)
{
    unsigned int row = ((((base >> 2) + sample / 2) & 0x7ff) << 2) |
                       (base & 3);

    return 0x20000000 + row * 16 + (sample & 1) * 8;
}

static void tasman_rae_fft(unsigned int base, unsigned int log2_length)
{
    double real[256], imag[256];
    unsigned int count = 1u << log2_length;

    for (unsigned int i = 0; i < count; i++) {
        uint8_t bytes[8];
        uint32_t bits;
        float value;
        unsigned int reverse = 0;
        unsigned int coefficient =
            ((i >> (11 - log2_length)) << 1) | (i & 1);
        float window = 0.5 - 0.5 * cos(2 * M_PI * coefficient / 1024);

        for (unsigned int bit = 0; bit < log2_length; bit++) {
            reverse = (reverse << 1) | ((i >> bit) & 1);
        }
        cpu_physical_memory_read(tasman_rae_fft_addr(base, i), bytes, 8);
        bits = ldl_le_p(bytes);
        memcpy(&value, &bits, sizeof(value));
        real[reverse] = (float)(value * window);
        bits = ldl_le_p(bytes + 4);
        memcpy(&value, &bits, sizeof(value));
        imag[reverse] = (float)(value * window);
    }

    for (unsigned int length = 2; length <= count; length <<= 1) {
        for (unsigned int start = 0; start < count; start += length) {
            for (unsigned int j = 0; j < length / 2; j++) {
                unsigned int a = start + j, b = a + length / 2;
                double angle = -2 * M_PI * j / length;
                double wr = cos(angle), wi = sin(angle);
                double r = real[b] * wr - imag[b] * wi;
                double im = real[b] * wi + imag[b] * wr;

                real[b] = real[a] - r;
                imag[b] = imag[a] - im;
                real[a] += r;
                imag[a] += im;
            }
        }
    }

    for (unsigned int i = 0; i < count; i++) {
        uint8_t bytes[8];
        uint32_t bits;
        float value = real[i];

        memcpy(&bits, &value, sizeof(bits));
        stl_le_p(bytes, bits);
        value = imag[i];
        memcpy(&bits, &value, sizeof(bits));
        stl_le_p(bytes + 4, bits);
        cpu_physical_memory_write(tasman_rae_fft_addr(base, i), bytes, 8);
    }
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

    if (funct3 != 7) {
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
    } else if (op == 0x2b && funct7 == 0x04) {
#ifndef CONFIG_USER_ONLY
        unsigned int base = a & 0x1fff;
        unsigned int length = (a >> 13) & 7;

        if (length > 3 || (a >> 29) != 1 ||
            (b >> 30) != 0 || ((b >> 8) & 0x1fff) != base ||
            ((a >> 16) & 3) == (base & 3)) {
            return false;
        }
        tasman_rae_fft(base, length + 5);
        result = 0;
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
    } else if (op == 0x2b && (funct7 & 7) == 7 &&
               !(funct7 & 0x20)) {
        unsigned int index = (funct7 >> 3) & 3;

        if (index == 3) {
            index = b & 0xff;
        }
        result = index < ARRAY_SIZE(env->tasman_rae_vcsr) ?
                 env->tasman_rae_vcsr[index] : 0;
        if (funct7 & 0x40) {
            switch (index) {
            case 0:
            case 6:
            case 7:
            case 8:
            case 9:
            case 11:
                env->tasman_rae_vcsr[index] = a;
                break;
            case 5:
                env->tasman_rae_vcsr[index] = a & 0xffff;
                break;
            case 10:
                env->tasman_rae_vcsr[index] &= ~a;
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

