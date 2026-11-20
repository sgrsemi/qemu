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
#include "migration/vmstate.h"
#include "target/riscv/cpu.h"
#include "chardev/char-fe.h"
#include "sysemu/sysemu.h"
#include "elf.h"

#define TYPE_TASMAN_CPU RISCV_CPU_TYPE_NAME("nuclei-tasman")
#define TYPE_TASMAN_UART "tasman-uart"
#define TYPE_TASMAN_MACHINE MACHINE_TYPE_NAME("tasman_emu")

#define TASMAN_BOOTROM_BASE 0x00000000
#define TASMAN_BOOTROM_SIZE 0x4000
#define TASMAN_FLASH_BASE   0x08000000
#define TASMAN_FLASH_SIZE   0x8000
#define TASMAN_SRAM_BASE    0x20000000
#define TASMAN_SRAM_SIZE    0x40000
#define TASMAN_DLM_BASE     0x90000000
#define TASMAN_DLM_SIZE     0x2000
#define TASMAN_IREGION_BASE 0x18000000
#define TASMAN_ECLIC_BASE   0x18020000
#define TASMAN_TIMER_BASE   0x18030000
#define TASMAN_UART_BASE    0x40002000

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

static void tasman_cpu_init(Object *obj)
{
    RISCVCPU *cpu = RISCV_CPU(obj);

    riscv_cpu_set_misa_ext(&cpu->env, RVI | RVM | RVA | RVU);
    cpu->cfg.tasman_rae = true;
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
    DeviceState *eclic, *uart;
    uint64_t entry;
    ssize_t loaded;
    const char *image = machine->kernel_filename;
    static const struct {
        const char *name;
        hwaddr base;
    } stubs[] = {
        { "tasman.sysc",  0x40000000 },
        { "tasman.fmc",   0x40001000 },
        { "tasman.spi",   0x40003000 },
        { "tasman.wdt",   0x40004000 },
        { "tasman.rfpll", 0x40005000 },
        { "tasman.uartx0", 0x4000e000 },
        { "tasman.adc1",  0x43000000 },
        { "tasman.adc2",  0x43001000 },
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

    uart = qdev_new(TYPE_TASMAN_UART);
    qdev_prop_set_chr(uart, "chardev", serial_hd(0));
    sysbus_realize_and_unref(SYS_BUS_DEVICE(uart), &error_fatal);
    sysbus_mmio_map(SYS_BUS_DEVICE(uart), 0, TASMAN_UART_BASE);
    sysbus_connect_irq(SYS_BUS_DEVICE(uart), 0,
                       nuclei_eclic_get_irq(eclic, 19, 0));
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
        .name = TYPE_TASMAN_UART,
        .parent = TYPE_SYS_BUS_DEVICE,
        .instance_size = sizeof(TasmanUART),
        .instance_init = tasman_uart_init,
        .class_init = tasman_uart_class_init,
    }, {
        .name = TYPE_TASMAN_MACHINE,
        .parent = TYPE_MACHINE,
        .instance_size = sizeof(TasmanMachineState),
        .class_init = tasman_machine_class_init,
    },
};

DEFINE_TYPES(tasman_types)
