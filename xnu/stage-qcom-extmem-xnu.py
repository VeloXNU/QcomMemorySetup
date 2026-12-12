#!/usr/bin/env python3
"""Stage and patch XNU 12377 files for the thin QcomMemorySetup ExtMem KPI.

Uses exact anchor-based transformations (fails loudly on mismatch) so the
6 patched XNU translation units compile cleanly with Xcode 27 in
scripts/build-nt01-kernel.py without mutating the shared build-inputs tree.
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path


def replace_exact(text: str, old: str, new: str, label: str) -> str:
    cnt = text.count(old)
    if cnt != 1:
        raise RuntimeError(f"[{label}] expected 1 match for anchor, got {cnt}")
    return text.replace(old, new, 1)


def stage_extmem_xnu(xnu_work: Path, stage_dir: Path) -> list[str]:
    files = [
        "osfmk/arm/pmap/pmap_data.h",
        "osfmk/arm/pmap/pmap_data.c",
        "osfmk/arm/pmap/pmap.c",
        "osfmk/arm64/arm_vm_init.c",
        "osfmk/arm64/machine_routines.c",
        "osfmk/arm64/sleh.c",
        "osfmk/vm/vm_resident.c",
    ]
    if stage_dir.exists():
        shutil.rmtree(stage_dir)
    for rel in files:
        dst = stage_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(xnu_work / rel, dst)

    # 1. osfmk/arm/pmap/pmap_data.h
    p = stage_dir / "osfmk/arm/pmap/pmap_data.h"
    t = p.read_text(encoding="utf-8")
    t = replace_exact(
        t,
        "extern pmap_paddr_t vm_first_phys, vm_last_phys;\n",
        """extern pmap_paddr_t vm_first_phys, vm_last_phys;

/* L1-cache-resident bidirectional external physical memory runs (QcomMemorySetup). */
#define KERN_EXTMEM_MAX_RUNS 32U
typedef struct kern_extmem_run {
	pmap_paddr_t  pa_base;
	pmap_paddr_t  pa_end;
	vm_offset_t   va_base;
	unsigned int  pai_base;
	unsigned int  flags;
	void         *vm_pages_slice;
} kern_extmem_run_t;

extern kern_extmem_run_t kern_extmem_runs[KERN_EXTMEM_MAX_RUNS];
extern unsigned int      kern_extmem_run_count;
extern unsigned int      kern_extmem_total_pages;
""",
        "pmap_data.h:decls",
    )
    t = replace_exact(
        t,
        """static inline bool
pa_valid(pmap_paddr_t pa)
{
\treturn (pa >= vm_first_phys) && (pa < vm_last_phys);
}""",
        """static inline bool
pa_valid(pmap_paddr_t pa)
{
\tif (__probable((pa >= vm_first_phys) && (pa < vm_last_phys))) {
\t\treturn true;
\t}
\tconst unsigned int count = os_atomic_load(&kern_extmem_run_count, acquire);
\tfor (unsigned int i = 0; i < count; i++) {
\t\tif ((pa >= kern_extmem_runs[i].pa_base) && (pa < kern_extmem_runs[i].pa_end)) {
\t\t\treturn true;
\t\t}
\t}
\treturn false;
}""",
        "pmap_data.h:pa_valid",
    )
    t = replace_exact(
        t,
        """static inline unsigned int
pa_index(pmap_paddr_t pa)
{
\treturn (unsigned int)atop(pa - vm_first_phys);
}""",
        """static inline unsigned int
pa_index(pmap_paddr_t pa)
{
\tif (__probable((pa >= vm_first_phys) && (pa < vm_last_phys))) {
\t\treturn (unsigned int)atop(pa - vm_first_phys);
\t}
\tconst unsigned int count = os_atomic_load(&kern_extmem_run_count, acquire);
\tfor (unsigned int i = 0; i < count; i++) {
\t\tif ((pa >= kern_extmem_runs[i].pa_base) && (pa < kern_extmem_runs[i].pa_end)) {
\t\t\treturn kern_extmem_runs[i].pai_base + (unsigned int)atop(pa - kern_extmem_runs[i].pa_base);
\t\t}
\t}
\treturn (unsigned int)atop(pa - vm_first_phys);
}

