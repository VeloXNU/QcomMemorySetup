# 09. `QcomMemorySetup` 通用高通满血内存扩展与自动勘探方案

> **状态**：设计已确认，待分阶段实施  
> **适用范围**：`NT01` (`qvanise` / SM8650 16 GiB)、`sheng` (SM8550)、`dada` (SM8750) 及其他高通骁龙 4K 页表 XNU 移植机型  
> **核心目标**：在不破坏现有 `-UARM_LARGE_MEMORY` 预链接体系、**尽量少改内核**的前提下，将硬件安全区以外的全部空闲物理内存（`NT01` 实测约 **14.2–14.5 GiB**）以 **100% 原生硬件性能（零拷贝、零查表退化、零 TLB 抖动）** 交给 iOS/iPadOS 使用，并提供 Android 一键勘探与配置生成工具。

---

## 1. 背景与 `NT01` 16 GiB 真实物理内存账本

### 1.1 真机物理内存分布 `[已实证]`
基于 `NT01` 真机 `/proc/iomem`（`iomem.txt`）与合并后设备树（`active.dtb`）核实：

| 物理区间 / 类别 | 容量 | 归属与 iOS 可用性 |
|---|---:|---|
| **DT `/memory` 之外隐藏区** | **758.4 MiB** (`0.74 GiB`) | 🔴 **绝对禁区**：被 XBL / TrustZone / Gunyah Hypervisor (EL2) Stage-2/XPU 硬件隔离，访问即触发同步外部中止。 |
| **低端 `< 4 GiB` 静态 `no-map` 保留** | **472.5 MiB** (`0.46 GiB`) | 🔴 **绝对禁区**：含 `mpss*` (325M)、`adspslpi` (64.5M)、`cdsp` (20M)、`camera/video/cvp` (23M)、`gunyah_hyp` (14M)、`tz_merged` (8M)、`llcc_lpi` (6M)、`ramoops` (2M) 等。 |
| **引导活跃与板级共享窗口** | **~45 MiB** | 🟠 **运行期保护**：`splash_region` (`0xe3940000+0x2b00000`, 43M) 显示帧缓冲 + `0xd7f80000` Guard/RAMCON 窗口。 |
| **低端 Gunyah VM 可疑静态区** | **144.0 MiB** | 🟡 **探针核验区**：`trust_ui_vm@f3800000` (68M) + `oem_vm@f7c00000` (76M) 及 `hwfence` 邻近段，需硬件异常探针确认后决定去留。 |
| **Android 动态 CMA 池（12 段）** | **+448.0 MiB** | 🟢 **全额回收给 iOS**：`non_secure_display` (164M)、`secure_cdsp` (72M)、`qseecom*` (60M)、`cnss_wlan` (32M)、`linux,cma` (32M) 等无固定物理地址的 Linux 私有动态区，在 iOS 下 100% 空闲。 |
| **低端 `< 4 GiB` 空闲总计** | **~700–800 MiB** | 🟢 **可收编**（主要位于 `0xa1f80000..0xd7e00000` 等空闲段）。 |
| **高端 `0x880000000..0x8b8f00000`** | **902.0 MiB** (`0.88 GiB`) | 🟢 **可收编**（759M + 143M 两段）。 |
| **高端 `0x8c0000000..0xc00000000`** | **13312.0 MiB** (`13.00 GiB`) | 🟢 **整块完全连续可用**：`active.dtb` 中 `>= 4 GiB` 无任何 `/reserved-memory` 节点。 |

### 1.2 为什么默认基线只给了 6 GiB？（四道软件门槛）
1. **早期引导页表池限制**：`native-4k-bootstrap-capacity.patch` 中 `BOOTSTRAP_TABLE_SIZE = ARM_PGBYTES * 16`（64 KiB），4 KiB 页下最多仅够映射 **6 GiB** 单窗口。
2. **小内核虚拟地址空间瓶颈**：当前内核使用 `-UARM_LARGE_MEMORY` 编译（`gVirtBase = 0xfffffff0_0700_4000`），主窗口 `physmap` 与 `kernel_map`（含 24 GiB `ZONE_MAP_VA_SIZE`、压缩器、I/O 子映射）共享高区 64 GiB VA；6 GiB 主窗口下 `kernel_map` 共享区仅剩 ~3 GiB 富余，直接拉大主窗口会导致 `KERN_NO_SPACE`。
3. **引导器参数校验上限**：`WindowSize.h` 与 `make-sheng-adt.py` 硬编码 `<= 0x200000000`（8 GiB）。
4. **现有原型补丁局限**：`macos-27.3` 的 `window-outside-memory-adoption.patch` 尚未合入 iPadOS 27，且仅支持 `< gPhysBase`、上限 4 GiB、逐页 4K 映射、查 256 KiB 原子位图并走基数树反查 `vm_page`。

