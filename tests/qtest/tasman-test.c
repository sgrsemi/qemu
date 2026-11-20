/*
 * Tasman board and UART smoke tests.
 *
 * SPDX-License-Identifier: GPL-2.0-or-later
 */

#include "qemu/osdep.h"
#include "libqtest.h"
#include "qapi/qmp/qdict.h"
#include "qapi/qmp/qlist.h"
#include "qapi/qmp/qobject.h"

#define UART 0x40002000
#define ECLIC_IP19 (0x18021000 + 19 * 4)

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

static void test_cpu_extensions(void)
{
    static const char * const extensions[] = {
        "_zicsr", "_zicntr", "_zifencei", "_zca", "_zcb", "_zcmp",
        "_zcmt", "_zba", "_zbb", "_zbc", "_zbs", "_zicond", "_smepmp",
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
    qtest_add_func("/tasman/cpu-extensions", test_cpu_extensions);
    return g_test_run();
}