static inline pmap_paddr_t
pai_to_pa(unsigned int pai)
{
\tconst unsigned int main_pages = (unsigned int)atop(vm_last_phys - vm_first_phys);
\tif (__probable(pai < main_pages)) {
\t\treturn vm_first_phys + ((pmap_paddr_t)pai << PAGE_SHIFT);
\t}
\tconst unsigned int count = os_atomic_load(&kern_extmem_run_count, acquire);
\tfor (unsigned int i = 0; i < count; i++) {
\t\tconst unsigned int npages = (unsigned int)atop(kern_extmem_runs[i].pa_end - kern_extmem_runs[i].pa_base);
\t\tif ((pai >= kern_extmem_runs[i].pai_base) && (pai < kern_extmem_runs[i].pai_base + npages)) {
\t\t\treturn kern_extmem_runs[i].pa_base + ((pmap_paddr_t)(pai - kern_extmem_runs[i].pai_base) << PAGE_SHIFT);
\t\t}
\t}
\treturn vm_first_phys + ((pmap_paddr_t)pai << PAGE_SHIFT);
}""",
        "pmap_data.h:pa_index",
    )
    p.write_text(t, encoding="utf-8")

    # 2. osfmk/arm/pmap/pmap_data.c
    p = stage_dir / "osfmk/arm/pmap/pmap_data.c"
    t = p.read_text(encoding="utf-8")
    t = replace_exact(
        t,
        "\tunsigned int npages = (unsigned int)atop(mem_size);\n",
        "\tunsigned int npages = (unsigned int)atop(mem_size) + kern_extmem_total_pages;\n",
        "pmap_data.c:npages",
    )
    t = replace_exact(
        t,
        "\t\t    (vm_object_offset_t) ((ptoa(VM_PAGE_GET_PHYS_PAGE(mem))) - gPhysBase);\n",
        "\t\t    (vm_object_offset_t) ptoa_64(pa_index(ptoa(VM_PAGE_GET_PHYS_PAGE(mem))));\n",
        "pmap_data.c:insert_offset",
    )
    t = replace_exact(
        t,
        "\t\tmem = vm_page_lookup(pmap_object, (pa - gPhysBase));\n",
        "\t\tmem = vm_page_lookup(pmap_object, (vm_object_offset_t)ptoa_64(pa_index(pa)));\n",
        "pmap_data.c:lookup_offset",
    )
    t = replace_exact(
        t,
        "\t\tpmap_flush_noncoherent_page((pmap_paddr_t)ptoa(pai) + vm_first_phys);\n",
        "\t\tpmap_flush_noncoherent_page(pai_to_pa(pai));\n",
        "pmap_data.c:flush",
    )
    p.write_text(t, encoding="utf-8")

    # 3. osfmk/arm/pmap/pmap.c
    p = stage_dir / "osfmk/arm/pmap/pmap.c"
    t = p.read_text(encoding="utf-8")
    t = replace_exact(
        t,
        "\tconst vm_offset_t kva = phystokv(vm_first_phys + (pmap_paddr_t)ptoa(pai));\n",
        "\tconst vm_offset_t kva = phystokv(pai_to_pa(pai));\n",
        "pmap.c:xprr_kva",
    )
    t = replace_exact(
        t,
        "\t_vm_object_allocate(mem_size, pmap_object, VM_MAP_SERIAL_SPECIAL);\n",
        "\t_vm_object_allocate(mem_size + ptoa_64(kern_extmem_total_pages), pmap_object, VM_MAP_SERIAL_SPECIAL);\n",
        "pmap.c:pmap_object_size",
    )
    t = replace_exact(
        t,
        "\tvm_offset_t kva = phystokv(vm_first_phys + (pmap_paddr_t)ptoa(pai));\n",
        "\tvm_offset_t kva = phystokv(pai_to_pa(pai));\n",
        "pmap.c:physmap_kva",
    )
    t = replace_exact(
        t,
        """\tif (__improbable((pmap == kernel_pmap) && (va >= physmap_base) && (va < physmap_end))) {
\t\tpanic("%s: attempt to remove mappings from the physical aperture for va: %p", __func__, (const void *) va);
\t}""",
        """\tif (__improbable((pmap == kernel_pmap) && (va >= physmap_base) && (va < physmap_end))) {
\t\tpanic("%s: attempt to remove mappings from the physical aperture for va: %p", __func__, (const void *) va);
\t}
\textern const vm_map_address_t kern_extmem_va_base, kern_extmem_va_end;
\tif (__improbable((pmap == kernel_pmap) && (kern_extmem_va_end != 0) && (va >= kern_extmem_va_base) && (va < kern_extmem_va_end))) {
\t\tpanic("%s: attempt to remove mappings from the extmem physical aperture for va: %p", __func__, (const void *) va);
\t}""",
        "pmap.c:aperture_guard",
    )
    t = replace_exact(
        t,
        """boolean_t
pmap_has_managed_page(ppnum_t first, ppnum_t last)
{
\tif (ptoa(first) >= vm_last_phys) {
\t\treturn FALSE;
\t}
\tif (ptoa(last) < vm_first_phys) {
\t\treturn FALSE;
\t}

\treturn TRUE;
}""",
        """boolean_t
pmap_has_managed_page(ppnum_t first, ppnum_t last)
{
\tconst pmap_paddr_t pa_lo = ptoa(first);
\tconst pmap_paddr_t pa_hi = ptoa(last);
\tif ((pa_lo < vm_last_phys) && (pa_hi >= vm_first_phys)) {
\t\treturn TRUE;
\t}
\tconst unsigned int count = os_atomic_load(&kern_extmem_run_count, acquire);
\tfor (unsigned int i = 0; i < count; i++) {
\t\tif ((pa_lo < kern_extmem_runs[i].pa_end) && (pa_hi >= kern_extmem_runs[i].pa_base)) {
\t\t\treturn TRUE;
\t\t}
\t}
\treturn FALSE;
}

/* Map [pa_base, pa_end) in the kernel extmem physical aperture using 4 KiB L3 PTEs
 * so __ARM_PTE_PHYSMAP__ callers (pmap_pte(kernel_pmap, phystokv(pa))) always succeed. */