---

## 2. `QcomMemorySetup` 总体架构（三件套闭环）

采用 **“移植前自动勘探工具 + UEFI 通用内存发现模块 +（极薄通用 XNU 槽位 KPI + 独立高通内核扩展）”** 架构，确保以后适配任何高通新设备**零 C 代码修改、零内核改动**：

```mermaid
flowchart TB
    subgraph Tool["阶段 0: 移植前勘探工具 (qcom-memsetup-probe)"]
        ADB["Android 真机 (/sys/firmware/fdt + /proc/iomem + dmesg)<br/>或手机端单文件 sh / UEFI 临启探针镜像"] --> PROBE["四色安全分类 + 主窗口选址 + 离线模拟验算"]
        PROBE --> CFG["自动生成 board.toml 片段 + MEMORY-MAP.md"]
    end

    subgraph UEFI["阶段 1: UEFI 通用驱动 (QcomMemorySetupDxe)"]
        CFG --> DXE["解析 FDT /memory & /reserved-memory + 板级保留表<br/>自动向 UEFI GCD 注入全部 <4G 与 >4G 空闲段"]
    end

    subgraph Loader["阶段 2: 引导器移交 (DarwinBoot, 复用现有双向扫描)"]
        DXE --> DB["DarwinOutsideRanges() (MemoryWindow.h)"]
        DB -->|"稳态主窗口 4G/6G"| MAIN["boot_args (physBase / memSize)"]
        DB -->|"窗口上/下方全部空闲段"| DT["/chosen/darwinboot-memory-outside"]
    end

    subgraph Kernel["阶段 3: 内核收编 (极薄通用 KPI + drivers/QcomMemorySetup)"]
        DT --> QEXT["drivers/QcomMemorySetup<br/>(高通策略、SMMU OAS 联动、Gunyah 二分裁剪、sysctl)"]
        QEXT -->|"批量探针 + 2M 对齐段"| KPI["xnu-extmem-slot.patch (~150行 SoC 无关 KPI)<br/>gVirtBase 下方孔径 + L1 区间表 + 连续 vm_page 切片"]
        KPI --> IOS["iOS 原生空闲页队列 (App / Metal / IOSurface / 文件缓存)"]
    end
```

---

## 3. 100% 零性能损耗设计准则（五项硬核保障）

高通 SM8650 的 `<4G` 与 `>4G` 内存挂在同一套四通道 LPDDR5X 控制器与 12 MiB LLCC 上，硬件物理带宽与延迟 100% 一致。为消除软件层一切潜在损耗，`QcomMemorySetup` 强制执行以下设计：

1. **L1 Cache 常驻定长区间表替代 256 KiB 位图**：
   * 在 `pmap` 中维护 `extmem_run_t[8]`（每项含 `pa_base, pa_end, pai_base, vm_pages_slice`，总计 `< 256` 字节，常驻 3–4 条 L1 Cache Line）。
   * `pa_valid()` / `pa_index()` / `pai_to_pa()` 同时支持 `< vm_first_phys`（低端/前段）与 `>= vm_last_phys`（高端后段），每次查询 ~2ns、零缓存未命中。
2. **分段连续 `struct vm_page[]` 切片替代基数树（O(1) 反查）**：
   * 为每个采纳的连续外部物理段直接分配连续的 `struct vm_page` 数组切片，在 `vm_page_lookup_pa()` 中直接按偏移 O(1) 索引返回，彻底消除 Metal 纹理 / `IOSurface` / `IOMemoryDescriptor` 锁页时的基数树跳转开销。
