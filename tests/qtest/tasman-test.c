/*
 * Tasman board and UART smoke tests.
 *
 * SPDX-License-Identifier: GPL-2.0-or-later
 */

#include "qemu/osdep.h"
#include "qemu/bswap.h"
#include "qemu/sockets.h"
#include "qapi/error.h"
#include "libqtest.h"
#include "qapi/qmp/qdict.h"
#include "qapi/qmp/qlist.h"
#include "qapi/qmp/qobject.h"
#include <math.h>

#define UART 0x40002000
#define SYSC 0x40000000
#define ADC1 0x43000000
#define ADC2 0x43001000
#define RFPLL 0x40005000
#define ECLIC_IP19 (0x18021000 + 19 * 4)
#define ECLIC_IP24 (0x18021000 + 24 * 4)
#define ECLIC_IP26 (0x18021000 + 26 * 4)

#define RV_LUI(rd, imm) ((imm) | ((rd) << 7) | 0x37)
#define RV_ADDI(rd, rs1, imm) \
    (((imm) << 20) | ((rs1) << 15) | ((rd) << 7) | 0x13)
#define RV_ANDI(rd, rs1, imm) \
    ((((imm) & 0xfff) << 20) | ((rs1) << 15) | (7 << 12) | \
     ((rd) << 7) | 0x13)
#define RV_SW(rs2, rs1, off) \
    ((((off) & 0xfe0) << 20) | ((rs2) << 20) | ((rs1) << 15) | \
     (2 << 12) | (((off) & 0x1f) << 7) | 0x23)
#define RV_NICE(op, fn, rd, rs1, rs2) \
    (((uint32_t)(fn) << 25) | ((rs2) << 20) | ((rs1) << 15) | \
     (7 << 12) | ((rd) << 7) | (op))
#define RV_LW(rd, rs1, off) \
    (((off) << 20) | ((rs1) << 15) | (2 << 12) | ((rd) << 7) | 0x03)
#define RV_CSR(rd, csr, rs1, funct3) \
    (((csr) << 20) | ((rs1) << 15) | ((funct3) << 12) | ((rd) << 7) | 0x73)
#define RV_BNE(rs1, rs2, off) \
    ((((off) & 0x1000) << 19) | (((off) & 0x7e0) << 20) | \
     ((rs2) << 20) | ((rs1) << 15) | (1 << 12) | \
     (((off) & 0x1e) << 7) | (((off) & 0x800) >> 4) | 0x63)
#define RV_BEQ(rs1, rs2, off) \
    ((((off) & 0x1000) << 19) | (((off) & 0x7e0) << 20) | \
     ((rs2) << 20) | ((rs1) << 15) | (0 << 12) | \
     (((off) & 0x1e) << 7) | (((off) & 0x800) >> 4) | 0x63)

static void test_mcycle_frequency(void)
{
    static const uint32_t program[] = {
        RV_LUI(5, 0x20000000),
        RV_LUI(6, 0x18030000),
        RV_LW(7, 6, 0),
        RV_CSR(8, 0xb00, 0, 2),
        RV_LUI(9, 0x1000000),
        RV_ADDI(9, 9, 0xfff),
        RV_BNE(9, 0, -4),
        RV_CSR(10, 0xb00, 0, 2),
        RV_LW(11, 6, 0),
        RV_SW(7, 5, 0), RV_SW(8, 5, 4),
        RV_SW(10, 5, 8), RV_SW(11, 5, 12),
        RV_ADDI(12, 0, 1),
        RV_CSR(0, 0x320, 12, 1),
        RV_ADDI(12, 0, 7),
        RV_CSR(0, 0xb80, 12, 1),
        RV_ADDI(12, 0, 0xfff),
        RV_CSR(0, 0xb00, 12, 1),
        RV_CSR(13, 0xb00, 0, 2),
        RV_CSR(14, 0xb80, 0, 2),
        RV_SW(13, 5, 16), RV_SW(14, 5, 20),
        RV_LUI(9, 0x1000),
        RV_ADDI(9, 9, 0xfff),
        RV_BNE(9, 0, -4),
        RV_CSR(13, 0xb00, 0, 2),
        RV_SW(13, 5, 24),
        RV_CSR(0, 0x320, 0, 1),
        RV_ADDI(9, 0, 32),
        RV_ADDI(9, 9, 0xfff),
        RV_BNE(9, 0, -4),
        RV_CSR(14, 0xb80, 0, 2),
        RV_SW(14, 5, 28),
        RV_CSR(13, 0xfc2, 0, 2), RV_SW(13, 5, 36),
        RV_ADDI(12, 0, 1), RV_SW(12, 5, 32),
        0x0000006f,
    };
    uint32_t image[G_N_ELEMENTS(program)];
    g_autofree char *path = NULL;
    int fd;

    if (!qtest_has_accel("tcg")) {
        g_test_skip("TCG is unavailable");
        return;
    }

    for (size_t i = 0; i < G_N_ELEMENTS(program); i++) {
        image[i] = cpu_to_le32(program[i]);
    }
    fd = g_file_open_tmp("tasman-cycle-XXXXXX", &path, NULL);
    g_assert_cmpint(fd, >=, 0);
    close(fd);
    g_assert_true(g_file_set_contents(path, (const char *)image,
                                      sizeof(image), NULL));

    for (int mode = 0; mode < 2; mode++) {
        g_autofree char *args = g_strdup_printf(
            "-machine tasman_emu -accel tcg -S -serial null %s -kernel %s",
            mode ? "-icount shift=5,align=off,sleep=off" : "", path);
        QTestState *qts = qtest_init(args);
        uint32_t elapsed, cycles;
        uint64_t frequency;

        qtest_qmp_assert_success(qts, "{'execute':'cont'}");
        for (int i = 0; i < 500 && !qtest_readl(qts, 0x20000020); i++) {
            g_usleep(10000);
        }
        g_assert_cmphex(qtest_readl(qts, 0x20000020), ==, 1);
        elapsed = qtest_readl(qts, 0x2000000c) -
                  qtest_readl(qts, 0x20000000);
        cycles = qtest_readl(qts, 0x20000008) -
                 qtest_readl(qts, 0x20000004);
        g_assert_cmpuint(elapsed, >, 50);
        frequency = (uint64_t)cycles * 65616 / elapsed;
        g_assert_cmpuint(frequency, >, 39600000);
        g_assert_cmpuint(frequency, <, 40400000);
        g_assert_cmphex(qtest_readl(qts, 0x20000010), ==, 0xffffffff);
        g_assert_cmphex(qtest_readl(qts, 0x20000014), ==, 7);
        g_assert_cmphex(qtest_readl(qts, 0x20000018), ==, 0xffffffff);
        g_assert_cmphex(qtest_readl(qts, 0x2000001c), ==, 8);
        g_assert_cmphex(qtest_readl(qts, 0x20000024) & 4, ==, 4);
        qtest_quit(qts);
    }
    g_assert_cmpint(unlink(path), ==, 0);
}

