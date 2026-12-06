// SPDX-License-Identifier: BSD-2-Clause
// Host ASan/UBSan test suite for QcomMemorySetup (Gate P3).

#include <assert.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <vector>

#include "../include/QcomExtMemKpi.h"
#include "../include/QcomMemoryPlanner.h"

namespace {

constexpr uint64_t MIB = 1ULL << 20;
constexpr uint64_t GIB = 1ULL << 30;

struct MockVm {
  std::vector<qcom_phys_range_t> fault_zones;
  kern_extmem_run_t runs[QCOM_EXTMEM_MAX_RUNS];
  uint32_t run_count = 0;
  uint32_t next_pai = (6ULL << 30) >> 12;  // Main 6 GiB window uses [0..1572864)
  uint64_t next_va  = 0xFFFFFFE000000000ULL;
  std::vector<std::vector<uint8_t>> page_slices;

  static constexpr size_t kMockVmPageSize = 48;  // sizeof(struct vm_page)
};

int mockProbe(uint64_t base, uint64_t end, uint64_t *first_fault_pa, void *ctx) {
  auto *vm = static_cast<MockVm *>(ctx);
  uint64_t earliest = UINT64_MAX;
  for (const auto &fz : vm->fault_zones) {
    if (fz.end <= base || fz.base >= end) continue;
    uint64_t hit = (fz.base > base) ? fz.base : base;
    if (hit < earliest) earliest = hit;
  }
  if (earliest != UINT64_MAX) {
    *first_fault_pa = earliest;
    return -1;
  }
  return 0;
}

int mockPublish(uint64_t base, uint64_t end, uint32_t *l2_blocks_out, void *ctx) {
  auto *vm = static_cast<MockVm *>(ctx);
  if (vm->run_count >= QCOM_EXTMEM_MAX_RUNS) return -1;

  uint64_t b2 = qcom_align_up(base, QCOM_EXTMEM_BLOCK_2M);
  uint64_t e2 = qcom_align_down(end, QCOM_EXTMEM_BLOCK_2M);
  uint32_t l2 = (e2 > b2) ? static_cast<uint32_t>((e2 - b2) / QCOM_EXTMEM_BLOCK_2M) : 0;
  *l2_blocks_out = l2;

  uint32_t npages = static_cast<uint32_t>((end - base) >> 12);
  // Allocate small mock slice for lookup verification on boundary pages.
  vm->page_slices.emplace_back(static_cast<size_t>(npages) > 4096 ? 4096 * MockVm::kMockVmPageSize
                                                                   : static_cast<size_t>(npages) * MockVm::kMockVmPageSize,
                               0);
  kern_extmem_run_t &r = vm->runs[vm->run_count++];
  r.pa_base        = base;
  r.pa_end         = end;
  r.va_base        = vm->next_va;
  r.pai_base       = vm->next_pai;
  r.flags          = QCOM_EXTMEM_FLAG_VALID | (l2 ? QCOM_EXTMEM_FLAG_L2_MAP : 0) |
                     (base >= QCOM_MEM_LOW4G_LIMIT ? QCOM_EXTMEM_FLAG_HIGH_PA : 0);
  r.vm_pages_slice = vm->page_slices.back().data();

  vm->next_pai += npages;
  vm->next_va  -= qcom_align_up(end - base, QCOM_EXTMEM_BLOCK_2M);
  return 0;
}

void testNt01Full16GAndBidirectionalO1Lookup() {
  qcom_mem_config_t cfg = {
    .policy            = QCOM_MEM_POLICY_ALL_AVAILABLE,
    .max_pa_bits       = 36,
    .main_window_base  = 0x8C0004000ULL,
    .main_window_end   = 0xA40004000ULL,
    .low32_dma_reserve = 0,
  };
  qcom_phys_range_t cands[] = {
    { 0x0A2000000ULL, 0x0D7E00000ULL },  // 862 MiB low (<4G)
    { 0x880000000ULL, 0x8AF700000ULL },  // 759 MiB mid-high
    { 0x8B0000000ULL, 0x8B8F00000ULL },  // 143 MiB mid-high
    { 0xA40010000ULL, 0xC00000000ULL },  // 7167.9 MiB upper-high (> main_window_end!)
  };
  qcom_phys_range_t kept[] = {
    { 0x0D7F80000ULL, 0x0D8000000ULL },  // NT01 Guard/RAMCON
  };

  qcom_mem_plan_t plan;
  qcom_plan_outside_memory(&cfg, cands, 4, kept, 1, &plan);
  assert(plan.count == 4);

  MockVm vm;
  kern_extmem_stats_t stats;
  qcom_probe_and_adopt(&plan, mockProbe, mockPublish, &vm, &stats);

  assert(stats.refused_bytes == 0);
  assert(stats.run_count == 4);
  // 6 GiB main + >8.7 GiB adopted = >14.7 GiB total
  assert(stats.adopted_bytes > 8700ULL * MIB);
  // Verify >99% 2 MiB L2 block mapping
  assert(stats.l2_block_count >= 4350);

  // Verify bidirectional O(1) lookup: BOTH below vm_first_phys and above vm_last_phys!
  assert(kern_extmem_pa_valid(vm.runs, vm.run_count, 0x0A2000000ULL));
  assert(kern_extmem_pa_valid(vm.runs, vm.run_count, 0x880000000ULL));
  assert(kern_extmem_pa_valid(vm.runs, vm.run_count, 0xBFFFFF000ULL));
  assert(!kern_extmem_pa_valid(vm.runs, vm.run_count, 0x8C0004000ULL));  // inside main window
  assert(!kern_extmem_pa_valid(vm.runs, vm.run_count, 0x080000000ULL));  // TZ/Gunyah

  uint32_t pai_low  = kern_extmem_pa_index(vm.runs, vm.run_count, 0x0A2001000ULL);
  uint32_t pai_high = kern_extmem_pa_index(vm.runs, vm.run_count, 0xB00002000ULL);
  assert(kern_extmem_pai_to_pa(vm.runs, vm.run_count, pai_low) == 0x0A2001000ULL);
  assert(kern_extmem_pai_to_pa(vm.runs, vm.run_count, pai_high) == 0xB00002000ULL);

  // O(1) vm_page slice lookup on first page of upper-high run
  void *vp0 = kern_extmem_vm_page_lookup(vm.runs, vm.run_count, 0xA40010000ULL, MockVm::kMockVmPageSize);
  void *vp1 = kern_extmem_vm_page_lookup(vm.runs, vm.run_count, 0xA40011000ULL, MockVm::kMockVmPageSize);
  assert(vp0 != nullptr && vp1 == static_cast<uint8_t *>(vp0) + MockVm::kMockVmPageSize);
}

void testGunyahFaultBisectionAndSalvage() {
  qcom_mem_config_t cfg = {
    .policy            = QCOM_MEM_POLICY_ALL_AVAILABLE,
    .max_pa_bits       = 36,
    .main_window_base  = 0x8C0004000ULL,
    .main_window_end   = 0xA40004000ULL,
    .low32_dma_reserve = 64ULL * MIB,
  };
  qcom_phys_range_t cands[] = {
    { 0x0B0000000ULL, 0x0D0000000ULL },  // 512 MiB low (first 64M carved for low32 DMA pool)
    { 0x0E6000000ULL, 0x0FF800000ULL },  // post-hwfence + trust_ui_vm + oem_vm
  };
  qcom_mem_plan_t plan;
  qcom_plan_outside_memory(&cfg, cands, 2, nullptr, 0, &plan);
  assert(plan.low32_pool.base == 0x0B0000000ULL);
  assert(plan.low32_pool.end  == 0x0B4000000ULL);

  MockVm vm;
  // Simulate Gunyah locking a single 4 KiB page inside 0x0B4000000..0x0D0000000
  // AND locking the entire 144 MiB trust_ui_vm + oem_vm region at 0x0F3800000..0x0FC800000.
  vm.fault_zones.push_back({ 0x0B8004000ULL, 0x0B8005000ULL });
  vm.fault_zones.push_back({ 0x0F3800000ULL, 0x0FC800000ULL });

  kern_extmem_stats_t stats;
  qcom_probe_and_adopt(&plan, mockProbe, mockPublish, &vm, &stats);

  assert(stats.low32_reserved_bytes == 64ULL * MIB);
  assert(stats.refused_bytes == (144ULL * MIB + 4096ULL));
  // Clean pages before and after both faults must be salvaged!
  uint64_t expected_adopted = (448ULL * MIB - 4096ULL) + (0x0FF800000ULL - 0x0E6000000ULL - 144ULL * MIB);
  assert(stats.adopted_bytes == expected_adopted);
  assert(!kern_extmem_pa_valid(vm.runs, vm.run_count, 0x0B8004000ULL));
  assert(kern_extmem_pa_valid(vm.runs, vm.run_count, 0x0B8003000ULL));
  assert(kern_extmem_pa_valid(vm.runs, vm.run_count, 0x0B8005000ULL));
  assert(!kern_extmem_pa_valid(vm.runs, vm.run_count, 0x0F3800000ULL));
}

void testPoliciesOasClippingAndCompressorCap() {
  // 24 GiB device extending above 36-bit (64 GiB) -> clipped at 0x1000000000
  qcom_mem_config_t cfg = {
    .policy            = QCOM_MEM_POLICY_HIGH_ONLY,
    .max_pa_bits       = 36,
    .main_window_base  = 0x8C0004000ULL,
    .main_window_end   = 0xA40004000ULL,
    .low32_dma_reserve = 0,
  };
  qcom_phys_range_t cands[] = {
    { 0x0A2000000ULL, 0x0D7E00000ULL },
    { 0xA40010000ULL, 0x1100000000ULL },
  };
  qcom_mem_plan_t plan;
  qcom_plan_outside_memory(&cfg, cands, 2, nullptr, 0, &plan);
  assert(plan.count == 1);
  assert(plan.runs[0].base == 0xA40010000ULL);
  assert(plan.runs[0].end  == 0x1000000000ULL);

  // Policy OFF (qcom-memsetup=0) -> zero adopted
  cfg.policy = QCOM_MEM_POLICY_OFF;
  qcom_plan_outside_memory(&cfg, cands, 2, nullptr, 0, &plan);
  assert(plan.count == 0);

  // Compressor VA cap under -UARM_LARGE_MEMORY
  assert(qcom_compute_compressor_va_cap(15ULL * GIB, false) == 4ULL * GIB);
  assert(qcom_compute_compressor_va_cap(3ULL * GIB, false)  == 3ULL * GIB);
  assert(qcom_compute_compressor_va_cap(15ULL * GIB, true)  == 15ULL * GIB);
}

}  // namespace

int main() {
  testNt01Full16GAndBidirectionalO1Lookup();
  testGunyahFaultBisectionAndSalvage();
  testPoliciesOasClippingAndCompressorCap();
  printf("PASS: QcomMemorySetup ASan/UBSan suite (NT01 16G, O(1) bidirectional lookup, Gunyah fault bisection, 24G OAS clip, compressor VA cap)\n");
  return 0;
}
