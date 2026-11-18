#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Check the CI113 PCIe freeze path against mocked link and power hooks."""
from pathlib import Path
import os
import subprocess
import sys
import tempfile


def function(text, signature):
    start = text.index(signature)
    opening = text.index('{', start)
    depth = 1
    end = opening + 1
    while depth:
        depth += (text[end] == '{') - (text[end] == '}')
        end += 1
    return text[start:end]


def check(source):
    common = (source / 'drivers/pci/controller/pci-host-common.c').read_text()
    dwc = (source / 'drivers/pci/controller/dwc/pcie-designware-host.c').read_text()
    qcom = (source / 'drivers/pci/controller/dwc/pcie-qcom.c').read_text()
    functions = [
        function(common, 'static int __pci_host_common_d3cold_possible('),
        function(common, 'bool pci_host_common_d3cold_possible('),
    ]
    if 'static int dw_pcie_suspend_noirq_common(' in dwc:
        functions.append(function(dwc, 'static int dw_pcie_suspend_noirq_common('))
    functions.append(function(dwc, 'int dw_pcie_suspend_noirq('))
    if 'int dw_pcie_freeze_noirq(' in dwc:
        functions.append(function(dwc, 'int dw_pcie_freeze_noirq('))
    functions.extend([
        function(qcom, 'static int qcom_pcie_suspend('),
        function(qcom, 'static int qcom_pcie_suspend_noirq('),
        function(qcom, 'static int qcom_pcie_freeze_noirq('),
    ])
    prefix = r'''
#include <assert.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <errno.h>
typedef uint32_t u32;
enum { PCI_D0, PCI_D3hot, PCI_D3cold };
#define PCI_HOST_D3COLD_ALLOWED 1
#define PCI_HOST_PME_D3COLD_CAPABLE 2
#define DW_PCIE_LTSSM_L2_IDLE 0x15
#define DW_PCIE_LTSSM_DETECT_WAIT 1
#define PCIE_PME_TO_L2_TIMEOUT_US 10000
struct device { void *driver; bool wake; };
struct pci_dev { struct device dev; bool enabled, pme; int current_state; };
struct pci_bus { struct pci_dev *devices; unsigned count; };
struct pci_host_bridge { struct pci_bus *bus; };
struct dw_pcie_rp;
struct ops { void (*pme_turn_off)(struct dw_pcie_rp *);
             void (*deinit)(struct dw_pcie_rp *); };
struct dw_pcie_rp { struct pci_host_bridge *bridge; struct ops *ops;
                    bool skip_l23_ready, skip_pwrctrl_off; };
struct dw_pcie { struct dw_pcie_rp pp; struct device *dev;
                 bool suspended, link; };
static bool deinit_retained_power;
static int visits, stopped, deinitialized, pme_calls, pme_error;
static bool pci_is_enabled(struct pci_dev *p) { return p->enabled; }
static bool device_may_wakeup(struct device *d) { return d->wake; }
static bool pci_pme_capable(struct pci_dev *p, int state)
{ assert(state == PCI_D3cold); return p->pme; }
static void pci_walk_bus(struct pci_bus *b,
                         int (*visit)(struct pci_dev *, void *), void *v)
{ for (unsigned i=0; i<b->count; i++) { visits++; if (visit(b->devices+i,v)) break; } }
static bool dw_pcie_link_up(struct dw_pcie *p) { return p->link; }
static int dw_pcie_pme_turn_off(struct dw_pcie *p)
{ (void)p; pme_calls++; return pme_error; }
static u32 dw_pcie_get_ltssm(struct dw_pcie *p)
{ (void)p; return DW_PCIE_LTSSM_L2_IDLE; }
static void dw_pcie_stop_link(struct dw_pcie *p) { (void)p; stopped++; }
static void deinit(struct dw_pcie_rp *p)
{
    deinit_retained_power = p->skip_pwrctrl_off;
    deinitialized++;
}
struct qcom_pcie {
    struct dw_pcie *pci;
    void *icc_mem;
    void *icc_cpu;
    bool use_pm_opp;
};
static void *dev_get_drvdata(struct device *dev) { return dev->driver; }
static int icc_disable(void *path) { (void)path; return 0; }
static int icc_set_bw(void *path, int avg, int peak)
{
    (void)path;
    (void)avg;
    (void)peak;
    return 0;
}
static void dev_pm_opp_set_opp(struct device *dev, void *opp)
{
    (void)dev;
    (void)opp;
}
static int pm_suspend_target_state;
#define PM_SUSPEND_MEM 3
#define kBps_to_icc(rate) (rate)
#define dev_err(...) ((void)0)
#define mdelay(t) ((void)(t))
#define udelay(t) ((void)(t))
#define dev_warn(...) ((void)0)
#define read_poll_timeout(op,val,condition,...) ((val=op(pci)), (condition) ? 0 : -ETIMEDOUT)
'''
    main = r'''
int main(void)
{
    /* A D0 endpoint must not hide a later wake-capable endpoint. */
    struct pci_dev devices[] = {
      {{(void*)1, false}, true, false, PCI_D0},
      {{(void*)1, true}, true, true, PCI_D3hot},
    };
    struct pci_bus bus = {devices, 2};
    struct pci_host_bridge bridge = {&bus};
    bool pme = false;
    assert(!pci_host_common_d3cold_possible(&bridge, &pme));
    assert(pme && visits == 2);
    struct ops ops = {.deinit=deinit};
    struct dw_pcie pci = {.pp={.bridge=&bridge, .ops=&ops}, .link=true};
    /* Ordinary suspend must keep a D0 endpoint's controller running. */
    assert(!dw_pcie_suspend_noirq(&pci, false));
    assert(!pci.suspended && !stopped && !deinitialized && !pme_calls);
    /* Other forced L2 entry keeps its existing auxiliary-power policy. */
    assert(!dw_pcie_suspend_noirq(&pci, true));
    assert(pci.suspended && stopped==1 && deinitialized==1 && pme_calls==1);
    assert(pci.pp.skip_pwrctrl_off);
    /* A failed link shutdown must not be recorded as a suspended controller. */
    pci.suspended=false; stopped=deinitialized=0; pme_error=-EIO;
    assert(dw_pcie_suspend_noirq(&pci, true)==-EIO);
    assert(!pci.suspended && !stopped && !deinitialized);
    /* A sleeping, non-wake endpoint permits the existing suspend path. */
    pme_error=0; devices[0].current_state=PCI_D3hot; devices[1].dev.wake=false;
    assert(!dw_pcie_suspend_noirq(&pci, false));
    assert(pci.suspended && !pci.pp.skip_pwrctrl_off);
    /* A wake-enabled endpoint without D3cold PME still vetoes normal suspend. */
    devices[1].dev.wake=true; devices[1].pme=false; pme=false;
    assert(!pci_host_common_d3cold_possible(&bridge, &pme) && !pme);

    struct dw_pcie wifi = {.pp={.bridge=&bridge, .ops=&ops}, .link=true};
    struct qcom_pcie host = {.pci=&wifi};
    struct device host_dev = {.driver=&host};
    devices[1].pme = true;
    stopped = deinitialized = pme_calls = 0;

    /* Normal Qualcomm suspend/poweroff honours D3cold wake. */
    assert(!qcom_pcie_suspend_noirq(&host_dev));
    assert(wifi.suspended && stopped == 1 && deinitialized == 1);
    assert(wifi.pp.skip_pwrctrl_off && deinit_retained_power);

    /* Reproduce CI113's wake-enabled root port and wake-disabled Wi-Fi. */
    devices[0].dev.wake = true;
    devices[0].pme = true;
    devices[1].dev.wake = false;
    devices[0].current_state = devices[1].current_state = PCI_D0;
    assert(!pci_host_common_d3cold_possible(&bridge, &pme) && pme);
    wifi.suspended = false;
    assert(!qcom_pcie_freeze_noirq(&host_dev));
    assert(wifi.suspended && stopped == 2 && deinitialized == 2 && pme_calls == 2);
    assert(!wifi.pp.skip_pwrctrl_off && !deinit_retained_power);

    /* Freeze must clear stale retention even if the link is already down. */
    wifi.suspended = false;
    wifi.link = false;
    wifi.pp.skip_pwrctrl_off = true;
    assert(!qcom_pcie_freeze_noirq(&host_dev));
    assert(wifi.suspended && stopped == 3 && deinitialized == 3 && pme_calls == 2);
    assert(!wifi.pp.skip_pwrctrl_off && !deinit_retained_power);
    return 0;
}
'''
    with tempfile.TemporaryDirectory(prefix='pci-hibernation-') as directory:
        directory = Path(directory)
        source_file = directory / 'check.c'
        source_file.write_text(prefix + '\n'.join(functions) + main)
        binary = directory / 'check'
        subprocess.run([os.environ.get('HOSTCC', 'cc'), '-std=c11', '-Wall',
                        '-Wextra', '-Werror', str(source_file), '-o', str(binary)],
                       check=True)
        subprocess.run([str(binary)], check=True)
    print('PCI hibernation power/wakeup checks passed')


if __name__ == '__main__':
    check(Path(sys.argv[1]))