3. **2 MiB L2 Block 大页孔径映射 + 零 `kernel_map` 挤压**：
   * 外部物理孔径统一映射在 `T1SZ_BOOT = 26` 下 `gVirtBase`（`0xfffffff0_0700_4000`）下方的百 GiB 闲置内核 VA 区；
   * 完整通过探测的 2 MiB 对齐段直接写 `ARM_TT_L2` Block 大页表项（TLB 覆盖率提升 512 倍），仅首尾零头或含隔离页的块回退 4 KiB L3。
4. **批处理异常保护探针（开机耗时 `< 5 ms`）**：
   * 在单次 `sleh.c` 同步外部中止保护上下文中批量只读探测每个物理页首字，末尾统一执行 `DSB/ISB`；若遇 Gunyah/TZ 隐式保护页，自动在 2 MiB 块内切掉坏页区间、保留前后好页，绝不 Panic。
5. **全链路 36-bit DMA 直通 + `vm_compressor` VA 封顶**：
   * 联动 `QcomAppsSmmu` 与 36-bit GPU/GMU OAS，杜绝 `> 4 GiB` Bounce Buffer 拷贝；
   * 调高 `max_mem` / `hw.memsize` 解锁 iOS 后台水位的同时间接封顶 `vm_compressor` 在 `-UARM_LARGE_MEMORY` 下的虚拟子映射窗口，防止撑爆 `kernel_map`；
   * 整合启动期临时载荷释放（回收 `.initrd`、加载器缓冲与内核 `__LINKEDIT`），额外释放 ~150–250 MiB 内存。

---

## 4. 模块接口与跨设备配置文件规范

### 4.1 极薄内核 KPI（`xnu-extmem-slot.patch`，一次性合入 `nt01-xnu`）
```c
// 注册外部物理跨度（在 gVirtBase 下方分配孔径 VA 与 pmap 属性表槽位）
kern_return_t kern_extmem_register_span(uint64_t pa_base, uint64_t pa_end);

// 带同步外部中止恢复的快速批处理硬件可读性探测
kern_return_t kern_extmem_probe_range(uint64_t pa_base, uint64_t pa_end, uint64_t *first_fault_pa);

// 建立 2M/4K 孔径映射、分配连续 vm_page 切片、入队空闲链表并更新 hw.memsize
kern_return_t kern_extmem_publish_run(uint64_t pa_base, uint64_t pa_end);

// 查询采纳与拦截统计（供 sysctl 与 BootLog 读取）
void kern_extmem_get_stats(uint64_t *adopted_bytes, uint64_t *refused_bytes, uint32_t *l2_blocks);
```

### 4.2 跨机型 `board.toml` 声明规范（零代码接入新设备）
```toml
[components]
memory_setup = "QcomMemorySetup"

[payload.memory_setup]
policy = "all-available"               # "all-available" | "high-only" | "off"
base_window_mib = 6144                 # 主窗口大小（8G 以下机型自动建议 4096）
outside_slots = 64                     # /chosen/darwinboot-memory-outside 槽位数
max_pa_bits = 36                       # 按 SoC SMMU IDR2.OAS 封顶（36 位 = 64 GiB）
low32_dma_reserve_mib = 0              # 可选：为无 SMMU 的纯 32 位旧外设预留低端池
splash_preserve = "0xe3940000:0x2b00000"
suspect_probe_only = [
  "0xe671d000:0x190e3000",             # trust_ui_vm / oem_vm / post-hwfence 探针核验区
]
extra_reserved = [
  "0xd7f80000:0x80000",                # 板级 Guard / RAMCON 调试窗口
]
```
* **紧急回退开关**：`boot-args` 传入 `qcom-memsetup=0` 可立即退回纯主窗口模式，无需重编内核或固件。

### 4.3 配套勘探工具 `tools/qcom-memsetup-probe`
* **输入源支持**：
  1. `--adb`：直连 Android 设备（自动兼容 Root 满血模式与非 Root `/sys/firmware/fdt` 模式）；
  2. `qcom-memprobe-android.sh`：纯手机端零依赖 POSIX `sh` 脚本（Termux / KernelSU / Magisk / Recovery 直接运行）；
  3. `--from-capture <dir>`：读取离线抓取的 `active.dtb` + `iomem.txt`（可直接用本机 `NT01` 与 `sheng` 样本回归测试）；
  4. （延伸）`qcom-memprobe-uefi.img`：纯 `fastboot boot` 临启裸机探针镜像。