static void test_rae_scalar(void)
{
    static const uint32_t program[] = {
        RV_LUI(5, 0x20000000),
        RV_LUI(10, 0x40000000),
        RV_LUI(11, 0x40400000),
        RV_NICE(0x2b, 0x03, 6, 0, 0), RV_SW(6, 5, 56),
        RV_ADDI(12, 0, 6),
        RV_NICE(0x2b, 0x1f, 6, 0, 12), RV_SW(6, 5, 60),
        RV_NICE(0x0b, 0, 6, 10, 11), RV_SW(6, 5, 0),
        RV_NICE(0x0b, 1, 6, 11, 10), RV_SW(6, 5, 4),
        RV_NICE(0x0b, 2, 6, 10, 11), RV_SW(6, 5, 8),
        RV_NICE(0x0b, 3, 6, 11, 10), RV_SW(6, 5, 12),
        RV_ADDI(12, 0, 3),
        RV_NICE(0x0b, 4, 6, 12, 0), RV_SW(6, 5, 16),
        RV_NICE(0x0b, 5, 6, 11, 0), RV_SW(6, 5, 20),
        RV_NICE(0x0b, 6, 6, 10, 11), RV_SW(6, 5, 24),
        RV_NICE(0x0b, 7, 6, 10, 11), RV_SW(6, 5, 28),
        RV_NICE(0x2b, 0x0b, 6, 10, 0),
        RV_NICE(0x2b, 0x03, 6, 10, 11), RV_SW(6, 5, 32),
        RV_NICE(0x2b, 0x1f, 6, 0, 0), RV_SW(6, 5, 36),
        RV_ADDI(12, 0, 6),
        RV_NICE(0x2b, 0x5f, 6, 12, 12),
        RV_NICE(0x2b, 0x1f, 6, 0, 12), RV_SW(6, 5, 40),
        RV_NICE(0x2b, 0x5f, 6, 0, 12),
        RV_ADDI(12, 0, 1),
        RV_ADDI(13, 0, 2),
        RV_NICE(0x2b, 0x4e, 6, 12, 13), RV_SW(6, 5, 44),
        RV_NICE(0x2b, 0x56, 6, 12, 12), RV_SW(6, 5, 48),
        RV_NICE(0x0b, 0, 0, 10, 11),
        RV_ADDI(12, 0, 6),
        RV_ADDI(13, 0, 1),
        RV_NICE(0x2b, 0x5f, 6, 13, 12),
        RV_LUI(13, 0x3fc00000),
        RV_NICE(0x0b, 5, 6, 13, 0), RV_SW(6, 5, 64),
        RV_ADDI(6, 0, 1), RV_SW(6, 5, 52),
        0x0000006f,
    };
    static const uint32_t expected[] = {
        0x40a00000, 0x3f800000, 0x40c00000, 0x3fc00000,
        0x40400000, 3, 0xffffffff, 0, 0x41000000,
        0x00010001, 6, 3, 0xffffffff, 1,
    };
    uint32_t image[G_N_ELEMENTS(program)];
    g_autofree char *path = NULL;
    g_autofree char *args = NULL;
    QTestState *qts;
    int fd;

    if (!qtest_has_accel("tcg")) {
        g_test_skip("TCG is unavailable");
        return;
    }

    for (size_t i = 0; i < G_N_ELEMENTS(program); i++) {
        image[i] = cpu_to_le32(program[i]);
    }
    fd = g_file_open_tmp("tasman-rae-XXXXXX", &path, NULL);
    g_assert_cmpint(fd, >=, 0);
    close(fd);
    g_assert_true(g_file_set_contents(path, (const char *)image,
                                      sizeof(image), NULL));
    args = g_strdup_printf("-machine tasman_emu -accel tcg -S "
                           "-serial null -kernel %s", path);
    qts = qtest_init(args);
    qtest_qmp_assert_success(qts, "{'execute':'cont'}");
    for (unsigned int i = 0; i < 300 && !qtest_readl(qts, 0x20000034); i++) {
        g_usleep(10000);
    }
    for (size_t i = 0; i < G_N_ELEMENTS(expected); i++) {
        g_assert_cmphex(qtest_readl(qts, 0x20000000 + i * 4), ==, expected[i]);
    }
    g_assert_cmphex(qtest_readl(qts, 0x20000038), ==, 0);
    g_assert_cmphex(qtest_readl(qts, 0x2000003c), ==, 0);
    g_assert_cmphex(qtest_readl(qts, 0x20000040), ==, 1);
    qtest_writel(qts, 0x20000034, 0);
    qtest_qmp_assert_success(qts, "{'execute':'system_reset'}");
    for (unsigned int i = 0; i < 300 && !qtest_readl(qts, 0x20000034); i++) {
        g_usleep(10000);
    }
    g_assert_cmphex(qtest_readl(qts, 0x20000034), ==, 1);
    g_assert_cmphex(qtest_readl(qts, 0x20000038), ==, 0);
    g_assert_cmphex(qtest_readl(qts, 0x2000003c), ==, 0);
    qtest_quit(qts);
    g_assert_cmpint(unlink(path), ==, 0);
}

static void test_rae_fft(void)
{
    static const uint32_t program[] = {
        RV_LUI(5, 0x20000000),
        RV_LUI(10, 0x23020000), RV_ADDI(10, 10, 0x200),
        RV_LUI(11, 0x20000),
        RV_NICE(0x2b, 0x04, 6, 10, 11),
        /* Wait for the asynchronous FFT sequencer to report idle. */
        RV_ADDI(12, 0, 1),
        RV_NICE(0x2b, 0x1f, 6, 0, 12),
        RV_ANDI(7, 6, 1),
        RV_BNE(7, 0, -8),
        RV_ADDI(6, 0, 1), RV_SW(6, 5, 0),
        0x0000006f,
    };
    static const struct {
        unsigned int count;
        unsigned int sample;
    } cases[] = {
        { 32, 16 },
        { 64, 32 },
        { 128, 16 },
        { 256, 8 },
    };
    uint32_t image[G_N_ELEMENTS(program)];
    g_autofree char *path = NULL;
    int fd;

    if (!qtest_has_accel("tcg")) {
        g_test_skip("TCG is unavailable");
        return;
    }

    for (size_t i = 0; i < G_N_ELEMENTS(program); i++) {
        image[i] = cpu_to_le32(program[i]);
    }
    fd = g_file_open_tmp("tasman-fft-XXXXXX", &path, NULL);
    g_assert_cmpint(fd, >=, 0);
    close(fd);
    for (unsigned int c = 0; c < G_N_ELEMENTS(cases); c++) {
        unsigned int count = cases[c].count;
        unsigned int sample = cases[c].sample;
        unsigned int coefficient = sample * 1024 / count;
        unsigned int coefficient_step = 1024 / count;
        float window0 = 0.5 - 0.5 * cos(2 * M_PI * coefficient / 1024);
        float window1 = 0.5 - 0.5 * cos(2 * M_PI *
                                       (coefficient + coefficient_step) /
                                       1024);

        image[1] = cpu_to_le32(RV_LUI(10, 0x23020000 | (c << 13)));
        g_assert_true(g_file_set_contents(path, (const char *)image,
                                          sizeof(image), NULL));
        for (int mode = 0; mode < 2; mode++) {
            g_autofree char *args = g_strdup_printf(
                "-machine tasman_emu -accel tcg -S -serial null %s -kernel %s",
                mode ? "-icount shift=5,align=off,sleep=off" : "", path);
            QTestState *qts = qtest_init(args);
            uint32_t input = 0x20002000 + (sample / 2) * 64;
            uint32_t after = 0x20002000 + (count / 2) * 64;

            qtest_writel(qts, input, 0x3f800000);
            qtest_writel(qts, input + 8, 0xbf000000);
            qtest_writel(qts, input + 12, 0x3e800000);
            qtest_writel(qts, after, 0x12345678);
            qtest_writel(qts, 0x20002010, 0x87654321);
            qtest_qmp_assert_success(qts, "{'execute':'cont'}");
            for (int i = 0; i < 300 && !qtest_readl(qts, 0x20000000); i++) {
                g_usleep(10000);
            }
            g_assert_cmphex(qtest_readl(qts, 0x20000000), ==, 1);
            for (unsigned int i = 0; i < count; i++) {
                uint32_t addr = 0x20002000 + (i / 2) * 64 + (i & 1) * 8;
                uint32_t bits = qtest_readl(qts, addr);
                float real, imag;
                double angle = -2 * M_PI * i * sample / count;
                double angle2 = -2 * M_PI * i * (sample + 1) / count;
                double input_real = (float)(-0.5f * window1);
                double input_imag = (float)(0.25f * window1);
                double expected_real = window0 * cos(angle) +
                    input_real * cos(angle2) - input_imag * sin(angle2);
                double expected_imag = window0 * sin(angle) +
                    input_real * sin(angle2) + input_imag * cos(angle2);

                memcpy(&real, &bits, sizeof(real));
                bits = qtest_readl(qts, addr + 4);
                memcpy(&imag, &bits, sizeof(imag));
                g_assert_cmpfloat(fabs(real - expected_real), <, 1e-6);
                g_assert_cmpfloat(fabs(imag - expected_imag), <, 1e-6);
            }
            g_assert_cmphex(qtest_readl(qts, after), ==, 0x12345678);
            g_assert_cmphex(qtest_readl(qts, 0x20002010), ==, 0x87654321);
            qtest_quit(qts);
        }
    }
    g_assert_cmpint(unlink(path), ==, 0);
}

