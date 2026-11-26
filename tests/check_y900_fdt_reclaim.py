#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Exercise the real y900_acm_merge_fdt() implementation against libfdt."""
from pathlib import Path
import os
import subprocess
import sys
import tempfile


HARNESS = r'''
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#define __init
#include "libfdt.h"
#include "y900_acm_fdt.h"

static void add_u64_pair(void *fdt, const char *prop, uint64_t a, uint64_t b)
{
    fdt64_t vals[2] = { cpu_to_fdt64(a), cpu_to_fdt64(b) };
    assert(fdt_property(fdt, prop, vals, sizeof(vals)) == 0);
}

static void add_u64(void *fdt, const char *prop, uint64_t a)
{
    fdt64_t val = cpu_to_fdt64(a);
    assert(fdt_property(fdt, prop, &val, sizeof(val)) == 0);
}

static void build_board_fdt(void *buf, int cap)
{
    assert(fdt_create(buf, cap) == 0);
    assert(fdt_finish_reservemap(buf) == 0);
    assert(fdt_begin_node(buf, "") == 0);
    assert(fdt_property_u32(buf, "#address-cells", 2) == 0);
    assert(fdt_property_u32(buf, "#size-cells", 2) == 0);

    assert(fdt_begin_node(buf, "memory@80000000") == 0);
    assert(fdt_property_string(buf, "device_type", "memory") == 0);
    add_u64_pair(buf, "reg", 0x80000000ULL, 0x80000000ULL);
    assert(fdt_end_node(buf) == 0);

    assert(fdt_begin_node(buf, "reserved-memory") == 0);
    assert(fdt_property_u32(buf, "#address-cells", 2) == 0);
    assert(fdt_property_u32(buf, "#size-cells", 2) == 0);
    assert(fdt_property(buf, "ranges", NULL, 0) == 0);

    assert(fdt_begin_node(buf, "framebuffer@fc800000") == 0);
    add_u64_pair(buf, "reg", 0xfc800000ULL, 0x02b00000ULL);
    assert(fdt_property(buf, "no-map", NULL, 0) == 0);
    assert(fdt_end_node(buf) == 0);

    assert(fdt_begin_node(buf, "adsp-rpc-remote-heap") == 0);
    assert(fdt_property_string(buf, "compatible", "shared-dma-pool") == 0);
    add_u64(buf, "size", 0x00c00000ULL);
    assert(fdt_property(buf, "reusable", NULL, 0) == 0);
    assert(fdt_end_node(buf) == 0);

    assert(fdt_end_node(buf) == 0); /* reserved-memory */
    assert(fdt_end_node(buf) == 0); /* root */
    assert(fdt_finish(buf) == 0);
}

static void build_firmware_fdt(void *buf, int cap, bool oem_in_memory)
{
    fdt64_t mem_regs[6];
    int mem_count = 0;

    assert(fdt_create(buf, cap) == 0);
    assert(fdt_finish_reservemap(buf) == 0);
    assert(fdt_begin_node(buf, "") == 0);
    assert(fdt_property_u32(buf, "#address-cells", 2) == 0);
    assert(fdt_property_u32(buf, "#size-cells", 2) == 0);

    /* Firmware /memory mirrors TB522FU: qdss and trust-ui-vm inside /memory,
     * 4 KiB mpss stub (0x8ba00000..0x8ba01000) and gunyah-hyp outside /memory.
     */
    mem_regs[mem_count++] = cpu_to_fdt64(0x82800000ULL);
    mem_regs[mem_count++] = cpu_to_fdt64(0x02200000ULL);
    mem_regs[mem_count++] = cpu_to_fdt64(0x8ba01000ULL);
    mem_regs[mem_count++] = cpu_to_fdt64(0x0f5ff000ULL);
    mem_regs[mem_count++] = cpu_to_fdt64(0xe3720000ULL);
    mem_regs[mem_count++] = cpu_to_fdt64(oem_in_memory ? 0x1c0e0000ULL : 0x144e0000ULL);

    assert(fdt_begin_node(buf, "memory") == 0);
    assert(fdt_property_string(buf, "device_type", "memory") == 0);
    assert(fdt_property(buf, "reg", mem_regs, mem_count * (int)sizeof(fdt64_t)) == 0);
    assert(fdt_end_node(buf) == 0);

    assert(fdt_begin_node(buf, "reserved-memory") == 0);
    assert(fdt_property_u32(buf, "#address-cells", 2) == 0);
    assert(fdt_property_u32(buf, "#size-cells", 2) == 0);
    assert(fdt_property(buf, "ranges", NULL, 0) == 0);

    /* Dynamic allocation node (must be dropped). */
    assert(fdt_begin_node(buf, "android_cma_heap") == 0);
    add_u64(buf, "size", 0x0c800000ULL);
    add_u64(buf, "alignment", 0x00400000ULL);
    add_u64_pair(buf, "alloc-ranges", 0x0ULL, 0xffffffffULL);
    assert(fdt_end_node(buf) == 0);

    /* Firmware carveout outside /memory (must be preserved). */
    assert(fdt_begin_node(buf, "gunyah_hyp@80000000") == 0);
    add_u64_pair(buf, "reg", 0x80000000ULL, 0x01200000ULL);
    assert(fdt_property(buf, "no-map", NULL, 0) == 0);
    assert(fdt_end_node(buf) == 0);

    /* 4 KiB MPSS stub outside /memory (must be preserved). */
    assert(fdt_begin_node(buf, "mpss_stub@8ba00000") == 0);
    add_u64_pair(buf, "reg", 0x8ba00000ULL, 0x00001000ULL);
    assert(fdt_property(buf, "no-map", NULL, 0) == 0);
    assert(fdt_end_node(buf) == 0);

    /* Reclaimable HLOS regions. */
    assert(fdt_begin_node(buf, "qdss_region@82800000") == 0);
    add_u64_pair(buf, "reg", 0x82800000ULL, 0x02000000ULL);
    assert(fdt_property(buf, "no-map", NULL, 0) == 0);
    assert(fdt_end_node(buf) == 0);

    assert(fdt_begin_node(buf, "tui_region@f3800000") == 0);
    add_u64_pair(buf, "reg", 0xf3800000ULL, 0x04400000ULL);
    assert(fdt_property(buf, "no-map", NULL, 0) == 0);
    assert(fdt_end_node(buf) == 0);

    assert(fdt_begin_node(buf, "oem_region@f7c00000") == 0);
    add_u64_pair(buf, "reg", 0xf7c00000ULL, 0x04c00000ULL);
    assert(fdt_property(buf, "no-map", NULL, 0) == 0);
    assert(fdt_end_node(buf) == 0);

    /* Boot splash framebuffer (must be preserved). */
    assert(fdt_begin_node(buf, "cont_splash@fc800000") == 0);
    add_u64_pair(buf, "reg", 0xfc800000ULL, 0x02b00000ULL);
    assert(fdt_property(buf, "no-map", NULL, 0) == 0);
    assert(fdt_end_node(buf) == 0);

    assert(fdt_end_node(buf) == 0); /* reserved-memory */
    assert(fdt_end_node(buf) == 0); /* root */
    assert(fdt_finish(buf) == 0);
}

static bool has_reg(const void *fdt, uint64_t addr, uint64_t size)
{
    int parent = fdt_path_offset(fdt, "/reserved-memory");
    int node, len;
    const fdt64_t *reg;

    assert(parent >= 0);
    fdt_for_each_subnode(node, fdt, parent) {
        reg = fdt_getprop(fdt, node, "reg", &len);
        if (reg && len == 16 &&
            fdt64_ld(&reg[0]) == addr && fdt64_ld(&reg[1]) == size)
            return true;
    }
    return false;
}

static bool has_prefix(const void *fdt, const char *prefix)
{
    int parent = fdt_path_offset(fdt, "/reserved-memory");
    int node;
    size_t plen = strlen(prefix);

    assert(parent >= 0);
    fdt_for_each_subnode(node, fdt, parent) {
        const char *name = fdt_get_name(fdt, node, NULL);
        if (name && strncmp(name, prefix, plen) == 0)
            return true;
    }
    return false;
}

int main(void)
{
    static unsigned char board[16384], fw[16384], out[32768];

    build_board_fdt(board, sizeof(board));

    /* Case 1: all three reclaimable regions lie inside firmware /memory. */
    build_firmware_fdt(fw, sizeof(fw), true);
    assert(y900_acm_merge_fdt(fw, board, out, sizeof(out)) == 0);
    assert(!has_prefix(out, "firmware-allocation-"));
    assert(!has_reg(out, 0x82800000ULL, 0x02000000ULL));
    assert(!has_reg(out, 0xf3800000ULL, 0x04400000ULL));
    assert(!has_reg(out, 0xf7c00000ULL, 0x04c00000ULL));
    assert(has_reg(out, 0x80000000ULL, 0x01200000ULL));
    assert(has_reg(out, 0x8ba00000ULL, 0x00001000ULL));
    assert(has_reg(out, 0xfc800000ULL, 0x02b00000ULL));
    assert(fdt_path_offset(out, "/reserved-memory/adsp-rpc-remote-heap") >= 0);

    /* Case 2: if firmware carves oem-vm out of /memory, keep it reserved. */
    build_firmware_fdt(fw, sizeof(fw), false);
    assert(y900_acm_merge_fdt(fw, board, out, sizeof(out)) == 0);
    assert(!has_prefix(out, "firmware-allocation-"));
    assert(!has_reg(out, 0x82800000ULL, 0x02000000ULL));
    assert(!has_reg(out, 0xf3800000ULL, 0x04400000ULL));
    assert(has_reg(out, 0xf7c00000ULL, 0x04c00000ULL));
    assert(has_reg(out, 0x8ba00000ULL, 0x00001000ULL));
    assert(has_reg(out, 0xfc800000ULL, 0x02b00000ULL));

    return 0;
}
'''


def check(source):
    libfdt_dir = source / 'scripts/dtc/libfdt'
    fdt_header_dir = source / 'arch/arm64/kernel'
    libfdt_sources = [
        libfdt_dir / name for name in (
            'fdt.c', 'fdt_ro.c', 'fdt_rw.c', 'fdt_sw.c',
            'fdt_wip.c', 'fdt_strerror.c', 'fdt_addresses.c',
        )
    ]
    with tempfile.TemporaryDirectory(prefix='y900-fdt-reclaim-') as directory:
        directory = Path(directory)
        harness = directory / 'check.c'
        harness.write_text(HARNESS)
        binary = directory / 'check'
        subprocess.run(
            [
                os.environ.get('HOSTCC', 'cc'),
                '-std=c11', '-D_POSIX_C_SOURCE=200809L', '-Wall', '-Wextra', '-Werror',
                '-I', str(libfdt_dir),
                '-I', str(fdt_header_dir),
                str(harness),
                *[str(p) for p in libfdt_sources],
                '-o', str(binary),
            ],
            check=True,
        )
        subprocess.run([str(binary)], check=True)
    print('Y900 FDT reserved-memory reclaim checks passed')


if __name__ == '__main__':
    check(Path(sys.argv[1]))