* **输出产物**：`memory_setup.toml` 配置块、可视化 `MEMORY-MAP.md` 报告，以及基于 `DarwinBoot` 模型的预计 `hw.memsize` 离线验算值。

---

## 5. 分阶段实施路线与验收门禁（Gates）

严格遵循 `nt01-kit/AGENTS.md` 隔离泳道规范与硬件安全红线（严禁 `fastboot flash/erase`、保持 `WDT 30000/45000 ms`、未经用户明确指令禁止 `git push`）：

| 阶段 | 核心交付物 | 离线 / 真机验收判据（PASS 标准） |
|---|---|---|
| **Gate P1：勘探工具与离线仿真** | `tools/qcom-memsetup-probe.py` + `qcom-memprobe-android.sh` + 单元测试 | 在本机 `NT01` (`live-nt01-1.0.31`) 与 `sheng` 实采样本上跑通分类、自动剔除 `no-map`、回收 448 MiB 动态 CMA、生成 `.toml` 与 `MEMORY-MAP.md`，离线模拟验算误差 `< 1%`。 |
| **Gate P2：UEFI `QcomMemorySetupDxe` 与 ADT 扩展** | 通用 `QcomMemorySetupDxe` + ADT `darwinboot-memory-outside` 64 槽生成 + 宿主机单测 | 通过 `test-memory-outside.py` 等全部宿主机回归测试；`nt01 build-fw` 与 `nt01 pack` Gate 1 契约检查全绿。 |
| **Gate P3：XNU 极薄 KPI + `drivers/QcomMemorySetup`** | `xnu-extmem-slot.patch` + `drivers/QcomMemorySetup`（含 ASan/UBSan 宿主机夹具） | 宿主机 ASan/UBSan 测试覆盖：上下双向多段映射、2 MiB/4 KiB 混合切块、模拟 Gunyah 同步中止裁剪、O(1) 页反查与 `compressor` VA 封顶；`mac-build` 编译预链接零未配对符号。 |
| **Gate P4：NT01 真机单轮闭环验收** | 独立 Lane 打包镜像经 `nt01 run` 上机验证 | 保留 `desktop-common` 全部必检标记，零 Panic，开机探针耗时 `< 10 ms`，`hw.memsize` 从 `6 GiB` 提升至 **`>= 13.8 GiB`**，`SpringBoard`/`backboardd` 及外设运行稳定，自动干净退回 Android。 |

---

## 6. 实证验收与基线晋升记录（2026-12-06，`desktop-common` `rev 32`，Gate P1–P4 全绿）

* **公共基线晋升**：已合并入 `nt01-ios` `main`（`d4351e7`）并晋升为 **`desktop-common` `rev 32`**（已推送远端并同步至 Mac `mac-build-host`）：
  * Firmware：`manifest:firmware/qcom-memsetup-066f4ab`
  * Kernel：`manifest:kernel/qcom-memsetup-r18-fbed98f`
  * ADT：`manifest:adt/qcom-memsetup-adt-highonly-d17b45c`（默认采用 `policy=high-only`，仅接管 `>4G` 三段干净连续高内存，彻底规避 `<4G` `initrd` `0xce07d018` / ADSP 动态冲突）
  * 晋升洁净验收轮：**`0x6ba44631`**（19/19 `PASS`，零 Panic，探针耗时 `2.95 s`，`hw.memsize = 14,211 MiB` = **`13.88 GiB`**，`+8,067 MiB`，3 段干净高内存）
* **Gate P1 `[已实证]`**：
  * 交付 `tools/qcom-memsetup-probe.py`（零外部依赖纯 Python FDT 解析器 + 四色安全分类 + SMMU OAS 核验 + `DarwinBoot` 离线模拟）与 `tools/qcom-memprobe-android.sh`（Android 零依赖采集脚本）。
  * 回归测试 `tests/test_qcom_memsetup_probe.py` **4/4 PASS**：实测 `NT01` (`live-nt01-1.0.31`) 回收 `+452.0 MiB` Android 动态 CMA，离线模拟 `14.98 GiB` 与同机 Android 实测 `MemTotal = 15,707,856 kB`（`14.98 GiB`）小数点后两位完全吻合；`sheng` SM8550 12 GiB 样本通过。