static void test_rae_fft_irq(void)
{
    static const uint32_t program[] = {
        RV_LUI(5, 0x20000000),
        /* FFT32: dst row 0x200, src1 row 0x302, no scaling, length field 0,
         * Hann window bit set (matches test_rae_fft). */
        RV_LUI(10, 0x23020000), RV_ADDI(10, 10, 0x200),
        RV_LUI(11, 0x20000),
        RV_NICE(0x2b, 0x04, 6, 10, 11),
        /* Wait for VCSR INT_STATUS (index 10) SCC (bit 0), then store it. */
        RV_ADDI(12, 0, 10),
        RV_NICE(0x2b, 0x1f, 6, 0, 12),
        RV_ANDI(7, 6, 1),
        RV_BEQ(7, 0, -8),
        RV_SW(6, 5, 0),
        /* Tell the host the completion status is latched. */
        RV_ADDI(6, 0, 1), RV_SW(6, 5, 4),
        /* Wait for host ack1 at 0x20000010. */
        RV_ADDI(20, 5, 0x10),
        RV_LW(6, 20, 0), RV_ADDI(7, 6, 0xfff), RV_BNE(7, 0, -8),
        /* Write VCSR INT_ENABLE (index 11) = 1. */
        RV_ADDI(12, 0, 1), RV_ADDI(13, 0, 11),
        RV_NICE(0x2b, 0x5f, 0, 12, 13),
        RV_SW(6, 5, 8),
        /* Wait for host ack2 at 0x20000014. */
        RV_ADDI(20, 5, 0x14),
        RV_LW(6, 20, 0), RV_ADDI(7, 6, 0xfff), RV_BNE(7, 0, -8),
        /* Write INT_STATUS = 1 (W1C), then read it back at offset 0xc. */
        RV_ADDI(12, 0, 1), RV_ADDI(13, 0, 10),
        RV_NICE(0x2b, 0x5f, 0, 12, 13),
        RV_ADDI(12, 0, 10),
        RV_NICE(0x2b, 0x1f, 6, 0, 12), RV_SW(6, 5, 12),
        RV_ADDI(6, 0, 1), RV_SW(6, 5, 0x18),
        0x0000006f,
    };
    uint32_t image[G_N_ELEMENTS(program)];
    g_autofree char *path = NULL;
    g_autofree char *args = NULL;
    QTestState *qts;
    int fd;

    if (!qtest_has_accel("tcg")) {
        g_test_skip("TCG is unavailable");
        return;
    }

    for (size_t i = 0; i < G_N_ELEMENTS(program); i++) {
        image[i] = cpu_to_le32(program[i]);
    }
    fd = g_file_open_tmp("tasman-fft-irq-XXXXXX", &path, NULL);
    g_assert_cmpint(fd, >=, 0);
    close(fd);
    g_assert_true(g_file_set_contents(path, (const char *)image,
                                      sizeof(image), NULL));
    args = g_strdup_printf("-machine tasman_emu -accel tcg -S "
                           "-serial null -kernel %s", path);
    qts = qtest_init(args);
    qtest_qmp_assert_success(qts, "{'execute':'cont'}");

    for (int i = 0; i < 300 && !qtest_readl(qts, 0x20000004); i++) {
        g_usleep(10000);
    }
    /* The transform completed and latched INT_STATUS.SCC while IRQ26 was
     * still masked by INT_ENABLE. */
    g_assert_cmphex(qtest_readl(qts, 0x20000000), ==, 1);
    g_assert_cmphex(qtest_readb(qts, ECLIC_IP26) & 1, ==, 0);
    qtest_writel(qts, 0x20000010, 1);

    for (int i = 0; i < 300 && !qtest_readl(qts, 0x20000008); i++) {
        g_usleep(10000);
    }
    /* Enabling INT_ENABLE raises the level-sensitive ECLIC IRQ26 input. */
    g_assert_cmphex(qtest_readb(qts, ECLIC_IP26) & 1, ==, 1);
    qtest_writel(qts, 0x20000014, 1);

    for (int i = 0; i < 300 && !qtest_readl(qts, 0x20000018); i++) {
        g_usleep(10000);
    }
    /* Clearing INT_STATUS with a W1C write deasserts IRQ26. */
    g_assert_cmphex(qtest_readl(qts, 0x2000000c), ==, 0);
    g_assert_cmphex(qtest_readb(qts, ECLIC_IP26) & 1, ==, 0);
    qtest_quit(qts);
    g_assert_cmpint(unlink(path), ==, 0);
}