int
kern_extmem_pmap_map(uint64_t pa_base, uint64_t pa_end, bool use_l2_blocks, uint32_t *l2_blocks_out)
{
\t(void)use_l2_blocks;
\tconst pt_attr_t * const pt_attr = pmap_get_pt_attr(kernel_pmap);
\tuint64_t pa = pa_base;

\twhile (pa < pa_end) {
\t\tconst vm_map_address_t va = phystokv(pa);
\t\tif (va == 0) {
\t\t\treturn -1;
\t\t}
\t\tpt_entry_t *ptep;
\t\twhile ((ptep = pmap_pte(kernel_pmap, va)) == PT_ENTRY_NULL) {
\t\t\tif (pmap_expand(kernel_pmap, va, 0, pt_attr_leaf_level(pt_attr)) != KERN_SUCCESS) {
\t\t\t\treturn -1;
\t\t\t}
\t\t}
\t\tif (*ptep == ARM_PTE_EMPTY) {
\t\t\tpt_entry_t pte = pa_to_pte(pa) | ARM_PTE_TYPE_VALID | ARM_PTE_AF |
\t\t\t    ARM_PTE_SH(SH_OUTER_MEMORY) | ARM_PTE_ATTRINDX(CACHE_ATTRINDX_DEFAULT) |
\t\t\t    ARM_PTE_AP(AP_RWNA) | ARM_PTE_NX | ARM_PTE_PNX;
#if __ARM_KERNEL_PROTECT__
\t\t\tpte |= ARM_PTE_NG;
#endif
\t\t\twrite_pte_strong(ptep, pte);
\t\t}
\t\tpa += PAGE_SIZE;
\t}
\tif (l2_blocks_out) {
\t\t*l2_blocks_out = 0;
\t}
\treturn 0;
}

void
kern_extmem_pmap_unmap(uint64_t pa_base, uint64_t pa_end)
{
\tfor (uint64_t pa = pa_base; pa < pa_end; pa += PAGE_SIZE) {
\t\tconst vm_map_address_t va = phystokv(pa);
\t\tif (va == 0) continue;
\t\tpt_entry_t *ptep = pmap_pte(kernel_pmap, va);
\t\tif (ptep && *ptep != ARM_PTE_EMPTY) {
\t\t\twrite_pte_strong(ptep, ARM_PTE_EMPTY);
\t\t}
\t}
\tflush_mmu_tlb_region(phystokv(pa_base), (unsigned)(pa_end - pa_base));
}""",
        "pmap.c:has_managed_and_map",
    )
    p.write_text(t, encoding="utf-8")

    # 4. osfmk/arm64/arm_vm_init.c
    p = stage_dir / "osfmk/arm64/arm_vm_init.c"
    t = p.read_text(encoding="utf-8")
    t = replace_exact(
        t,
        "SECURITY_READ_ONLY_LATE(static ptov_table_entry)        ptov_table[PTOV_TABLE_SIZE];\n",
        """SECURITY_READ_ONLY_LATE(static ptov_table_entry)        ptov_table[PTOV_TABLE_SIZE];

/* QcomMemorySetup external physical memory aperture reservation below gVirtBase. */
#define KERN_EXTMEM_MAX_SPANS 6U
typedef struct {
	pmap_paddr_t pa_base;
	pmap_paddr_t pa_end;
	vm_map_address_t va_base;
} kern_extmem_span_t;

SECURITY_READ_ONLY_LATE(vm_map_address_t)           kern_extmem_va_base;
SECURITY_READ_ONLY_LATE(vm_map_address_t)           kern_extmem_va_end;
SECURITY_READ_ONLY_LATE(unsigned int)               kern_extmem_total_pages;
SECURITY_READ_ONLY_LATE(unsigned int)               kern_extmem_max_pnum;
SECURITY_READ_ONLY_LATE(static kern_extmem_span_t)  kern_extmem_spans[KERN_EXTMEM_MAX_SPANS];
SECURITY_READ_ONLY_LATE(static unsigned int)        kern_extmem_span_count;

