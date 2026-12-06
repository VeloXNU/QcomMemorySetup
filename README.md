# QcomMemorySetup

Generic Qualcomm external physical DRAM discovery and adoption kit for 4 KiB XNU ports (`SM8250` / `SM8550` / `SM8650` / `SM8750`).

Unlocks full physical RAM (e.g. `6,144 MiB` → `14,211 MiB` on a 16 GiB SM8650 tablet) by reclaiming Android dynamic CMA regions and safely bisecting around Gunyah/TrustZone-protected ranges, without needing `-UARM_LARGE_MEMORY` compromises.

## Repository Layout

| Directory | Component | Purpose |
| :--- | :--- | :--- |
| `probe/` | `qcom-memprobe-android.sh`, `qcom-memsetup-probe.py` | Zero-dependency Android capture script + host planner emitting `memory_setup.toml` & `MEMORY-MAP.md` |
| `uefi/QcomMemorySetupDxe/` | `QcomMemorySetupDxe.{c,inf}` | Generic Mu/UEFI DXE exporting safe `/chosen/darwinboot-memory-outside*` ranges |
| `xnu/` | `stage-qcom-extmem-xnu.py` | Thin SoC-agnostic XNU KPI patcher (`QcomExtMemKpi`) |
| `driver/` | `QcomMemorySetup.cpp`, `include/`, `tests/` | Kernel adoption extension + L1-resident O(1) `kern_extmem_run_t[8]` lookup + ASan/UBSan host tests |
| `tests/` | `test_qcom_memsetup_probe.py` | Automated regression suite for the Android script and planner |
| `docs/` | `DESIGN.zh.md` | Detailed architecture, memory ledger, and validation notes (Chinese) |

## Quickstart & Offline Verification

### 1. Capture Memory Layout on a Rooted Android Device

```sh
adb push probe/qcom-memprobe-android.sh /data/local/tmp/
adb shell su -c "sh /data/local/tmp/qcom-memprobe-android.sh /sdcard/qcom-memprobe"
adb pull /sdcard/qcom-memprobe ./capture
python3 probe/qcom-memsetup-probe.py --from-capture ./capture --out-dir ./out
```

Or try the built-in synthetic SM8550 12 GiB fixture immediately:

```sh
python3 probe/qcom-memsetup-probe.py --from-sheng-fixture --json
```

### 2. Run Host Tests

```sh
# Python probe tests
python3 -m unittest discover -s tests -v

# C++ driver ASan + UBSan tests
clang++ -std=c++17 -O1 -g -Wall -Wextra -Werror \
  -fsanitize=address,undefined -Idriver/include \
  driver/tests/test_qcom_memory_setup.cpp -o /tmp/test_qcom_memory_setup
/tmp/test_qcom_memory_setup
```

## License

`BSD-2-Clause-Patent` — see [LICENSE](LICENSE).