static void test_rae_fft_delay(void)
{
    static const uint32_t program[] = {
        RV_LUI(5, 0x20000000),
        RV_LUI(10, 0x23020000), RV_ADDI(10, 10, 0x200),
        RV_LUI(11, 0x20000),
        RV_ADDI(12, 0, 1),                 /* VCSR STATUS index */
        RV_ADDI(13, 0, 10),                /* VCSR INT_STATUS index */
        RV_CSR(20, 0xb00, 0, 2),           /* mcycle before launch */
        RV_NICE(0x2b, 0x04, 6, 10, 11),    /* launch FFT */
        RV_NICE(0x2b, 0x1f, 6, 0, 12),     /* read STATUS immediately */
        RV_SW(6, 5, 0),
        RV_NICE(0x2b, 0x1f, 7, 0, 13),     /* read INT_STATUS */
        RV_SW(7, 5, 4),
        RV_NICE(0x2b, 0x1f, 6, 0, 12),     /* poll busy clear */
        RV_ANDI(7, 6, 1),
        RV_BNE(7, 0, -8),
        RV_CSR(21, 0xb00, 0, 2),           /* mcycle after busy clear */
        RV_NICE(0x2b, 0x1f, 7, 0, 13),     /* poll SCC set */
        RV_ANDI(8, 7, 1),
        RV_BEQ(8, 0, -8),
        RV_CSR(22, 0xb00, 0, 2),           /* mcycle after SCC set */
        RV_SW(20, 5, 8),
        RV_SW(21, 5, 12),
        RV_SW(22, 5, 16),
        RV_SW(7, 5, 20),
        RV_ADDI(6, 0, 1),
        RV_SW(6, 5, 24),
        0x0000006f,
    };
    static const struct {
        unsigned int count;
        uint32_t cycles;
    } cases[] = {
        /* RTL sequencer latency for m=5..8, TURNAROUND_CYCLE=10. */
        { 32, 424 },
        { 64, 844 },
        { 128, 1760 },
        { 256, 3764 },
    };
    uint32_t image[G_N_ELEMENTS(program)];
    g_autofree char *path = NULL;
    int fd;

    if (!qtest_has_accel("tcg")) {
        g_test_skip("TCG is unavailable");
        return;
    }

    for (size_t i = 0; i < G_N_ELEMENTS(program); i++) {
        image[i] = cpu_to_le32(program[i]);
    }
    fd = g_file_open_tmp("tasman-fft-delay-XXXXXX", &path, NULL);
    g_assert_cmpint(fd, >=, 0);
    close(fd);
    for (unsigned int c = 0; c < G_N_ELEMENTS(cases); c++) {
        g_autofree char *args = NULL;
        QTestState *qts;
        uint32_t immediate_busy, immediate_scc, start, busy_end, scc_end;
        uint32_t busy_cycles, scc_cycles, final_scc;

        image[1] = cpu_to_le32(RV_LUI(10, 0x23020000 | (c << 13)));
        g_assert_true(g_file_set_contents(path, (const char *)image,
                                          sizeof(image), NULL));
        args = g_strdup_printf(
            "-machine tasman_emu -accel tcg -S -serial null "
            "-icount shift=5,align=off,sleep=off -kernel %s", path);
        qts = qtest_init(args);
        qtest_qmp_assert_success(qts, "{'execute':'cont'}");
        for (int i = 0; i < 300 && !qtest_readl(qts, 0x20000018); i++) {
            g_usleep(10000);
        }
        g_assert_cmphex(qtest_readl(qts, 0x20000018), ==, 1);
        immediate_busy = qtest_readl(qts, 0x20000000);
        immediate_scc = qtest_readl(qts, 0x20000004);
        start = qtest_readl(qts, 0x20000008);
        busy_end = qtest_readl(qts, 0x2000000c);
        scc_end = qtest_readl(qts, 0x20000010);
        final_scc = qtest_readl(qts, 0x20000014);
        busy_cycles = busy_end - start;
        scc_cycles = scc_end - start;
        g_test_message("FFT %u: expected %u, busy %u, scc %u",
                       cases[c].count, cases[c].cycles,
                       busy_cycles, scc_cycles);

        g_assert_cmphex(immediate_busy, ==, 1);
        g_assert_cmphex(immediate_scc, ==, 0);
        g_assert_cmphex(final_scc & 1, ==, 1);
        g_assert_cmpuint(busy_cycles, >=, cases[c].cycles);
        g_assert_cmpuint(busy_cycles, <=, cases[c].cycles + 128);
        g_assert_cmpuint(scc_cycles, >=, busy_cycles);
        g_assert_cmpuint(scc_cycles, <=, cases[c].cycles + 256);
        qtest_quit(qts);
    }
    g_assert_cmpint(unlink(path), ==, 0);
}

static void test_memory_and_uart(void)
{
    g_autofree char *path = NULL;
    g_autofree char *args = NULL;
    g_autofree char *output = NULL;
    gsize length;
    QTestState *qts;
    int fd = g_file_open_tmp("tasman-uart-XXXXXX", &path, NULL);

    g_assert_cmpint(fd, >=, 0);
    close(fd);
    args = g_strdup_printf("-machine tasman_emu -chardev file,id=uart,path=%s "
                           "-serial chardev:uart", path);
    qts = qtest_init(args);

    qtest_writel(qts, 0x20000000, 0x12345678);
    qtest_writel(qts, 0x90001ffc, 0xabcdef01);
    g_assert_cmphex(qtest_readl(qts, 0x20000000), ==, 0x12345678);
    g_assert_cmphex(qtest_readl(qts, 0x90001ffc), ==, 0xabcdef01);

    g_assert_cmphex(qtest_readl(qts, UART + 4), ==, 0x105);
    g_assert_cmpuint(qtest_readl(qts, UART + 0x18), >=, 2);
    qtest_writel(qts, UART, 'X');
    qtest_writel(qts, UART + 8, 1);
    qtest_writel(qts, UART + 0x14, 433);
    g_assert_cmpuint(qtest_readl(qts, UART + 0x14), ==, 433);
    qtest_writel(qts, UART + 0x0c, 2);
    qtest_writel(qts, UART, 'A');
    g_assert_cmphex(qtest_readl(qts, UART + 0x10) & 2, ==, 2);
    g_assert_cmphex(qtest_readb(qts, ECLIC_IP19) & 1, ==, 1);
    qtest_writel(qts, UART + 0x10, 0);
    g_assert_cmphex(qtest_readb(qts, ECLIC_IP19) & 1, ==, 0);
    qtest_writel(qts, UART + 8, 0x80);
    g_assert_cmpuint(qtest_readl(qts, UART + 8), ==, 0);
    g_assert_cmpuint(qtest_readl(qts, UART + 0x14), ==, 0);
    qtest_quit(qts);

    g_assert_true(g_file_get_contents(path, &output, &length, NULL));
    g_assert_cmpuint(length, ==, 1);
    g_assert_cmpmem(output, length, "A", 1);
    g_assert_cmpint(unlink(path), ==, 0);
}

static void test_flash_size(void)
{
    g_autofree char *path = NULL;
    g_autofree char *args = NULL;
    g_autofree uint8_t *image = g_malloc0(0x20000);
    int fd = g_file_open_tmp("tasman-flash-XXXXXX", &path, NULL);
    QTestState *qts;

    g_assert_cmpint(fd, >=, 0);
    close(fd);
    stl_le_p(image + 0x8000, 0x12345678);
    stl_le_p(image + 0x1fffc, 0xabcdef01);
    g_assert_true(g_file_set_contents(path, (const char *)image, 0x20000, NULL));
    args = g_strdup_printf("-machine tasman_emu -serial null -kernel %s", path);
    qts = qtest_init(args);
    g_assert_cmphex(qtest_readl(qts, 0x08008000), ==, 0x12345678);
    g_assert_cmphex(qtest_readl(qts, 0x0801fffc), ==, 0xabcdef01);
    qtest_quit(qts);
    g_assert_cmpint(unlink(path), ==, 0);
}

