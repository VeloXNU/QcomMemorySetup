// SPDX-License-Identifier: BSD-2-Clause
#ifndef QCOM_MEMORY_PLANNER_H
#define QCOM_MEMORY_PLANNER_H

#include <stdint.h>
#include <stddef.h>
#include <stdbool.h>
#include "QcomExtMemKpi.h"

#ifdef __cplusplus
extern "C" {
#endif

#define QCOM_MEM_MAX_CANDIDATES  64U
#define QCOM_MEM_LOW4G_LIMIT     0x100000000ULL

typedef enum {
  QCOM_MEM_POLICY_OFF           = 0,
  QCOM_MEM_POLICY_ALL_AVAILABLE = 1,
  QCOM_MEM_POLICY_HIGH_ONLY     = 2,
} qcom_mem_policy_t;

typedef struct {
  uint64_t base;
  uint64_t end;  // exclusive
} qcom_phys_range_t;

typedef struct {
  qcom_mem_policy_t policy;
  uint32_t          max_pa_bits;           // e.g. 36 (64 GiB)
  uint64_t          main_window_base;
  uint64_t          main_window_end;
  uint64_t          low32_dma_reserve;     // optional <4G DMA pool reservation
} qcom_mem_config_t;

typedef struct {
  qcom_phys_range_t runs[QCOM_MEM_MAX_CANDIDATES];
  uint32_t          count;
  qcom_phys_range_t low32_pool;            // reserved <4G DMA pool if requested
} qcom_mem_plan_t;

// Probe callback: returns 0 if entire [base, end) is readable, or non-zero with
// *first_fault_pa set to the first faulting 4 KiB page.
typedef int (*qcom_probe_fn_t)(uint64_t base, uint64_t end, uint64_t *first_fault_pa, void *ctx);

// Publish callback: adopts verified [base, end) into XNU VM; returns 0 on success.
typedef int (*qcom_publish_fn_t)(uint64_t base, uint64_t end, uint32_t *l2_blocks_out, void *ctx);

static inline uint64_t qcom_align_up(uint64_t v, uint64_t a) {
  return (v + a - 1ULL) & ~(a - 1ULL);
}
static inline uint64_t qcom_align_down(uint64_t v, uint64_t a) {
  return v & ~(a - 1ULL);
}

// Compute safe vm_compressor submap VA ceiling for -UARM_LARGE_MEMORY kernels so
// scaling physical RAM from 6 GiB to 14.5+ GiB never starves kernel_map VA.
static inline uint64_t
qcom_compute_compressor_va_cap(uint64_t total_phys_bytes, bool arm_large_memory)
{
  if (arm_large_memory) {
    return total_phys_bytes;
  }
  // Cap compressor virtual submap at 4 GiB under 36/38-bit small KVA layout.
  const uint64_t small_kva_cap = 4ULL << 30;
  return (total_phys_bytes < small_kva_cap) ? total_phys_bytes : small_kva_cap;
}

static inline uint32_t
qcom_subtract_one(qcom_phys_range_t *arr, uint32_t count, uint32_t cap, qcom_phys_range_t cut)
{
  qcom_phys_range_t out[QCOM_MEM_MAX_CANDIDATES];
  uint32_t n = 0;
  if (cut.end <= cut.base) return count;
  for (uint32_t i = 0; i < count; i++) {
    if (cut.end <= arr[i].base || cut.base >= arr[i].end) {
      if (n < cap) out[n++] = arr[i];
      continue;
    }
    if (cut.base > arr[i].base && n < cap) {
      out[n].base = arr[i].base;
      out[n].end  = cut.base;
      n++;
    }
    if (cut.end < arr[i].end && n < cap) {
      out[n].base = cut.end;
      out[n].end  = arr[i].end;
      n++;
    }
  }
  for (uint32_t i = 0; i < n; i++) arr[i] = out[i];
  return n;
}

static inline uint32_t
qcom_sort_and_merge(qcom_phys_range_t *arr, uint32_t count)
{
  if (count <= 1) return count;
  for (uint32_t i = 1; i < count; i++) {
    qcom_phys_range_t key = arr[i];
    uint32_t j = i;
    while (j > 0 && arr[j - 1].base > key.base) {
      arr[j] = arr[j - 1];
      j--;
    }
    arr[j] = key;
  }
  uint32_t out = 0;
  for (uint32_t i = 0; i < count; i++) {
    if (out > 0 && arr[i].base <= arr[out - 1].end) {
      if (arr[i].end > arr[out - 1].end) arr[out - 1].end = arr[i].end;
    } else {
      arr[out++] = arr[i];
    }
  }
  return out;
}

// Plan safe candidate outside runs from DarwinBoot table minus kept/main/policy/OAS bounds.
static inline void
qcom_plan_outside_memory(
    const qcom_mem_config_t *cfg,
    const qcom_phys_range_t *candidates, uint32_t cand_count,
    const qcom_phys_range_t *kept, uint32_t kept_count,
    qcom_mem_plan_t *plan)
{
  plan->count = 0;
  plan->low32_pool.base = 0;
  plan->low32_pool.end  = 0;

  if (!cfg || cfg->policy == QCOM_MEM_POLICY_OFF) {
    return;
  }

  uint64_t pa_limit = (cfg->max_pa_bits >= 32 && cfg->max_pa_bits < 52)
                          ? (1ULL << cfg->max_pa_bits)
                          : (1ULL << 36);

  uint32_t n = 0;
  for (uint32_t i = 0; i < cand_count && n < QCOM_MEM_MAX_CANDIDATES; i++) {
    uint64_t b = candidates[i].base;
    uint64_t e = candidates[i].end;
    if (e <= b || b >= pa_limit) continue;
    if (e > pa_limit) e = pa_limit;
    if (cfg->policy == QCOM_MEM_POLICY_HIGH_ONLY) {
      if (e <= QCOM_MEM_LOW4G_LIMIT) continue;
      if (b < QCOM_MEM_LOW4G_LIMIT) b = QCOM_MEM_LOW4G_LIMIT;
    }
    b = qcom_align_up(b, QCOM_EXTMEM_PAGE_SIZE);
    e = qcom_align_down(e, QCOM_EXTMEM_PAGE_SIZE);
    if (e > b) {
      plan->runs[n].base = b;
      plan->runs[n].end  = e;
      n++;
    }
  }

  // Subtract main window so we never double-adopt kernel-managed pages.
  if (cfg->main_window_end > cfg->main_window_base) {
    qcom_phys_range_t main_win = { cfg->main_window_base, cfg->main_window_end };
    n = qcom_subtract_one(plan->runs, n, QCOM_MEM_MAX_CANDIDATES, main_win);
  }

  // Subtract board kept/reserved ranges.
  for (uint32_t i = 0; i < kept_count; i++) {
    qcom_phys_range_t cut = {
      qcom_align_down(kept[i].base, QCOM_EXTMEM_PAGE_SIZE),
      qcom_align_up(kept[i].end, QCOM_EXTMEM_PAGE_SIZE),
    };
    n = qcom_subtract_one(plan->runs, n, QCOM_MEM_MAX_CANDIDATES, cut);
  }

  n = qcom_sort_and_merge(plan->runs, n);

  // Optional <4G DMA pool reservation for legacy 32-bit peripherals.
  if (cfg->low32_dma_reserve > 0) {
    uint64_t want = qcom_align_up(cfg->low32_dma_reserve, QCOM_EXTMEM_PAGE_SIZE);
    for (uint32_t i = 0; i < n; i++) {
      if (plan->runs[i].end <= QCOM_MEM_LOW4G_LIMIT &&
          (plan->runs[i].end - plan->runs[i].base) >= want) {
        plan->low32_pool.base = plan->runs[i].base;
        plan->low32_pool.end  = plan->runs[i].base + want;
        plan->runs[i].base   += want;
        break;
      }
    }
  }

  // Drop empty or tiny (< 64 KiB) fragments.
  uint32_t final_n = 0;
  for (uint32_t i = 0; i < n; i++) {
    if (plan->runs[i].end > plan->runs[i].base &&
        (plan->runs[i].end - plan->runs[i].base) >= (64ULL << 10)) {
      plan->runs[final_n++] = plan->runs[i];
    }
  }
  // Sort descending by size so largest contiguous high-RAM banks adopt first
  // and occupy runs[0..1] for fastest O(1) L1-cache-hot lookup.
  for (uint32_t i = 1; i < final_n; i++) {
    qcom_phys_range_t key = plan->runs[i];
    uint64_t key_sz = key.end - key.base;
    uint32_t j = i;
    while (j > 0 && (plan->runs[j - 1].end - plan->runs[j - 1].base) < key_sz) {
      plan->runs[j] = plan->runs[j - 1];
      j--;
    }
    plan->runs[j] = key;
  }
  plan->count = final_n;
}

// Fault-resilient probe & publish engine:
// Walks each planned run in 2 MiB-aligned chunks. If a Gunyah/TZ synchronous
// external abort hits inside a chunk, salvages the clean prefix, skips the
// faulting region with exponential backoff to avoid slow page-by-page faulting,
// and continues with the remainder.
static inline void
qcom_probe_and_adopt(
    const qcom_mem_plan_t *plan,
    qcom_probe_fn_t probe_fn,
    qcom_publish_fn_t publish_fn,
    void *ctx,
    kern_extmem_stats_t *stats)
{
  stats->adopted_bytes        = 0;
  stats->refused_bytes        = 0;
  stats->low32_reserved_bytes = plan->low32_pool.end - plan->low32_pool.base;
  stats->run_count            = 0;
  stats->l2_block_count       = 0;
  stats->l3_page_count        = 0;

  for (uint32_t i = 0; i < plan->count; i++) {
    uint64_t cursor = plan->runs[i].base;
    uint64_t end    = plan->runs[i].end;
    uint64_t clean_start = 0;
    bool     in_clean    = false;

    while (cursor < end) {
      // Align chunk end to next 2 MiB boundary (or end) for fast batch probing.
      uint64_t next_2m = qcom_align_down(cursor, QCOM_EXTMEM_BLOCK_2M) + QCOM_EXTMEM_BLOCK_2M;
      uint64_t chunk_end = (next_2m < end) ? next_2m : end;
      uint64_t fault_pa = 0;

      if (probe_fn(cursor, chunk_end, &fault_pa, ctx) == 0) {
        if (!in_clean) {
          clean_start = cursor;
          in_clean = true;
        }
        cursor = chunk_end;
      } else {
        // Fault inside [cursor, chunk_end) at fault_pa.
        if (fault_pa < cursor || fault_pa >= chunk_end) {
          fault_pa = cursor;
        }
        if (fault_pa > cursor) {
          if (!in_clean) {
            clean_start = cursor;
            in_clean = true;
          }
          // Flush clean region [clean_start, fault_pa) before skipping fault.
          uint32_t l2 = 0;
          if (publish_fn(clean_start, fault_pa, &l2, ctx) == 0) {
            stats->adopted_bytes  += (fault_pa - clean_start);
            stats->run_count      += 1;
            stats->l2_block_count += l2;
            uint64_t l2_bytes = (uint64_t)l2 * QCOM_EXTMEM_BLOCK_2M;
            if (fault_pa - clean_start > l2_bytes) {
              stats->l3_page_count += (uint32_t)(((fault_pa - clean_start) - l2_bytes) >> 12);
            }
          } else {
            stats->refused_bytes += (fault_pa - clean_start);
          }
          in_clean = false;
        } else if (in_clean) {
          uint32_t l2 = 0;
          if (publish_fn(clean_start, cursor, &l2, ctx) == 0) {
            stats->adopted_bytes  += (cursor - clean_start);
            stats->run_count      += 1;
            stats->l2_block_count += l2;
            uint64_t l2_bytes = (uint64_t)l2 * QCOM_EXTMEM_BLOCK_2M;
            if (cursor - clean_start > l2_bytes) {
              stats->l3_page_count += (uint32_t)(((cursor - clean_start) - l2_bytes) >> 12);
            }
          } else {
            stats->refused_bytes += (cursor - clean_start);
          }
          in_clean = false;
        }

        // Skip the faulting 4 KiB page (if fault is at start of a 2 MiB block,
        // probe the end of the 2 MiB block first; if also faulting, skip the whole 2 MiB block).
        uint64_t skip_end = fault_pa + QCOM_EXTMEM_PAGE_SIZE;
        if (fault_pa == cursor && (chunk_end - cursor) >= QCOM_EXTMEM_BLOCK_2M) {
          uint64_t tail_fault = 0;
          if (probe_fn(chunk_end - QCOM_EXTMEM_PAGE_SIZE, chunk_end, &tail_fault, ctx) != 0) {
            skip_end = chunk_end;
          }
        }
        stats->refused_bytes += (skip_end - fault_pa);
        cursor = skip_end;
      }
    }

    if (in_clean && end > clean_start) {
      uint32_t l2 = 0;
      if (publish_fn(clean_start, end, &l2, ctx) == 0) {
        stats->adopted_bytes  += (end - clean_start);
        stats->run_count      += 1;
        stats->l2_block_count += l2;
        uint64_t l2_bytes = (uint64_t)l2 * QCOM_EXTMEM_BLOCK_2M;
        if (end - clean_start > l2_bytes) {
          stats->l3_page_count += (uint32_t)(((end - clean_start) - l2_bytes) >> 12);
        }
      } else {
        stats->refused_bytes += (end - clean_start);
      }
    }
  }
}

#ifdef __cplusplus
}
#endif

#endif // QCOM_MEMORY_PLANNER_H
