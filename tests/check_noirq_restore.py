#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Exercise real genpd dispatch and RPMh restore with mocked device state."""
from pathlib import Path
import os
import subprocess
import sys
import tempfile


def block(text, signature):
    start = text.index(signature)
    end = text.index("\n}", start)
    return text[start : end + len("\n}")]


def check(source):
    core = (source / "drivers/pmdomain/core.c").read_text()
    generic = (source / "drivers/base/power/generic_ops.c").read_text()
    rpmh = (source / "drivers/soc/qcom/rpmh-rsc.c").read_text()
    has_rpmh_restore = "static int rpmh_rsc_restore_noirq(" in rpmh

    prefix = r"""
#include <assert.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <errno.h>

struct device;
struct dev_pm_ops {
    int (*resume_noirq)(struct device *);
    int (*thaw_noirq)(struct device *);
    int (*restore_noirq)(struct device *);
};
struct device_driver {
    const struct dev_pm_ops *pm;
};
struct generic_pm_domain {
    bool locked;
    bool powered;
    bool active_wakeup;
    int suspended_count;
    struct {
        int (*stop)(struct device *);
        int (*start)(struct device *);
    } dev_ops;
};
struct device {
    struct generic_pm_domain *domain;
    struct device_driver *driver;
    void *driver_data;
    bool awake;
    bool oob;
    bool runtime_suspended;
};

#define dev_dbg(...) ((void)0)
#define IS_ERR(p) ((p) == NULL)

static struct generic_pm_domain *dev_to_genpd(struct device *dev) { return dev->domain; }
static bool device_awake_path(struct device *dev) { return dev->awake; }
static bool device_out_band_wakeup(struct device *dev) { return dev->oob; }
static bool pm_runtime_status_suspended(struct device *dev) { return dev->runtime_suspended; }
static bool genpd_is_active_wakeup(struct generic_pm_domain *domain) { return domain->active_wakeup; }

static void genpd_lock(struct generic_pm_domain *domain)
{
    assert(!domain->locked);
    domain->locked = true;
}

static void genpd_unlock(struct generic_pm_domain *domain)
{
    assert(domain->locked);
    domain->locked = false;
}

static void genpd_sync_power_on(struct generic_pm_domain *domain, bool locked, int depth)
{
    assert(locked && domain->locked && depth == 0);
    domain->powered = true;
}

static int genpd_start_dev(struct generic_pm_domain *domain, struct device *dev)
{
    assert(domain->powered && !domain->locked);
    return domain->dev_ops.start(dev);
}

#ifdef HAS_RPMH_RESTORE
#define __iomem
typedef uint32_t u32;
enum { ACTIVE_TCS, RSC_DRV_IRQ_ENABLE = 0 };
struct rsc_drv {
    struct { u32 mask; } tcs[1];
    void *tcs_base;
    const u32 *regs;
    bool lock;
};
static bool irq_lock;
static int reads, writes;

static void *dev_get_drvdata(struct device *dev) { return dev->driver_data; }

static unsigned long acquire_irq_lock(bool *lock)
{
    assert(!*lock && !irq_lock);
    *lock = irq_lock = true;
    return 1;
}

static void release_irq_lock(bool *lock, unsigned long flags)
{
    assert(*lock && irq_lock && flags == 1);
    *lock = irq_lock = false;
}

#define spin_lock_irqsave(lock, flags) ((flags) = acquire_irq_lock(lock))
#define spin_unlock_irqrestore(lock, flags) release_irq_lock(lock, flags)

static u32 readl_relaxed(void *reg)
{
    assert(irq_lock);
    reads++;
    return *(u32 *)reg;
}

static void writel_relaxed(u32 val, void *reg)
{
    assert(irq_lock);
    writes++;
    *(u32 *)reg = val;
}
#endif
"""
    macro = generic[generic.index("#define CALL_PM_OP(") : generic.index("#ifdef CONFIG_PM\n")]
    functions = [
        block(generic, f"int pm_generic_{phase}_noirq(")
        for phase in ("resume", "thaw", "restore")
    ]
    functions.extend(
        block(core, f"static int genpd_{name}(")
        for name in ("finish_resume", "resume_noirq", "thaw_noirq", "restore_noirq")
    )
    if has_rpmh_restore:
        functions.extend((
            block(rpmh, "static int rpmh_rsc_restore_noirq("),
            block(rpmh, "static const struct dev_pm_ops rpmh_rsc_pm_ops =") + ";",
        ))

    main = r"""
static int resume(struct device *dev) { assert(!dev->domain->locked); return 10; }
static int thaw(struct device *dev) { assert(!dev->domain->locked); return 11; }
static int restore(struct device *dev) { assert(!dev->domain->locked); return 12; }
static int start_error(struct device *dev) { assert(dev->domain->powered); return -EIO; }

static void test_dispatch(void)
{
    static const struct dev_pm_ops pm = {
        .resume_noirq = resume,
        .thaw_noirq = thaw,
        .restore_noirq = restore,
    };
    struct device_driver driver = { .pm = &pm };
    struct generic_pm_domain domain = { .suspended_count = 1 };
    struct device dev = { .driver = &driver, .domain = &domain };

    assert(genpd_resume_noirq(&dev) == 10);
    assert(domain.powered && domain.suspended_count == 0);

    domain.powered = false;
    domain.suspended_count = 1;
    assert(genpd_restore_noirq(&dev) == 12);
    assert(domain.powered && domain.suspended_count == 0);

    domain.powered = false;
    domain.suspended_count = 1;
    assert(genpd_thaw_noirq(&dev) == 11);
    assert(domain.powered && domain.suspended_count == 0);

    domain.powered = false;
    domain.suspended_count = 1;
    domain.active_wakeup = dev.awake = true;
    assert(genpd_restore_noirq(&dev) == 12);
    assert(!domain.powered && domain.suspended_count == 1);

    dev.oob = true;
    domain.dev_ops.stop = start_error;
    domain.dev_ops.start = start_error;
    assert(genpd_restore_noirq(&dev) == -EIO);
    assert(domain.powered && domain.suspended_count == 0);
}

#ifdef HAS_RPMH_RESTORE
static void test_rpmh(void)
{
    static const u32 offsets[] = { 0 };
    u32 enable = 0x102;
    struct rsc_drv rsc = { .tcs = {{ .mask = 7 }}, .tcs_base = &enable, .regs = offsets };
    struct device_driver driver = { .pm = &rpmh_rsc_pm_ops };
    struct generic_pm_domain domain = { .suspended_count = 1 };
    struct device dev = { .driver = &driver, .domain = &domain, .driver_data = &rsc };

    assert(!genpd_restore_noirq(&dev));
    assert(domain.powered && enable == 0x107);
    assert(reads == 1 && writes == 1 && !irq_lock && !rsc.lock);

    domain.suspended_count = 1;
    assert(!genpd_restore_noirq(&dev));
    assert(reads == 2 && writes == 1);

    rsc.tcs[ACTIVE_TCS].mask = 0;
    domain.suspended_count = 1;
    assert(!genpd_restore_noirq(&dev));
    assert(reads == 2 && writes == 1);

    rsc.tcs[ACTIVE_TCS].mask = 7;
    enable = 0x100;
    domain.suspended_count = 1;
    assert(!genpd_resume_noirq(&dev));
    domain.suspended_count = 1;
    assert(!genpd_thaw_noirq(&dev));
    assert(enable == 0x100 && reads == 2 && writes == 1);
}
#endif

int main(void)
{
    test_dispatch();
#ifdef HAS_RPMH_RESTORE
    test_rpmh();
#endif
    return 0;
}
"""
    with tempfile.TemporaryDirectory(prefix="noirq-restore-") as temp:
        source_file = Path(temp) / "check.c"
        binary = source_file.with_suffix("")
        source_file.write_text(prefix + macro + "\n".join(functions) + main)
        flags = ["-DHAS_RPMH_RESTORE"] if has_rpmh_restore else []
        subprocess.run(
            [os.environ.get("HOSTCC", "cc"), "-std=gnu11", "-Wall", "-Wextra",
             "-Werror", *flags, str(source_file), "-o", str(binary)],
            check=True,
        )
        subprocess.run([str(binary)], check=True)
    print("genpd phase dispatch and RPMh IRQ restore checks passed")


if __name__ == "__main__":
    check(Path(sys.argv[1]))