static void test_sysc_registers(void)
{
    static const struct {
        uint32_t offset;
        uint32_t reset;
    } writable[] = {
        { 0x008, 0 }, { 0x010, 0 }, { 0x014, 0 },
        { 0x01c, 0 }, { 0x020, 0 }, { 0xf00, 0x01e00810 },
        { 0xf04, 1 }, { 0xf0c, 1 }, { 0xf10, 0 },
    };
    QTestState *qts = qtest_init("-machine tasman_emu -serial null");

    g_assert_cmphex(qtest_readl(qts, SYSC), ==, 0x5555aaaa);
    g_assert_cmpuint(qtest_readl(qts, SYSC + 0x0c), ==, 1700);
    g_assert_cmphex(qtest_readl(qts, SYSC + 0x04), ==, 0);
    for (size_t i = 0; i < G_N_ELEMENTS(writable); i++) {
        g_assert_cmphex(qtest_readl(qts, SYSC + writable[i].offset),
                        ==, writable[i].reset);
        qtest_writel(qts, SYSC + writable[i].offset, 0xa5a50000 | i);
        g_assert_cmphex(qtest_readl(qts, SYSC + writable[i].offset),
                        ==, 0xa5a50000 | i);
    }

    qtest_writel(qts, SYSC + 0x18, 0x00000599);
    g_assert_cmphex(qtest_readl(qts, SYSC + 0x18), ==, 0x00000599);
    qtest_writel(qts, SYSC + 0x18, 0x00000a09);
    g_assert_cmphex(qtest_readl(qts, SYSC + 0x18), ==, 0x00000a81);
    qtest_writel(qts, SYSC + 0x18, 0x00000000);
    g_assert_cmphex(qtest_readl(qts, SYSC + 0x18), ==, 0x80);
    qtest_writel(qts, SYSC, 0);
    qtest_writel(qts, SYSC + 0x0c, 0xffffffff);
    qtest_writel(qts, SYSC + 0x04, 1);
    qtest_writel(qts, SYSC + 0x24, 1);
    g_assert_cmphex(qtest_readl(qts, SYSC), ==, 0x5555aaaa);
    g_assert_cmpuint(qtest_readl(qts, SYSC + 0x0c), ==, 1700);
    g_assert_cmphex(qtest_readl(qts, SYSC + 0x04), ==, 0);
    g_assert_cmphex(qtest_readl(qts, SYSC + 0x24), ==, 0);
    qtest_writeb(qts, SYSC + 0x1c, 0xff);
    g_assert_cmphex(qtest_readl(qts, SYSC + 0x1c), ==, 0xa5a50003);

    qtest_qmp_assert_success(qts, "{'execute':'system_reset'}");
    g_assert_cmphex(qtest_readl(qts, SYSC + 0x18), ==, 0);
    g_assert_cmpuint(qtest_readl(qts, SYSC + 0x0c), ==, 1700);
    g_assert_cmphex(qtest_readl(qts, SYSC + 0x04), ==, 0);
    for (size_t i = 0; i < G_N_ELEMENTS(writable); i++) {
        g_assert_cmphex(qtest_readl(qts, SYSC + writable[i].offset),
                        ==, writable[i].reset);
    }
    qtest_quit(qts);
}

static void test_adc_registers(void)
{
    static const struct {
        uint32_t offset;
        uint32_t reset;
    } writable[] = {
        { 0x04, 0x20 },
        { 0x20, 0 }, { 0x24, 0 }, { 0x28, 0 }, { 0x2c, 0 },
        { 0x30, 0 }, { 0x34, 0 }, { 0x38, 0 },
        { 0xf00, 0 }, { 0xf04, 0 },
    };
    static const uint32_t bases[] = { ADC1, ADC2 };
    QTestState *qts = qtest_init("-machine tasman_emu -serial null");

    for (size_t j = 0; j < G_N_ELEMENTS(bases); j++) {
        uint32_t base = bases[j];

        for (size_t i = 0; i < G_N_ELEMENTS(writable); i++) {
            uint32_t value = 0xf0f0a500 | (j << 4) | i;

            g_assert_cmphex(qtest_readl(qts, base + writable[i].offset),
                            ==, writable[i].reset);
            qtest_writel(qts, base + writable[i].offset, value);
            g_assert_cmphex(qtest_readl(qts, base + writable[i].offset),
                            ==, value);
        }
        qtest_writel(qts, base, 0xffffffff);
        qtest_writel(qts, base + 0x08, 0xffffffff);
        qtest_writel(qts, base + 0x3c, 0xffffffff);
        qtest_writel(qts, base + 0x100, 0xffffffff);
        g_assert_cmphex(qtest_readl(qts, base), ==, 0);
        g_assert_cmphex(qtest_readl(qts, base + 0x08), ==, 0);
        g_assert_cmphex(qtest_readl(qts, base + 0x3c), ==, 0);
        g_assert_cmphex(qtest_readl(qts, base + 0x100), ==, 0);
        qtest_writeb(qts, base + 0x20, 0xff);
        g_assert_cmphex(qtest_readl(qts, base + 0x20),
                        ==, 0xf0f0a501 | (j << 4));
    }
    g_assert_cmphex(qtest_readl(qts, ADC1 + 0x20), !=,
                    qtest_readl(qts, ADC2 + 0x20));

    qtest_qmp_assert_success(qts, "{'execute':'system_reset'}");
    for (size_t j = 0; j < G_N_ELEMENTS(bases); j++) {
        for (size_t i = 0; i < G_N_ELEMENTS(writable); i++) {
            g_assert_cmphex(qtest_readl(qts, bases[j] + writable[i].offset),
                            ==, writable[i].reset);
        }
        g_assert_cmphex(qtest_readl(qts, bases[j] + 0x3c), ==, 0);
    }
    qtest_quit(qts);
}

typedef struct ADCStimulusServer {
    int listener;
    gint stop;
    gint requests;
    gint failure;
    uint64_t first_time;
    uint64_t second_time;
} ADCStimulusServer;

static bool adc_recv_all(int fd, uint8_t *buf, size_t size)
{
    while (size) {
        ssize_t n = recv(fd, buf, size, 0);

        if (n <= 0) {
            return false;
        }
        buf += n;
        size -= n;
    }
    return true;
}

static gpointer adc_stimulus_server(gpointer opaque)
{
    static const int32_t values[] = { -1, 0, 600000, 1200000 };
    ADCStimulusServer *server = opaque;

    while (!g_atomic_int_get(&server->stop)) {
        GPollFD pfd = { .fd = server->listener, .events = G_IO_IN };
        int fd;

        if (g_poll(&pfd, 1, 100) <= 0) {
            continue;
        }
        fd = qemu_accept(server->listener, NULL, NULL);
        g_assert_cmpint(fd, >=, 0);
        for (;;) {
            uint8_t request[16 + 64 * 8];
            uint8_t response[16 + 64 * 4];
            unsigned int count;

            if (!adc_recv_all(fd, request, 16)) {
                break;
            }
            g_assert_cmpmem(request, 4, "TADC", 4);
            g_assert_cmpuint(ldl_le_p(request + 4), ==, 1);
            count = ldl_le_p(request + 8);
            g_assert_cmpuint(count, >, 0);
            g_assert_cmpuint(count, <=, 64);
            g_assert_true(adc_recv_all(fd, request + 16, count * 8));
            if (!g_atomic_int_get(&server->requests) && count >= 2) {
                server->first_time = ldq_le_p(request + 16);
                server->second_time = ldq_le_p(request + 24);
            }
            for (unsigned int i = 1; i < count; i++) {
                g_assert_cmpuint(ldq_le_p(request + 16 + i * 8), >,
                                 ldq_le_p(request + 16 + (i - 1) * 8));
            }
            memcpy(response, "TADR", 4);
            memcpy(response + 4, request + 4, 12);
            for (unsigned int i = 0; i < count; i++) {
                stl_le_p(response + 16 + i * 4,
                         values[i % G_N_ELEMENTS(values)]);
            }
            if (g_atomic_int_get(&server->failure) == 2) {
                close(fd);
                fd = -1;
                break;
            }
            if (g_atomic_int_get(&server->failure) == 1) {
                response[0] = 'X';
            }
            g_atomic_int_inc(&server->requests);
            g_assert_cmpint(qemu_send_full(fd, response, 16 + count * 4),
                            ==, 16 + count * 4);
        }
        if (fd >= 0) {
            close(fd);
        }
    }
    return NULL;
}

