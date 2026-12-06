// SPDX-License-Identifier: BSD-2-Clause
#ifndef QCOM_EXTMEM_KPI_H
#define QCOM_EXTMEM_KPI_H

#include <stdint.h>
#include <stddef.h>
#include <stdbool.h>

#ifdef __cplusplus
extern "C" {
#endif

// Maximum number of adopted external physical runs (sorted largest-first so runs[0] hits >80%).
#define QCOM_EXTMEM_MAX_RUNS      32U
#define QCOM_EXTMEM_PAGE_SIZE     4096ULL
#define QCOM_EXTMEM_BLOCK_2M      (2ULL << 20)

#define QCOM_EXTMEM_FLAG_VALID    (1U << 0)
#define QCOM_EXTMEM_FLAG_L2_MAP   (1U << 1)
#define QCOM_EXTMEM_FLAG_HIGH_PA  (1U << 2)

typedef struct kern_extmem_run {
  uint64_t pa_base;
  uint64_t pa_end;
  uint64_t va_base;
  uint32_t pai_base;
  uint32_t flags;
  void     *vm_pages_slice;  // Contiguous struct vm_page[] slice for O(1) lookup
} kern_extmem_run_t;

typedef struct kern_extmem_stats {
  uint64_t adopted_bytes;
  uint64_t refused_bytes;
  uint64_t low32_reserved_bytes;
  uint32_t run_count;
  uint32_t l2_block_count;
  uint32_t l3_page_count;
  uint32_t probe_us;
} kern_extmem_stats_t;

// Thin SoC-agnostic XNU External Physical Memory Slot KPI (staged by stage-qcom-extmem-xnu.py).
int  kern_extmem_register_span(uint64_t pa_base, uint64_t pa_end) __attribute__((weak));
int  kern_extmem_probe_range(uint64_t pa_base, uint64_t pa_end, uint64_t *first_fault_pa) __attribute__((weak));
int  kern_extmem_publish_run(uint64_t pa_base, uint64_t pa_end, uint32_t *l2_blocks_out) __attribute__((weak));
void kern_extmem_get_stats(kern_extmem_stats_t *out) __attribute__((weak));

// Bidirectional O(1) L1-resident lookup helpers (shared by kernel pmap and host tests).
static inline const kern_extmem_run_t *
kern_extmem_find_run(const kern_extmem_run_t *runs, uint32_t count, uint64_t pa)
{
  for (uint32_t i = 0; i < count; i++) {
    if (pa >= runs[i].pa_base && pa < runs[i].pa_end) {
      return &runs[i];
    }
  }
  return NULL;
}

static inline bool
kern_extmem_pa_valid(const kern_extmem_run_t *runs, uint32_t count, uint64_t pa)
{
  return kern_extmem_find_run(runs, count, pa) != NULL;
}

static inline uint32_t
kern_extmem_pa_index(const kern_extmem_run_t *runs, uint32_t count, uint64_t pa)
{
  const kern_extmem_run_t *r = kern_extmem_find_run(runs, count, pa);
  if (!r) return UINT32_MAX;
  return r->pai_base + (uint32_t)((pa - r->pa_base) >> 12);
}

static inline uint64_t
kern_extmem_pai_to_pa(const kern_extmem_run_t *runs, uint32_t count, uint32_t pai)
{
  for (uint32_t i = 0; i < count; i++) {
    uint32_t npages = (uint32_t)((runs[i].pa_end - runs[i].pa_base) >> 12);
    if (pai >= runs[i].pai_base && pai < runs[i].pai_base + npages) {
      return runs[i].pa_base + ((uint64_t)(pai - runs[i].pai_base) << 12);
    }
  }
  return 0;
}

static inline void *
kern_extmem_vm_page_lookup(const kern_extmem_run_t *runs, uint32_t count, uint64_t pa, size_t vm_page_stride)
{
  const kern_extmem_run_t *r = kern_extmem_find_run(runs, count, pa);
  if (!r || !r->vm_pages_slice) return NULL;
  uint64_t idx = (pa - r->pa_base) >> 12;
  return (void *)((uint8_t *)r->vm_pages_slice + idx * vm_page_stride);
}

#ifdef __cplusplus
}
#endif

#endif // QCOM_EXTMEM_KPI_H