static void
arm_vm_extmem_reserve(void)
{
	DTEntry chosen;
	const uint8_t *pairs = NULL;
	unsigned int pairs_size = 0;
	uint32_t enable = 1, policy = 1, max_pa_bits = 36;

	PE_parse_boot_argn("qcom-memsetup", &enable, sizeof(enable));
	if (!enable) {
		return;
	}
	if (SecureDTLookupEntry(NULL, "/chosen", &chosen) != kSuccess ||
	    SecureDTGetProperty(chosen, "darwinboot-memory-outside", (void const **)&pairs, &pairs_size) != kSuccess ||
	    pairs == NULL || pairs_size < 16) {
		return;
	}
	const void *prop = NULL;
	unsigned int prop_sz = 0;
	if (SecureDTGetProperty(chosen, "qcom-memsetup-policy", &prop, &prop_sz) == kSuccess && prop_sz >= 4) {
		memcpy(&policy, prop, 4);
	}
	if (policy == 0) {
		return;
	}
	if (SecureDTGetProperty(chosen, "qcom-memsetup-max-pa-bits", &prop, &prop_sz) == kSuccess && prop_sz >= 4) {
		memcpy(&max_pa_bits, prop, 4);
	}
	const uint64_t pa_limit = (max_pa_bits >= 32 && max_pa_bits < 52) ? (1ULL << max_pa_bits) : (1ULL << 36);
	/* Align highmem VA reservations to 1 GiB (safe on both 4K L1 and 16K 32 MiB L2 twigs; ARM_TT_L1_OFFMASK is 64 GiB on 16K). */
	const uint64_t va_align_mask = (1ULL << 30) - 1ULL;
	vm_map_address_t cursor = (gVirtBase & ~((vm_map_address_t)va_align_mask)) - ((vm_map_address_t)4ULL << 30);
	const vm_map_address_t va_floor = VM_MIN_KERNEL_AND_KEXT_ADDRESS + ((vm_map_address_t)4ULL << 30);
	const vm_map_address_t va_top = cursor;
	uint64_t total_pages = 0;

	/* Coalesce candidate runs into at most 3 PTOV buckets:
	 *   0: low (<4 GiB)   1: mid-high [4 GiB, gPhysBase)   2: upper-high [gPhysBase+gPhysSize, pa_limit)
	 * Guarantees <= 3 ptov_table slots on every Qualcomm SoC regardless of fragmentation. */
	uint64_t b_lo[3] = { ~(uint64_t)0, ~(uint64_t)0, ~(uint64_t)0 };
	uint64_t b_hi[3] = { 0, 0, 0 };

	for (unsigned int off = 0; off + 16 <= pairs_size; off += 16) {
		uint64_t base = 0, size = 0;
		memcpy(&base, pairs + off, 8);
		memcpy(&size, pairs + off + 8, 8);
		if (size == 0 || base + size <= base || base >= pa_limit) {
			continue;
		}
		uint64_t end = base + size;
		if (end > pa_limit) end = pa_limit;
		if (policy == 2 && end <= 0x100000000ULL) continue;
		if (policy == 2 && base < 0x100000000ULL) base = 0x100000000ULL;
		unsigned int bk = (end <= 0x100000000ULL) ? 0U : ((end <= gPhysBase) ? 1U : 2U);
		if (base < b_lo[bk]) b_lo[bk] = base;
		if (end  > b_hi[bk]) b_hi[bk] = end;
	}
	/* Reserve high buckets first (2, 1, 0) so largest high banks always win VA/PTOV slots. */
	const unsigned int order[3] = { 2U, 1U, 0U };
	for (unsigned int k = 0; k < 3 && kern_extmem_span_count < KERN_EXTMEM_MAX_SPANS; k++) {
		unsigned int bk = order[k];
		if (b_hi[bk] <= b_lo[bk]) continue;
		uint64_t base = b_lo[bk] & ~((uint64_t)ARM_TT_TWIG_OFFMASK);
		uint64_t end  = (b_hi[bk] + ARM_TT_TWIG_OFFMASK) & ~((uint64_t)ARM_TT_TWIG_OFFMASK);
		if (bk == 1U && end > gPhysBase) end = gPhysBase & ~((uint64_t)ARM_TT_TWIG_OFFMASK);
		if (end <= base) continue;
		const uint64_t len = end - base;
		const uint64_t va_len = (len + va_align_mask) & ~va_align_mask;
		if (cursor < va_floor + va_len) break;
		cursor -= va_len;
		kern_extmem_spans[kern_extmem_span_count].pa_base = base;
		kern_extmem_spans[kern_extmem_span_count].pa_end  = end;
		kern_extmem_spans[kern_extmem_span_count].va_base = cursor;
		kern_extmem_span_count++;
		total_pages += atop(len);
		if ((unsigned int)atop(end) > kern_extmem_max_pnum) {
			kern_extmem_max_pnum = (unsigned int)atop(end);
		}
	}
	if (kern_extmem_span_count > 0) {
		kern_extmem_va_base = cursor;
		kern_extmem_va_end  = va_top;
		kern_extmem_total_pages = (unsigned int)total_pages;
	}
}
""",
        "arm_vm_init.c:extmem_reserve",
    )
    t = replace_exact(
        t,
        """\tassert((temp_ptov_table[ptov_index - 1].va + temp_ptov_table[ptov_index - 1].len) <= physmap_end);

\t// Sort in descending order of segment length.  LUT traversal is linear, so largest (most likely used)
\t// segments should be placed earliest in the table to optimize lookup performance.
\tqsort(temp_ptov_table, PTOV_TABLE_SIZE, sizeof(temp_ptov_table[0]), cmp_ptov_entries);

\tmemcpy(ptov_table, temp_ptov_table, sizeof(ptov_table));
}