static int tcp_loopback_socket(uint16_t *port)
{
    struct sockaddr_in addr = {
        .sin_family = AF_INET,
        .sin_addr.s_addr = htonl(INADDR_LOOPBACK),
    };
    socklen_t len = sizeof(addr);
    int fd = qemu_socket(AF_INET, SOCK_STREAM, 0);

    g_assert_cmpint(fd, >=, 0);
    g_assert_cmpint(bind(fd, (struct sockaddr *)&addr, sizeof(addr)), ==, 0);
    g_assert_cmpint(getsockname(fd, (struct sockaddr *)&addr, &len), ==, 0);
    *port = ntohs(addr.sin_port);
    return fd;
}

static void test_adc_stimulus_dma(bool tcp)
{
    g_autofree char *dir = NULL;
    g_autofree char *path = NULL;
    g_autofree char *args = NULL;
    ADCStimulusServer server = { 0 };
    GThread *thread;
    QTestState *qts;
    uint32_t cr = (3 << 20) | (6 << 8);

    if (tcp) {
        uint16_t port;

        server.listener = tcp_loopback_socket(&port);
        g_assert_cmpint(listen(server.listener, 1), ==, 0);
        path = g_strdup_printf("tcp:127.0.0.1:%u", port);
    } else {
        dir = g_dir_make_tmp("tasman-adc-XXXXXX", NULL);
        g_assert_nonnull(dir);
        path = g_build_filename(dir, "stimulus.sock", NULL);
        server.listener = unix_listen(path, &error_abort);
    }
    g_assert_cmpint(server.listener, >=, 0);
    thread = g_thread_new("adc-stimulus", adc_stimulus_server, &server);
    args = g_strdup_printf("-machine tasman_emu -serial null "
                           "-global tasman-adc.stimulus=%s", path);
    qts = qtest_init(args);
    {
        QDict *error = qtest_qmp_assert_failure_ref(
            qts, "{'execute':'migrate',"
                 "'arguments':{'uri':'tcp:127.0.0.1:1'}}");

        g_assert_nonnull(strstr(qdict_get_str(error, "desc"),
                                "external stimulus cannot be migrated"));
        qobject_unref(error);
    }

    qtest_writel(qts, ADC1 + 4, cr | 7);
    qtest_clock_step(qts, 100);
    g_assert_cmphex(qtest_readl(qts, ADC1 + 8), ==, 0x10000);
    g_assert_cmpint(g_atomic_int_get(&server.requests), >=, 1);
    g_assert_cmpuint(server.first_time, ==, 100);
    g_assert_cmpuint(server.second_time, ==, 200);
    qtest_clock_step(qts, 100);
    g_assert_cmphex(qtest_readl(qts, ADC1 + 8), ==, 0x10000);
    qtest_clock_step(qts, 100);
    g_assert_cmphex(qtest_readl(qts, ADC1 + 8), ==, 0x10800);
    qtest_clock_step(qts, 100);
    g_assert_cmphex(qtest_readl(qts, ADC1 + 8), ==, 0x10fff);
    g_assert_cmphex(qtest_readl(qts, ADC1 + 8), ==, 0);

    qtest_qmp_assert_success(qts, "{'execute':'system_reset'}");
    qtest_writel(qts, ADC1 + 0x2c, 2);
    qtest_writel(qts, ADC1 + 0x30, 16);
    qtest_writel(qts, ADC1 + 0x34, (1 << 16) | 4);
    qtest_writel(qts, ADC1 + 4, cr | (4 << 11) | 0xe7);
    qtest_clock_step(qts, 400);
    g_assert_cmphex(qtest_readl(qts, ADC1 + 0x3c), ==, 0x00100001);
    g_assert_cmphex(qtest_readb(qts, ECLIC_IP24) & 1, ==, 1);
    g_assert_cmphex(qtest_readl(qts, 0x20000100), ==, 0xc5000000);
    g_assert_cmphex(qtest_readl(qts, 0x20000108), ==, 0xc5000000);
    g_assert_cmphex(qtest_readl(qts, 0x20000140), ==, 0);
    g_assert_cmphex(qtest_readl(qts, 0x20000148), ==, 0x44ffe000);
    qtest_writel(qts, ADC1 + 0x3c, 1);
    g_assert_cmphex(qtest_readb(qts, ECLIC_IP24) & 1, ==, 0);
    qtest_clock_step(qts, 400);
    g_assert_cmphex(qtest_readl(qts, ADC1 + 0x3c), ==, 0x00110005);
    g_assert_cmphex(qtest_readl(qts, 0x20000110), ==, 0xc5000000);
    g_assert_cmphex(qtest_readl(qts, 0x20000158), ==, 0x44ffe000);
    qtest_writel(qts, ADC1 + 4, 0);
    {
        static const uint32_t rows[] = { 16, 17, 19, 22, 26 };

        qtest_qmp_assert_success(qts, "{'execute':'system_reset'}");
        qtest_writel(qts, ADC1 + 0x2c, G_N_ELEMENTS(rows));
        qtest_writel(qts, ADC1 + 0x30, rows[0]);
        qtest_writel(qts, ADC1 + 0x34, (1 << 16) | 4);
        qtest_writel(qts, ADC1 + 0x38, 2 | (3 << 10) | (4 << 20));
        qtest_writel(qts, ADC1 + 4, cr | (2 << 11) | 0xe7);
        for (size_t i = 0; i < G_N_ELEMENTS(rows); i++) {
            uint32_t status;

            qtest_clock_step(qts, 200);
            status = qtest_readl(qts, ADC1 + 0x3c);
            g_assert_cmphex(status >> 16, ==, rows[i]);
            g_assert_cmphex(status & 7, ==,
                            i == G_N_ELEMENTS(rows) - 1 ? 5 : 1);
            qtest_writel(qts, ADC1 + 0x3c, 1);
        }
        qtest_writel(qts, ADC1 + 4, 0);
    }
    for (int odd = 0; odd <= 1; odd++) {
        qtest_qmp_assert_success(qts, "{'execute':'system_reset'}");
        qtest_writel(qts, ADC1 + 0x2c, 1);
        qtest_writel(qts, ADC1 + 0x30, 16);
        qtest_writel(qts, ADC1 + 0x34, 4);
        qtest_writel(qts, ADC1 + 4,
                     cr | ((odd ? 3 : 4) << 11) | 0xe7 | (odd ? 0 : 8));
        qtest_clock_step(qts, odd ? 300 : 400);
        g_assert_cmphex(qtest_readl(qts, ADC1 + 0x3c) & 3, ==, 2);
        g_assert_cmphex(qtest_readb(qts, ECLIC_IP24) & 1, ==, 1);
        qtest_writel(qts, ADC1 + 4, 0);
    }
    for (int failure = 1; failure <= 2; failure++) {
        QDict *response;

        qtest_qmp_assert_success(qts, "{'execute':'system_reset'}");
        g_atomic_int_set(&server.failure, failure);
        qtest_writel(qts, ADC1 + 4, cr | 7);
        qtest_clock_step(qts, 100);
        response = qtest_qmp(qts, "{'execute':'query-status'}");
        g_assert_cmpstr(qdict_get_str(qdict_get_qdict(response, "return"),
                                     "status"), ==, "io-error");
        qobject_unref(response);
        g_assert_cmphex(qtest_readl(qts, ADC1 + 8), ==, 0);
        g_atomic_int_set(&server.failure, 0);
        qtest_qmp_assert_success(qts, "{'execute':'system_reset'}");
        qtest_qmp_assert_success(qts, "{'execute':'cont'}");
        qtest_writel(qts, ADC1 + 4, cr | 7);
        qtest_clock_step(qts, 100);
        g_assert_cmphex(qtest_readl(qts, ADC1 + 8), ==, 0x10000);
        qtest_writel(qts, ADC1 + 4, 0);
    }
    qtest_quit(qts);

    g_free(args);
    args = g_strdup_printf("-machine tasman_emu -serial null "
                           "-global tasman-adc.stimulus=%s "
                           "-global tasman-adc.clock-hz=20000000 "
                           "-global tasman-adc.vref-uv=600000", path);
    qts = qtest_init(args);
    qtest_writel(qts, ADC1 + 4, cr | 7);
    qtest_clock_step(qts, 199);
    g_assert_cmphex(qtest_readl(qts, ADC1 + 8), ==, 0);
    qtest_clock_step(qts, 1);
    g_assert_cmphex(qtest_readl(qts, ADC1 + 8), ==, 0x10000);
    qtest_clock_step(qts, 200);
    g_assert_cmphex(qtest_readl(qts, ADC1 + 8), ==, 0x10000);
    qtest_clock_step(qts, 200);
    g_assert_cmphex(qtest_readl(qts, ADC1 + 8), ==, 0x10fff);
    qtest_clock_step(qts, 200);
    g_assert_cmphex(qtest_readl(qts, ADC1 + 8), ==, 0x10fff);
    qtest_quit(qts);

    g_atomic_int_set(&server.stop, 1);
    g_thread_join(thread);
    g_assert_cmpint(g_atomic_int_get(&server.requests), >=, 3);
    close(server.listener);
    if (!tcp) {
        g_assert_cmpint(unlink(path), ==, 0);
        g_assert_cmpint(rmdir(dir), ==, 0);
    }
}

