// SPDX-License-Identifier: BSD-2-Clause
// QcomMemorySetup: Standalone Qualcomm external physical memory adoption driver.
//
// Runs in EARLY_BOOT using SecureDT (no IOKit/gIODTPlane dependency so it is
// safe before bsd_init / PE_init_iokit). Reads /chosen/darwinboot-memory-outside
// and board policy, runs QcomMemoryPlanner + Gunyah/TZ fault-resilient probing,
// and publishes verified runs via the thin XNU kern_extmem_* KPI.
//
// Emergency fallback: boot-arg `qcom-memsetup=0` disables adoption cleanly.

#include <stdint.h>
#include <stddef.h>
#include <string.h>

#include "include/QcomExtMemKpi.h"
#include "include/QcomMemoryPlanner.h"

extern "C" {
typedef void *DTEntry;
int  SecureDTLookupEntry(const DTEntry searchPoint, const char *pathName, DTEntry *foundEntry);
int  SecureDTGetProperty(const DTEntry entry, const char *propertyName, void const **propertyValue, unsigned int *propertySize);
int  PE_parse_boot_argn(const char *arg_string, void *arg_ptr, int max_arg);
int  printf(const char *fmt, ...);
void kprintf(const char *fmt, ...);
uint64_t mach_absolute_time(void);
void absolutetime_to_nanoseconds(uint64_t abstime, uint64_t *result);

extern uint64_t max_mem;

volatile uint64_t qcom_memsetup_adopted_bytes = 0;
volatile uint64_t qcom_memsetup_refused_bytes = 0;
volatile uint32_t qcom_memsetup_l2_blocks     = 0;
volatile uint32_t qcom_memsetup_runs          = 0;
volatile uint32_t qcom_memsetup_probe_us      = 0;
}

static constexpr int kDTSuccess = 1;  // XNU pexpert/device_tree.h: kSuccess == 1

static uint32_t
readPairsDT(DTEntry chosen, const char *prop, qcom_phys_range_t *out, uint32_t cap)
{
  const void *raw = nullptr;
  unsigned int len = 0;
  if (SecureDTGetProperty(chosen, prop, &raw, &len) != kDTSuccess || !raw || len < 16) {
    return 0;
  }
  const uint8_t *bytes = static_cast<const uint8_t *>(raw);
  uint32_t count = 0;
  for (uint32_t off = 0; off + 16 <= len && count < cap; off += 16) {
    uint64_t base = 0, size = 0;
    memcpy(&base, bytes + off, 8);
    memcpy(&size, bytes + off + 8, 8);
    if (size == 0 || base + size <= base) continue;
    out[count].base = base;
    out[count].end  = base + size;
    count++;
  }
  return count;
}

static uint32_t
readU32DT(DTEntry chosen, const char *prop, uint32_t fallback)
{
  const void *raw = nullptr;
  unsigned int len = 0;
  if (SecureDTGetProperty(chosen, prop, &raw, &len) != kDTSuccess || !raw || len < 4) {
    return fallback;
  }
  uint32_t v = fallback;
  memcpy(&v, raw, 4);
  return v;
}

static int
kpiProbeBridge(uint64_t base, uint64_t end, uint64_t *first_fault_pa, void *)
{
  if (!kern_extmem_probe_range) return -1;
  return kern_extmem_probe_range(base, end, first_fault_pa);
}

static int
kpiPublishBridge(uint64_t base, uint64_t end, uint32_t *l2_blocks_out, void *)
{
  if (!kern_extmem_publish_run) return -1;
  return kern_extmem_publish_run(base, end, l2_blocks_out);
}

extern "C" void
qcom_memory_setup_init(uint64_t main_window_base, uint64_t main_window_size)
{
  uint32_t enable = 1;
  PE_parse_boot_argn("qcom-memsetup", &enable, sizeof(enable));
  if (!enable) {
    printf("QcomMemorySetup: disabled by boot-arg qcom-memsetup=0\n");
    return;
  }

  if (!kern_extmem_probe_range || !kern_extmem_publish_run) {
    printf("QcomMemorySetup: kernel extmem KPI not present; skipping\n");
    return;
  }

  DTEntry chosen = nullptr;
  if (SecureDTLookupEntry(nullptr, "/chosen", &chosen) != kDTSuccess || !chosen) {
    printf("QcomMemorySetup: /chosen not found in SecureDT\n");
    return;
  }

  qcom_phys_range_t cands[QCOM_MEM_MAX_CANDIDATES];
  qcom_phys_range_t kept[QCOM_MEM_MAX_CANDIDATES];
  uint32_t cand_count = readPairsDT(chosen, "darwinboot-memory-outside", cands, QCOM_MEM_MAX_CANDIDATES);
  uint32_t kept_count = readPairsDT(chosen, "darwinboot-memory-outside-kept", kept, QCOM_MEM_MAX_CANDIDATES);

  qcom_mem_config_t cfg;
  cfg.policy            = static_cast<qcom_mem_policy_t>(readU32DT(chosen, "qcom-memsetup-policy", QCOM_MEM_POLICY_ALL_AVAILABLE));
  cfg.max_pa_bits       = readU32DT(chosen, "qcom-memsetup-max-pa-bits", 36);
  cfg.main_window_base  = main_window_base;
  cfg.main_window_end   = main_window_base + main_window_size;
  cfg.low32_dma_reserve = static_cast<uint64_t>(readU32DT(chosen, "qcom-memsetup-low32-mib", 0)) << 20;

  if (cand_count == 0) {
    printf("QcomMemorySetup: no /chosen/darwinboot-memory-outside runs\n");
    return;
  }

  qcom_mem_plan_t plan;
  qcom_plan_outside_memory(&cfg, cands, cand_count, kept, kept_count, &plan);

  uint64_t t0 = mach_absolute_time();
  kern_extmem_stats_t stats;
  memset(&stats, 0, sizeof(stats));
  qcom_probe_and_adopt(&plan, kpiProbeBridge, kpiPublishBridge, nullptr, &stats);
  uint64_t t1 = mach_absolute_time();
  uint64_t ns = 0;
  absolutetime_to_nanoseconds(t1 - t0, &ns);
  uint32_t probe_us = static_cast<uint32_t>(ns / 1000ULL);

  qcom_memsetup_adopted_bytes = stats.adopted_bytes;
  qcom_memsetup_refused_bytes = stats.refused_bytes;
  qcom_memsetup_l2_blocks     = stats.l2_block_count;
  qcom_memsetup_runs          = stats.run_count;
  qcom_memsetup_probe_us      = probe_us;

  printf("QcomMemorySetup: adopted %llu MiB (%u runs, %u x 2M L2 blocks, %u x 4K pages), refused %llu MiB, probe_us=%u, hw.memsize=%llu MiB\n",
         (unsigned long long)(stats.adopted_bytes >> 20),
         stats.run_count,
         stats.l2_block_count,
         stats.l3_page_count,
         (unsigned long long)(stats.refused_bytes >> 20),
         probe_us,
         (unsigned long long)(max_mem >> 20));
}