#endif // XNU_MONITOR""",
        """\tassert((temp_ptov_table[ptov_index - 1].va + temp_ptov_table[ptov_index - 1].len) <= physmap_end);

\t// Sort main-window segments first and compact out any 0-length entries
\t// (e.g. segLOWEST == gVirtBase) so phystokv()'s `ptov_table[i].len != 0`
\t// loop never terminates before reaching the appended extmem spans.
\tqsort(temp_ptov_table, ptov_index, sizeof(temp_ptov_table[0]), cmp_ptov_entries);
\tunsigned int out_idx = 0;
\twhile (out_idx < ptov_index && temp_ptov_table[out_idx].len != 0) {
\t\t++out_idx;
\t}

\tfor (unsigned int i = 0; i < kern_extmem_span_count && out_idx < PTOV_TABLE_SIZE; i++) {
\t\ttemp_ptov_table[out_idx].pa  = kern_extmem_spans[i].pa_base;
\t\ttemp_ptov_table[out_idx].va  = kern_extmem_spans[i].va_base;
\t\ttemp_ptov_table[out_idx].len = kern_extmem_spans[i].pa_end - kern_extmem_spans[i].pa_base;
\t\t++out_idx;
\t}
\tptov_index = out_idx;

\tmemcpy(ptov_table, temp_ptov_table, sizeof(ptov_table));
}

#endif // XNU_MONITOR""",
        "arm_vm_init.c:ptov_insert",
    )
    t = replace_exact(
        t,
        """\tstatic_memory_end = physmap_base + mem_size + (PTOV_TABLE_SIZE * ARM_TT_TWIG_SIZE); // worst possible case for block alignment
\tphysmap_end = physmap_base + real_phys_size + (PTOV_TABLE_SIZE * ARM_TT_TWIG_SIZE);
#endif // ARM_LARGE_MEMORY""",
        """\tstatic_memory_end = physmap_base + mem_size + (PTOV_TABLE_SIZE * ARM_TT_TWIG_SIZE); // worst possible case for block alignment
\tphysmap_end = physmap_base + real_phys_size + (PTOV_TABLE_SIZE * ARM_TT_TWIG_SIZE);
\tarm_vm_extmem_reserve();
#endif // ARM_LARGE_MEMORY""",
        "arm_vm_init.c:call_reserve",
    )
    p.write_text(t, encoding="utf-8")

    # 5. osfmk/arm64/sleh.c
    p = stage_dir / "osfmk/arm64/sleh.c"
    t = p.read_text(encoding="utf-8")
    t = replace_exact(
        t,
        """\tkernel_integrity_error_handler(esr, far);
#endif

\t(void)source;""",
        """\tkernel_integrity_error_handler(esr, far);
#endif

\textern bool kern_extmem_probe_fault_handler(vm_offset_t far);
\tif ((source == PLAT_ERR_SRC_SYNC) && kern_extmem_probe_fault_handler(far)) {
\t\tadd_saved_state_pc(state, 4);
\t\treturn;
\t}

\t(void)source;""",
        "sleh.c:probe_fault",
    )
    p.write_text(t, encoding="utf-8")

    # 6. osfmk/arm64/machine_routines.c
    p = stage_dir / "osfmk/arm64/machine_routines.c"
    t = p.read_text(encoding="utf-8")
    t = replace_exact(
        t,
        "bool ml_static_mfree_queue_up = true;\n",
        """bool ml_static_mfree_queue_up = true;

/* QcomMemorySetup thin SoC-agnostic External Physical Memory Slot KPI. */
#include <arm/pmap/pmap_data.h>
#include <vm/vm_page.h>
#include <kern/thread_call.h>
#include <kern/processor.h>

kern_extmem_run_t kern_extmem_runs[KERN_EXTMEM_MAX_RUNS];
unsigned int      kern_extmem_run_count = 0;

static unsigned int kern_extmem_next_pai = 0;
static volatile uint32_t kern_extmem_probe_cpu = 0;
static volatile uint32_t kern_extmem_probe_faulted = 0;
static uint32_t kern_extmem_bench_en = 0;
static uint32_t kern_extmem_bench_done_mask = 0;

static void
kern_extmem_run_bench(const char *tag, uint64_t *a, uint64_t *b, uint64_t bytes)
{
	const uint64_t words = bytes / 8ULL;
	const uint32_t iters = 4U;
	uint64_t t0, t1, ns_wr = 0, ns_rd = 0, ns_cp = 0, ns_lat = 0;

	/* Warm-up */
	for (uint64_t i = 0; i < words; i += 8) {
		a[i]=0x1122334455667788ULL; a[i+1]=0x1122334455667788ULL; a[i+2]=0x1122334455667788ULL; a[i+3]=0x1122334455667788ULL;
		a[i+4]=0x1122334455667788ULL; a[i+5]=0x1122334455667788ULL; a[i+6]=0x1122334455667788ULL; a[i+7]=0x1122334455667788ULL;
		b[i]=0x8877665544332211ULL; b[i+1]=0x8877665544332211ULL; b[i+2]=0x8877665544332211ULL; b[i+3]=0x8877665544332211ULL;
		b[i+4]=0x8877665544332211ULL; b[i+5]=0x8877665544332211ULL; b[i+6]=0x8877665544332211ULL; b[i+7]=0x8877665544332211ULL;
	}
	__asm__ volatile("" : : "r"(a), "r"(b) : "memory");

	/* Sequential Write */
	t0 = mach_absolute_time();
	for (uint32_t it = 0; it < iters; it++) {
		uint64_t v = 0x55aa55aa55aa55aaULL + it;
		for (uint64_t i = 0; i < words; i += 8) {
			a[i]=v; a[i+1]=v; a[i+2]=v; a[i+3]=v; a[i+4]=v; a[i+5]=v; a[i+6]=v; a[i+7]=v;
		}
		__asm__ volatile("" : : "r"(a) : "memory");
	}
	t1 = mach_absolute_time();
	absolutetime_to_nanoseconds(t1 - t0, &ns_wr);

	/* Sequential Read */
	volatile uint64_t sink = 0;
	t0 = mach_absolute_time();
	for (uint32_t it = 0; it < iters; it++) {
		uint64_t s0 = 0, s1 = 0, s2 = 0, s3 = 0;
		for (uint64_t i = 0; i < words; i += 8) {
			s0 += a[i] + a[i+4]; s1 += a[i+1] + a[i+5];
			s2 += a[i+2] + a[i+6]; s3 += a[i+3] + a[i+7];
		}
		sink += s0 + s1 + s2 + s3;
	}
	t1 = mach_absolute_time();
	absolutetime_to_nanoseconds(t1 - t0, &ns_rd);

	/* Sequential Copy */
	t0 = mach_absolute_time();
	for (uint32_t it = 0; it < iters; it++) {
		for (uint64_t i = 0; i < words; i += 8) {
			uint64_t v0=a[i], v1=a[i+1], v2=a[i+2], v3=a[i+3], v4=a[i+4], v5=a[i+5], v6=a[i+6], v7=a[i+7];
			b[i]=v0; b[i+1]=v1; b[i+2]=v2; b[i+3]=v3; b[i+4]=v4; b[i+5]=v5; b[i+6]=v6; b[i+7]=v7;
		}
		__asm__ volatile("" : : "r"(b) : "memory");
	}
	t1 = mach_absolute_time();
	absolutetime_to_nanoseconds(t1 - t0, &ns_cp);

	/* Random 64B-stride Pointer-Chase Latency (500,000 hops across full buffer) */
	const uint64_t slots = bytes / 64ULL;
	const uint64_t stride = 104729ULL;
	const uint64_t hops = 500000ULL;
	uint64_t cur = 0;
	for (uint64_t i = 0; i < slots; i++) {
		uint64_t nxt = (cur + stride) % slots;
		a[cur * 8] = nxt * 8;
		cur = nxt;
	}
	uint64_t idx = 0;
	t0 = mach_absolute_time();
	for (uint64_t i = 0; i < hops; i++) {
		idx = a[idx];
	}
	t1 = mach_absolute_time();
	absolutetime_to_nanoseconds(t1 - t0, &ns_lat);
	sink += idx;

	uint64_t total_mib = (bytes >> 20) * iters;
	uint64_t rd_x100  = (total_mib * 97656250ULL) / (ns_rd ? ns_rd : 1);
	uint64_t wr_x100  = (total_mib * 97656250ULL) / (ns_wr ? ns_wr : 1);
	uint64_t cp_x100  = (total_mib * 2ULL * 97656250ULL) / (ns_cp ? ns_cp : 1);
	uint64_t lat_x100 = (ns_lat * 100ULL) / hops;

	printf("QcomMemBench[%s]: read=%llu.%02llu GiB/s, write=%llu.%02llu GiB/s, copy=%llu.%02llu GiB/s, rand_lat=%llu.%02llu ns (sink=%llx)\\n",
	    tag,
	    (unsigned long long)(rd_x100 / 100), (unsigned long long)(rd_x100 % 100),
	    (unsigned long long)(wr_x100 / 100), (unsigned long long)(wr_x100 % 100),
	    (unsigned long long)(cp_x100 / 100), (unsigned long long)(cp_x100 % 100),
	    (unsigned long long)(lat_x100 / 100), (unsigned long long)(lat_x100 % 100),
	    (unsigned long long)(sink & 0xff));
}

static void
kern_extmem_post_desktop_bench(void *p0 __unused, wait_result_t wr __unused)
{
	/* Wait 45s after scheduler starts so SpringBoard, all 8 SMP cores, and cpufreq=3 are live. */
	delay_for_interval(45000, NSEC_PER_MSEC);

	const vm_size_t sz = 32ULL << 20; /* 32 MiB per buffer (64 MiB copy, matches Android 32 MiB bench) */
	vm_offset_t a = 0, b = 0;

	if (kmem_alloc(kernel_map, &a, sz, KMA_ZERO | KMA_KOBJECT, VM_KERN_MEMORY_DIAG) != KERN_SUCCESS ||
	    kmem_alloc(kernel_map, &b, sz, KMA_ZERO | KMA_KOBJECT, VM_KERN_MEMORY_DIAG) != KERN_SUCCESS) {
		printf("QcomMemBench[post_desktop]: alloc 2x32MiB failed\\n");
		if (b) kmem_free(kernel_map, b, sz);
		if (a) kmem_free(kernel_map, a, sz);
		thread_terminate(current_thread());
		return;
	}

	uint32_t pg_main = 0, pg_high = 0, pg_low = 0;
	for (vm_size_t off = 0; off < sz; off += PAGE_SIZE) {
		pmap_paddr_t pa = kvtophys(a + off);
		if (pa >= gPhysBase && pa < gPhysBase + gPhysSize) pg_main++;
		else if (pa >= 0x100000000ULL) pg_high++;
		else pg_low++;
	}
	printf("QcomMemBench[post_desktop_pages]: 32MiB buf pages: main_6G=%u, ext_high=%u, ext_low4g=%u\\n",
	    pg_main, pg_high, pg_low);

	const int cpus[3] = { 0, 5, 7 };
	const char *names[3] = { "ios_desktop_cpu0_little", "ios_desktop_cpu5_A720", "ios_desktop_cpu7_X4" };
	for (int c = 0; c < 3; c++) {
		processor_t proc = cpu_to_processor(cpus[c]);
		if (proc != PROCESSOR_NULL) {
			thread_bind(proc);
			delay_for_interval(5, NSEC_PER_MSEC); /* block & migrate onto target core */
			printf("QcomMemBench[cpu_check]: target=%d actual=%d\\n", cpus[c], cpu_number());
			kern_extmem_run_bench(names[c], (uint64_t *)a, (uint64_t *)b, sz);
		}
	}
	thread_bind(PROCESSOR_NULL);
	kmem_free(kernel_map, b, sz);
	kmem_free(kernel_map, a, sz);

	/* Multi-GiB cross-6G-boundary allocation + write/verify + free stress test */
	const vm_size_t chunk_sz = 64ULL << 20;
	const uint32_t max_chunks = 112U; /* up to 7,168 MiB (7 GiB) on top of live desktop (~3.5 GiB) -> >10 GiB live! */
	vm_offset_t chunks[112];
	uint32_t got = 0;
	uint64_t s_main = 0, s_high = 0, s_low = 0, bad = 0;

	for (uint32_t i = 0; i < max_chunks; i++) {
		vm_offset_t va = 0;
		if (kmem_alloc(kernel_map, &va, chunk_sz, KMA_ZERO | KMA_KOBJECT, VM_KERN_MEMORY_DIAG) != KERN_SUCCESS) {
			break;
		}
		chunks[got++] = va;
		uint64_t pat = 0xa5a5000000000000ULL | ((uint64_t)i << 32);
		for (vm_size_t off = 0; off < chunk_sz; off += PAGE_SIZE) {
			pmap_paddr_t pa = kvtophys(va + off);
			if (pa >= gPhysBase && pa < gPhysBase + gPhysSize) s_main++;
			else if (pa >= 0x100000000ULL) s_high++;
			else s_low++;
			*(volatile uint64_t *)(va + off) = pat | (uint64_t)off;
		}
	}
	for (uint32_t i = 0; i < got; i++) {
		uint64_t pat = 0xa5a5000000000000ULL | ((uint64_t)i << 32);
		for (vm_size_t off = 0; off < chunk_sz; off += PAGE_SIZE) {
			if (*(volatile uint64_t *)(chunks[i] + off) != (pat | (uint64_t)off)) {
				bad++;
			}
		}
		kmem_free(kernel_map, chunks[i], chunk_sz);
		chunks[i] = 0;
	}
	printf("QcomMemBench[stress_alloc]: allocated=%u MiB (main_6G=%llu MiB, ext_high=%llu MiB, ext_low4g=%llu MiB), verify_errors=%llu\\n",
	    got * 64U,
	    (unsigned long long)(s_main >> 8),
	    (unsigned long long)(s_high >> 8),
	    (unsigned long long)(s_low >> 8),
	    (unsigned long long)bad);
	thread_terminate(current_thread());
}

extern int  kern_extmem_pmap_map(uint64_t pa_base, uint64_t pa_end, bool use_l2_blocks, uint32_t *l2_blocks_out);
extern void kern_extmem_pmap_unmap(uint64_t pa_base, uint64_t pa_end);
extern void qcom_memory_setup_init(uint64_t main_window_base, uint64_t main_window_size) __attribute__((weak));

bool
kern_extmem_probe_fault_handler(vm_offset_t far)
{
	(void)far;
	if (kern_extmem_probe_cpu != (uint32_t)cpu_number() + 1) {
		return false;
	}
	kern_extmem_probe_faulted = 1;
	return true;
}

int
kern_extmem_probe_range(uint64_t pa_base, uint64_t pa_end, uint64_t *first_fault_pa)
{
	static SIMPLE_LOCK_DECLARE(probe_lock, 0);
	int rc = 0;

	/* Map with 2 MiB L2 blocks when aligned so clean 2 MiB chunks avoid L3 table overhead. */
	if (kern_extmem_pmap_map(pa_base, pa_end, true, NULL) != 0) {
		if (first_fault_pa) *first_fault_pa = pa_base;
		return -1;
	}
	simple_lock(&probe_lock, LCK_GRP_NULL);
	kern_extmem_probe_faulted = 0;
	kern_extmem_probe_cpu = (uint32_t)cpu_number() + 1;
	for (uint64_t pa = pa_base; pa < pa_end; pa += PAGE_SIZE) {
		vm_offset_t va = phystokv(pa);
		__asm__ volatile ("ldr x9, [%0]" : : "r"(va) : "x9", "memory");
		if (__improbable(kern_extmem_probe_faulted)) {
			if (first_fault_pa) *first_fault_pa = pa;
			rc = -1;
			break;
		}
	}
	__builtin_arm_dsb(DSB_SY);
	__builtin_arm_isb(ISB_SY);
	kern_extmem_probe_cpu = 0;
	simple_unlock(&probe_lock);
	if (rc != 0) {
		kern_extmem_pmap_unmap(pa_base, pa_end);
	}
	return rc;
}

int
kern_extmem_publish_run(uint64_t pa_base, uint64_t pa_end, uint32_t *l2_blocks_out)
{
	const unsigned int idx = kern_extmem_run_count;
	if (idx >= KERN_EXTMEM_MAX_RUNS || pa_end <= pa_base) {
		return -1;
	}
	if (kern_extmem_next_pai == 0) {
		kern_extmem_next_pai = (unsigned int)atop(vm_last_phys - vm_first_phys);
	}
	const unsigned int npages = (unsigned int)atop(pa_end - pa_base);
	if (kern_extmem_next_pai - (unsigned int)atop(vm_last_phys - vm_first_phys) + npages > kern_extmem_total_pages) {
		return -1;
	}
	uint32_t l2_blocks = 0;
	if (kern_extmem_pmap_map(pa_base, pa_end, true, &l2_blocks) != 0) {
		return -1;
	}
	kern_extmem_runs[idx].pa_base        = pa_base;
	kern_extmem_runs[idx].pa_end         = pa_end;
	kern_extmem_runs[idx].va_base        = phystokv(pa_base);
	kern_extmem_runs[idx].pai_base       = kern_extmem_next_pai;
	kern_extmem_runs[idx].flags          = 1U | (l2_blocks ? 2U : 0U);
	kern_extmem_runs[idx].vm_pages_slice = NULL;
	kern_extmem_next_pai += npages;
	os_atomic_store(&kern_extmem_run_count, idx + 1, release);

	if (kern_extmem_bench_en == 1U && (pa_end - pa_base) >= (32ULL << 20)) {
		if (pa_base >= 0x100000000ULL && !(kern_extmem_bench_done_mask & 1U)) {
			kern_extmem_bench_done_mask |= 1U;
			kern_extmem_run_bench("ios_ext_high",
			    (uint64_t *)phystokv(pa_base),
			    (uint64_t *)phystokv(pa_base + (16ULL << 20)),
			    16ULL << 20);
		} else if (pa_end <= 0x100000000ULL && !(kern_extmem_bench_done_mask & 2U)) {
			kern_extmem_bench_done_mask |= 2U;
			kern_extmem_run_bench("ios_ext_low4g",
			    (uint64_t *)phystokv(pa_base),
			    (uint64_t *)phystokv(pa_base + (16ULL << 20)),
			    16ULL << 20);
		}
	}

	for (uint64_t pa = pa_base; pa < pa_end; pa += PAGE_SIZE) {
		vm_page_create_canonical((ppnum_t)atop(pa));
	}
	const uint64_t bytes = pa_end - pa_base;
	max_mem += bytes;
	max_mem_actual += bytes;
	mem_actual += bytes;
	sane_size += bytes;
	machine_info.max_mem += bytes;

	if (l2_blocks_out) *l2_blocks_out = l2_blocks;
	return 0;
}

__startup_func
static void
kern_extmem_early_boot(void)
{
	PE_parse_boot_argn("qcom-membench", &kern_extmem_bench_en, sizeof(kern_extmem_bench_en));
	if (kern_extmem_bench_en == 1U) {
		vm_offset_t a = 0, b = 0;
		const vm_size_t sz = 16ULL << 20;
		if (kmem_alloc(kernel_map, &a, sz, KMA_ZERO | KMA_KOBJECT, VM_KERN_MEMORY_DIAG) == KERN_SUCCESS &&
		    kmem_alloc(kernel_map, &b, sz, KMA_ZERO | KMA_KOBJECT, VM_KERN_MEMORY_DIAG) == KERN_SUCCESS) {
			kern_extmem_run_bench("ios_main_6G", (uint64_t *)a, (uint64_t *)b, sz);
		}
		if (b) kmem_free(kernel_map, b, sz);
		if (a) kmem_free(kernel_map, a, sz);
	}
	if (qcom_memory_setup_init) {
		qcom_memory_setup_init((uint64_t)gPhysBase, (uint64_t)gPhysSize);
	}
}
STARTUP(EARLY_BOOT, STARTUP_RANK_MIDDLE, kern_extmem_early_boot);

void
kern_extmem_start_post_bench(void)
{
	if (kern_extmem_bench_en >= 2U) {
		thread_t th = THREAD_NULL;
		if (kernel_thread_start(kern_extmem_post_desktop_bench, NULL, &th) == KERN_SUCCESS && th != THREAD_NULL) {
			thread_deallocate(th);
		}
	}
}
""",
        "machine_routines.c:extmem_kpi",
    )
    p.write_text(t, encoding="utf-8")

    # 7. osfmk/vm/vm_resident.c — extend canonical radix tree for high external DRAM (> vm_pages_first_pnum + vm_pages_count)
    p = stage_dir / "osfmk/vm/vm_resident.c"
    t = p.read_text(encoding="utf-8")
    t = replace_exact(
        t,
        "\tuint32_t max_index = vm_pages_first_pnum - pmap_first_pnum - 1;\n",
        """\textern unsigned int kern_extmem_max_pnum;
\tconst uint32_t radix_end_pnum = (kern_extmem_max_pnum > vm_pages_first_pnum) ? kern_extmem_max_pnum : vm_pages_first_pnum;
\tuint32_t max_index = radix_end_pnum - pmap_first_pnum - 1;
""",
        "vm_resident.c:radix_init_root",
    )
    t = replace_exact(
        t,
        "\tconst uint32_t max_index = vm_pages_first_pnum - pmap_first_pnum;\n",
        """\textern unsigned int kern_extmem_max_pnum;
\tconst uint32_t radix_end_pnum = (kern_extmem_max_pnum > vm_pages_first_pnum) ? kern_extmem_max_pnum : vm_pages_first_pnum;
\tconst uint32_t max_index = radix_end_pnum - pmap_first_pnum;
""",
        "vm_resident.c:radix_next",
    )
    t = replace_exact(
        t,
        """\tif (pnum >= vm_pages_first_pnum + vm_pages_count) {
\t\t/*
\t\t * We could receive requests for pages which are beyond the xnu's managed space. (eg: ECC errors)
\t\t * These need to be handled gracefully, so we return VM_PAGE_NULL here.
\t\t */
\t\treturn VM_PAGE_NULL;
\t}

\tif (__probable(pnum >= vm_pages_first_pnum)) {
\t\treturn vm_page_get(pnum - vm_pages_first_pnum);
\t}""",
        """\tif (__probable((pnum >= vm_pages_first_pnum) && (pnum < vm_pages_first_pnum + vm_pages_count))) {
\t\treturn vm_page_get(pnum - vm_pages_first_pnum);
\t}

\textern unsigned int kern_extmem_max_pnum;
\tif ((pnum >= vm_pages_first_pnum + vm_pages_count) && (pnum >= kern_extmem_max_pnum)) {
\t\treturn VM_PAGE_NULL;
\t}""",
        "vm_resident.c:find_canonical",
    )
    p.write_text(t, encoding="utf-8")
    return files


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit("Usage: stage-qcom-extmem-xnu.py <xnu_work> <stage_dir>")
    stage_extmem_xnu(Path(sys.argv[1]), Path(sys.argv[2]))
    print("Staged QcomMemorySetup ExtMem XNU files OK")