static void test_adc_stimulus_unix(void)
{
    test_adc_stimulus_dma(false);
}

static void test_adc_stimulus_tcp(void)
{
    test_adc_stimulus_dma(true);
}

static void test_adc_stimulus_tcp_unavailable(void)
{
    uint16_t port;
    int fd = tcp_loopback_socket(&port);
    g_autofree char *args = g_strdup_printf(
        "-machine tasman_emu -serial null "
        "-global tasman-adc.stimulus=tcp:127.0.0.1:%u", port);
    QTestState *qts = qtest_init(args);
    QDict *response;

    qtest_writel(qts, ADC1 + 4, (3 << 20) | (6 << 8) | 7);
    qtest_clock_step(qts, 100);
    response = qtest_qmp(qts, "{'execute':'query-status'}");
    g_assert_cmpstr(qdict_get_str(qdict_get_qdict(response, "return"),
                                 "status"), ==, "io-error");
    qobject_unref(response);
    g_assert_cmphex(qtest_readl(qts, ADC1 + 8), ==, 0);
    qtest_quit(qts);
    close(fd);
}

#define RFPLL_MAX_CAPTURE 128

typedef struct RFPLLCapture {
    int listener;
    gint stop;
    gint error;
    unsigned int count;
    uint64_t time[RFPLL_MAX_CAPTURE];
    int64_t divider[RFPLL_MAX_CAPTURE];
} RFPLLCapture;

static gpointer rfpll_model_server(gpointer opaque)
{
    RFPLLCapture *cap = opaque;
    uint32_t expected_seq = 0;

    while (!g_atomic_int_get(&cap->stop)) {
        GPollFD pfd = { .fd = cap->listener, .events = G_IO_IN };
        int fd;

        if (g_poll(&pfd, 1, 100) <= 0) {
            continue;
        }
        fd = qemu_accept(cap->listener, NULL, NULL);
        if (fd < 0) {
            continue;
        }
        while (!g_atomic_int_get(&cap->stop)) {
            uint8_t header[16];
            uint8_t body[64 * 16];
            uint8_t ack[16];
            uint32_t count, sequence;

            pfd.fd = fd;
            pfd.events = G_IO_IN;
            if (g_poll(&pfd, 1, 100) <= 0) {
                continue;
            }
            if (!adc_recv_all(fd, header, sizeof(header))) {
                break;
            }
            if (memcmp(header, "TRFP", 4) ||
                ldl_le_p(header + 4) != 1) {
                g_atomic_int_set(&cap->error, 1);
                break;
            }
            count = ldl_le_p(header + 8);
            sequence = ldl_le_p(header + 12);
            if (!count || count > 64 || sequence != expected_seq ||
                !adc_recv_all(fd, body, count * 16)) {
                g_atomic_int_set(&cap->error, 1);
                break;
            }
            for (unsigned int i = 0; i < count; i++) {
                if (cap->count == RFPLL_MAX_CAPTURE) {
                    g_atomic_int_set(&cap->error, 1);
                    break;
                }
                cap->time[cap->count] = ldq_le_p(body + i * 16);
                cap->divider[cap->count] =
                    (int64_t)ldq_le_p(body + i * 16 + 8);
                cap->count++;
            }
            expected_seq++;
            memcpy(ack, "TRFA", 4);
            stl_le_p(ack + 4, 1);
            stl_le_p(ack + 8, count);
            stl_le_p(ack + 12, sequence);
            if (qemu_send_full(fd, ack, sizeof(ack)) != sizeof(ack)) {
                g_atomic_int_set(&cap->error, 1);
                break;
            }
        }
        close(fd);
    }
    return NULL;
}

