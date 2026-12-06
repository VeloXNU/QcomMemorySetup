# QcomMemorySetup

Generic Qualcomm external physical memory adoption extension for 4 KiB XNU ports (`SM8250`/`SM8550`/`SM8650`/`SM8750`).

## Architecture

- **`include/QcomExtMemKpi.h`**: Thin SoC-agnostic XNU KPI contract + L1-cache-resident bidirectional `kern_extmem_run_t[8]` lookup helpers (`pa_valid`, `pa_index`, `pai_to_pa`, O(1) `vm_page_lookup`).
- **`include/QcomMemoryPlanner.h`**: Policy filtering (`all-available` / `high-only` / `off`), `max_pa_bits` OAS clipping, board reservation subtraction, optional `<4G` DMA pool carving, Gunyah/TZ fault-resilient 2 MiB/4 KiB bisection engine, and `-UARM_LARGE_MEMORY` `vm_compressor` VA ceiling helper.
- **`QcomMemorySetup.cpp`**: Kernel extension entry (`qcom_memory_setup_init`) reading `/chosen/darwinboot-memory-outside*` and `qcom-memsetup=0` emergency fallback.
- **`tests/test_qcom_memory_setup.cpp`**: Host ASan/UBSan test suite covering NT01 16 GiB, 24 GiB OAS clipping, Gunyah/TZ fault bisection, O(1) bidirectional lookup, and compressor VA capping.

See `docs/09-QCOM-MEMORY-SETUP.zh.md` for full design documentation.