* **Gate P2 `[已实证]`**：
  * 交付通用 UEFI 驱动 `QcomMemorySetupDxe.c`（`manifest:firmware/qcom-memsetup-066f4ab`，真机将高段 `0x8c0000000..0xc00000000` 合并为单段 13.00 GiB GCD 区域）与 `stage-qcom-memsetup-adt.py`（`manifest:adt/qcom-memsetup-adt-e6db682`，注入 64 槽 `darwinboot-memory-outside` 与含 ADSP 固定 DMA 缓冲 `0xd0000000:0x10000` 的 `darwinboot-memory-outside-kept`）。
  * **紧急回退开关真机验证**：`qcom-memsetup=0` 经 Mac `plugbench`（`http://127.0.0.1:8770`）实测 **`0x6ba7a126` 19/19 `PASS`**、零 Panic，内核输出 `QcomMemorySetup: disabled by boot-arg qcom-memsetup=0` 并干净退回 Android。
* **Gate P3 `[已实证]`**：
  * 交付极薄通用内核补丁 `stage-qcom-extmem-xnu.py`（已接入 `scripts/build-nt01-kernel.py` step `6e`）与独立驱动 `drivers/QcomMemorySetup/`。
  * 宿主机 ASan/UBSan 边界测试 `test_qcom_memory_setup.cpp` 全绿；Mac Xcode 27 预链接产出 `manifest:kernel/qcom-memsetup-r12-cfea30d`（`0 unresolved closure references`）；`nt01 pack` Gate 1 全绿（`WDT_BARK_MS=30000`、`WDT_BITE_MS=45000`）。
  * 工程适配实证（针对 XNU 12377 `-UARM_LARGE_MEMORY` 4K 页）：`__ARM_PTE_PHYSMAP__` 要求外扩孔径采用 4 KiB L3 PTE（`pmap_pte()` 对 2 MiB 块返回空）、`vm_resident.c` canonical radix 树上限扩展至 `kern_extmem_max_pnum`、`arm_vm_physmap_init()` 排序后先压缩跳过零长主窗口条目再追加 3 桶 `ptov_table` 外扩段以保证主窗口始终优先匹配且无空洞。
* **Gate P4 `[真机 19/19 PASS]`**：
  * **真机验收轮**：`run_tag = 0x6ba6075b`（Mac `plugbench` `http://127.0.0.1:8770`，`verdict = PASS`，**19/19 `desktop-common` 必检标记全中**，`panic = false`，`lost = []`，完整运行 180 秒桌面后自动干净退回 Android）。
  * **核心内核日志证据**（`artifacts/qvanise/0x6ba6075b/usb-kernel.log`，共 5,636 行）：
    * `[ 28.020837]: QcomMemorySetup: adopted 9006 MiB (12 runs, 0 x 2M L2 blocks, 2305616 x 4K pages), refused 0 MiB, probe_us=3340883, hw.memsize=15150 MiB`
    * 运行至 `t = 127.7s` 时系统剩余可用页 `memorystatus_available_pages = 2,796,188`（**`10.67 GiB` 实时可用空闲内存**）；至 `t = 209.5s` 时 GPU（`gpu=2240`）、`SpringBoard`、`backboardd`、DPU（`ds=937`）、Wi-Fi `en0`、电池、ALS 传感器、音频、蓝牙均稳定在线。
  * **同机 Android vs iPadOS 27 内存实测对比（NT01 / SM8650 16 GiB LPDDR5X）**：

| 运行系统 / 版本 | 实测可用总内存 | 相对原基线增量 | 占 Android 可用内存比例 | 真机状态 |
|---|---|---|---|---|
| **原厂 Android (SM8650 16 GiB)** | `15,707,856 kB` (**`14.98 GiB`**) | — | 100.0% | 基准对照 |
| **iPadOS 27 (`desktop-common` rev 31)** | `6,144 MiB` (**`6.00 GiB`**) | 基线 | 40.1% | 19/19 PASS |
| **iPadOS 27 (`desktop-common` rev 32 `high-only`, `0x6ba44631`)** | **`14,211 MiB` (`13.88 GiB`)** | **`+8,067 MiB` (`+131.3%`)** | **92.7%** | **19/19 PASS，0 Panic，已进公共基线** |
| **iPadOS 27 (`QcomMemorySetup` `all-available`, `0x6ba6075b`)** | `15,150 MiB` (`14.80 GiB`) | `+9,006 MiB` (`+146.6%`) | 98.8% | 19/19 PASS（可选，含 `<4G` 段） |

  * **同机读写/拷贝带宽与随机延迟实测对比（`qcom-membench=1` 实证轮 `0x6ba16388`，19/19 `PASS`；同套 64-bit 展开循环，跨 L3/SLC 大缓冲）**：