static void test_rfpll_registers(void)
{
    QTestState *qts = qtest_init("-machine tasman_emu -serial null");

    for (unsigned int offset = 0x04; offset <= 0x38; offset += 4) {
        g_assert_cmphex(qtest_readl(qts, RFPLL + offset), ==, 0);
    }
    g_assert_cmphex(qtest_readl(qts, RFPLL), ==, 0);
    g_assert_cmphex(qtest_readl(qts, RFPLL + 0x70), ==, 0);

    qtest_writel(qts, RFPLL + 0x0c, 0xffffffff);
    qtest_writel(qts, RFPLL + 0x08, 0xffffffff);
    qtest_writel(qts, RFPLL + 0x20, 0xffffffff);
    qtest_writel(qts, RFPLL + 0x24, 0xffffffff);
    g_assert_cmphex(qtest_readl(qts, RFPLL + 0x0c), ==, 0xffffffff);
    g_assert_cmphex(qtest_readl(qts, RFPLL + 0x08), ==, 0xffffffff);
    g_assert_cmphex(qtest_readl(qts, RFPLL + 0x20), ==, 0xffffffff);
    g_assert_cmphex(qtest_readl(qts, RFPLL + 0x24), ==, 0xffffffff);

    /* RAMP_STATUS[4:0] is read-only and reads as zero. */
    qtest_writel(qts, RFPLL + 0x10, 0xffffffff);
    g_assert_cmphex(qtest_readl(qts, RFPLL + 0x10), ==, 0xffff07ff);

    /* Reserved offsets ignore writes. */
    qtest_writel(qts, RFPLL, 0xffffffff);
    qtest_writel(qts, RFPLL + 0x1c, 0xffffffff);
    qtest_writel(qts, RFPLL + 0x3c, 0xffffffff);
    qtest_writel(qts, RFPLL + 0x70, 0xffffffff);
    g_assert_cmphex(qtest_readl(qts, RFPLL), ==, 0);
    g_assert_cmphex(qtest_readl(qts, RFPLL + 0x1c), ==, 0);
    g_assert_cmphex(qtest_readl(qts, RFPLL + 0x3c), ==, 0);
    g_assert_cmphex(qtest_readl(qts, RFPLL + 0x70), ==, 0);

    /* Enabling the PLL without a model must not create a timer stall. */
    qtest_writel(qts, RFPLL + 0x04, 0x000c0880);
    qtest_clock_step(qts, 10000);
    g_assert_cmphex(qtest_readl(qts, RFPLL + 0x04), ==, 0x000c0880);

    qtest_qmp_assert_success(qts, "{'execute':'system_reset'}");
    g_assert_cmphex(qtest_readl(qts, RFPLL + 0x04), ==, 0);
    qtest_quit(qts);
}

static void test_rfpll_stream(void)
{
    RFPLLCapture cap = { 0 };
    const int64_t base_q25 = ((int64_t)600 << 25) + 0x100000;
    const int64_t deviation = 327680; /* 100 MHz / 256 steps / 40 MHz */
    g_autofree char *args = NULL;
    GThread *thread;
    QTestState *qts;
    uint16_t port;

    cap.listener = tcp_loopback_socket(&port);
    g_assert_cmpint(listen(cap.listener, 1), ==, 0);
    thread = g_thread_new("rfpll-model", rfpll_model_server, &cap);
    args = g_strdup_printf("-machine tasman_emu -serial null "
                           "-global tasman-rfpll.model=tcp:127.0.0.1:%u "
                           "-global tasman-rfpll.batch-size=16", port);
    qts = qtest_init(args);
    {
        QDict *error = qtest_qmp_assert_failure_ref(
            qts, "{'execute':'migrate',"
                 "'arguments':{'uri':'tcp:127.0.0.1:1'}}");

        g_assert_nonnull(strstr(qdict_get_str(error, "desc"),
                                "external frequency model cannot be migrated"));
        qobject_unref(error);
    }

    /* 24.03125 GHz: INT_VALUE=600, FRAC_VALUE=1/32, sawtooth of 16 steps. */
    qtest_writel(qts, RFPLL + 0x0c, 600);
    qtest_writel(qts, RFPLL + 0x08, 0x100000);
    qtest_writel(qts, RFPLL + 0x20, deviation);
    qtest_writel(qts, RFPLL + 0x24, 16);
    qtest_writel(qts, RFPLL + 0x10, 0); /* RAMP_MODE=sawtooth */
    qtest_writel(qts, RFPLL + 0x04, 0x000c0880);
    g_assert_cmphex(qtest_readl(qts, RFPLL + 0x04), ==, 0x000c0880);
    g_assert_cmphex(qtest_readl(qts, RFPLL + 0x08), ==, 0x100000);

    /* Three 16-sample batches: 48 samples spanning 25 ns to 1200 ns. */
    qtest_clock_step(qts, 413);
    qtest_clock_step(qts, 400);
    qtest_clock_step(qts, 400);

    qtest_writel(qts, RFPLL + 0x04, 0);
    qtest_clock_step(qts, 1000);
    g_atomic_int_set(&cap.stop, 1);
    g_thread_join(thread);
    close(cap.listener);

    g_assert_cmpint(g_atomic_int_get(&cap.error), ==, 0);
    g_assert_cmpuint(cap.count, >=, 48);
    for (unsigned int i = 0; i < 48; i++) {
        g_assert_cmpuint(cap.time[i], ==, cap.time[0] + (uint64_t)i * 25);
        g_assert_cmpint(cap.divider[i], ==,
                        base_q25 + (int64_t)(i % 16) * deviation);
    }
    qtest_quit(qts);
}

static void test_cpu_extensions(void)
{
    static const char * const extensions[] = {
        "_zicsr", "_zicntr", "_zifencei", "_zca", "_zcb", "_zcmp",
        "_zcmt", "_zba", "_zbb", "_zbc", "_zbs", "_zicond", "_smepmp",
        "_xnice",
    };
    QTestState *qts;
    QDict *response;
    QListEntry *entry;
    const char *isa;
    bool serial_stdio = false;

    if (!qtest_has_accel("tcg")) {
        g_test_skip("TCG is unavailable");
        return;
    }
    qts = qtest_init("-machine tasman_emu -accel tcg -S");
    response = qtest_qmp(qts, "{'execute':'qom-get', 'arguments':"
                         "{'path':'/machine/harts/harts[0]', 'property':'ext'}}");
    isa = qdict_get_str(response, "return");
    g_assert_true(g_str_has_prefix(isa, "rv32ima"));
    for (size_t i = 0; i < G_N_ELEMENTS(extensions); i++) {
        g_assert_nonnull(strstr(isa, extensions[i]));
    }
    qobject_unref(response);
    response = qtest_qmp(qts, "{'execute':'query-chardev'}");
    QLIST_FOREACH_ENTRY(qdict_get_qlist(response, "return"), entry) {
        QDict *chardev = qobject_to(QDict, entry->value);

        if (!strcmp(qdict_get_str(chardev, "label"), "serial0")) {
            serial_stdio = !strcmp(qdict_get_str(chardev, "filename"), "stdio");
        }
    }
    g_assert_true(serial_stdio);
    qobject_unref(response);
    qtest_quit(qts);
}

int main(int argc, char **argv)
{
    g_test_init(&argc, &argv, NULL);
    qtest_add_func("/tasman/memory-uart", test_memory_and_uart);
    qtest_add_func("/tasman/flash-size", test_flash_size);
    qtest_add_func("/tasman/sysc-registers", test_sysc_registers);
    qtest_add_func("/tasman/adc-registers", test_adc_registers);
    qtest_add_func("/tasman/adc-stimulus-dma", test_adc_stimulus_unix);
    qtest_add_func("/tasman/adc-stimulus-tcp", test_adc_stimulus_tcp);
    qtest_add_func("/tasman/adc-stimulus-tcp-unavailable",
                   test_adc_stimulus_tcp_unavailable);
    qtest_add_func("/tasman/rfpll-registers", test_rfpll_registers);
    qtest_add_func("/tasman/rfpll-stream", test_rfpll_stream);
    qtest_add_func("/tasman/cpu-extensions", test_cpu_extensions);
    qtest_add_func("/tasman/rae-scalar", test_rae_scalar);
    qtest_add_func("/tasman/rae-fft", test_rae_fft);
    qtest_add_func("/tasman/rae-fft-delay", test_rae_fft_delay);
    qtest_add_func("/tasman/rae-fft-irq", test_rae_fft_irq);
    qtest_add_func("/tasman/mcycle-frequency", test_mcycle_frequency);
    return g_test_run();
}