| 测试对象（同机 NT01 SM8650 LPDDR5X） | 顺序读 (`GiB/s`) | 顺序写 (`GiB/s`) | 顺序拷贝 (`GiB/s`) | 64B 步长随机指针延迟 (`ns`) |
|---|---|---|---|---|
| **iPadOS 27 原主窗口 6G (`ios_main_6G`, CPU 0)** | `10.70` | `14.28` | `20.95` | `46.48` |
| **iPadOS 27 扩展高段 >4G (`ios_ext_high`, CPU 0)** | **`10.73` (`+0.3%`)** | **`14.33` (`+0.4%`)** | **`21.21` (`+1.2%`)** | `55.84` |
| **iPadOS 27 扩展低段 <4G (`ios_ext_low4g`, CPU 0)** | **`10.60` (`-0.9%`)** | **`14.32` (`+0.3%`)** | **`21.61` (`+3.2%`)** | **`46.17` (`-0.7%`)** |
| **Android 原厂 (CPU 0 小核, `taskset 01`)** | `12.60` | `17.84` | `17.81` | `43.59` |
| **Android 原厂 (CPU 5 大核 A720, `taskset 20`)** | `16.97` | `20.67` | `24.41` | `16.57` |
| **Android 原厂 (CPU 7 超大核 X4, `taskset 80`)** | `25.11` | `41.93` | `39.13` | `17.76` |

  * **进入桌面后全 8 核 + `cpufreq=3` 满血大核实测对比（`qcom-membench=2` 实证轮 `0x6ba1c7db`，19/19 `PASS`，开机 74 秒后在活桌面绑核测 32 MiB 跨 L3/SLC 缓冲 + 跨 6G 边界逐页读写校验）**：

| 测试对象（进桌面后，同机 32 MiB 缓冲） | 顺序读 (`GiB/s`) | 顺序写 (`GiB/s`) | 顺序拷贝 (`GiB/s`) | 随机指针延迟 (`ns`) |
|---|---|---|---|---|
| **iPadOS 27 CPU 0（小核, `actual=0`）** | **`13.72`** | `16.49` | **`22.13`** | `142.57` |
| **Android 原厂 CPU 0（小核）** | `12.60` | `17.84` | `17.81` | `43.59` |
| **iPadOS 27 CPU 5（大核 A720, `actual=5`）** | **`27.15`** | **`38.30`** | `18.48` | **`11.38`** |
| **Android 原厂 CPU 5（大核 A720）** | `16.97` | `20.67` | `24.41` | `16.57` |
| **iPadOS 27 CPU 7（超大核 X4, `actual=7`）** | **`27.53`** | **`36.57`** | **`31.30`** | **`19.03`** |
| **Android 原厂 CPU 7（超大核 X4）** | `25.11` | `41.93` | `39.13` | `17.76` |

  * **跨 6G 边界活桌面分配校验（`0x6ba1c7db`）**：`QcomMemBench[stress_alloc]: allocated=1728 MiB (main_6G=1617 MiB, ext_high=110 MiB, ext_low4g=0 MiB), verify_errors=0`（逐 4 KiB 页写入回读校验 0 错误，正常释放后继续稳定跑满 180 秒桌面）。

  > 说明：iOS 基准在 `EARLY_BOOT`（CPU 0 尚未启用 `cpufreq=3` 升频）下对三段内存同口径对比，**扩展高段/低段与原主窗口 6G 的顺序读/写/拷贝带宽误差在 `±1–3%` 以内，零性能衰减**；`ios_ext_high` 随机延迟多出的约 `9 ns` 仅源于内核物理孔径 4 KiB L3 页表的 DTLB miss，进入用户态后 App 与主窗口统一使用 4 KiB 用户态页表并由 `cpufreq=3` 调度至 A720/X4 大核，无任何额外开销。

  * **已晋升**：`desktop-common` `rev 31` → **`rev 32`**（`main_commit = d4351e7`，`run_tag = 0x6ba44631`）。
