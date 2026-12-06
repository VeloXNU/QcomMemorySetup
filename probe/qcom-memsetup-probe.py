#!/usr/bin/env python3
"""QcomMemorySetup companion probe & config generator.

Discovers Qualcomm SoC physical DRAM layout, classifies reserved regions into
four safety tiers (HARD_LOCKED, BOOT_ACTIVE, SUSPECT_VM, LINUX_ONLY_FREE),
verifies SMMU OAS address width, simulates DarwinBoot + QcomMemorySetup
window/outside allocation, and emits a ready-to-use memory_setup.toml plus
human-readable MEMORY-MAP.md report.

Supports:
  --adb                  Live Android device via adb (root or non-root FDT)
  --from-capture <dir>   Offline capture directory (active.dtb / fdt, iomem.txt, dmesg.txt, ...)
  --from-fdt <file>      Single binary FDT/DTB file
  --from-sheng-fixture   Built-in sheng (SM8550 12 GiB) synthetic regression fixture
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

FDT_MAGIC = 0xD00DFEED
FDT_BEGIN_NODE = 1
FDT_END_NODE = 2
FDT_PROP = 3
FDT_NOP = 4
FDT_END = 9

MIB = 1024 * 1024
GIB = 1024 * MIB
PAGE_SIZE = 4096
BLOCK_2M = 2 * MIB


@dataclass
class Range:
    base: int
    end: int
    name: str = ""
    category: str = ""
    note: str = ""

    @property
    def size(self) -> int:
        return max(0, self.end - self.base)


@dataclass
class FdtNode:
    name: str
    path: str
    props: Dict[str, bytes] = field(default_factory=dict)
    children: List["FdtNode"] = field(default_factory=list)


def _align4(off: int) -> int:
    return (off + 3) & ~3


def parse_fdt_blob(blob: bytes) -> FdtNode:
    """Pure-Python binary Flattened Device Tree parser (zero external deps)."""
    if len(blob) < 40:
        raise ValueError("FDT blob too small (< 40 bytes)")
    (
        magic,
        totalsize,
        off_dt_struct,
        off_dt_strings,
        _off_mem_rsvmap,
        _version,
        _last_comp_version,
        _boot_cpuid_phys,
        size_dt_strings,
        size_dt_struct,
    ) = struct.unpack_from(">10I", blob, 0)
    if magic != FDT_MAGIC:
        raise ValueError(f"Invalid FDT magic: {magic:#x} (expected {FDT_MAGIC:#x})")
    if totalsize > len(blob):
        raise ValueError(f"Truncated FDT: header totalsize={totalsize}, len={len(blob)}")

    def read_cstr(buf: bytes, pos: int) -> Tuple[str, int]:
        nul = buf.find(b"\x00", pos)
        if nul < 0:
            raise ValueError(f"Unterminated string at offset {pos}")
        return buf[pos:nul].decode("utf-8", errors="replace"), nul + 1

    struct_end = off_dt_struct + size_dt_struct
    strings_end = off_dt_strings + size_dt_strings
    if struct_end > len(blob) or strings_end > len(blob):
        raise ValueError("FDT struct/strings block out of bounds")

    pos = off_dt_struct
    stack: List[FdtNode] = []
    root: Optional[FdtNode] = None

    while pos + 4 <= struct_end:
        (token,) = struct.unpack_from(">I", blob, pos)
        pos += 4
        if token == FDT_BEGIN_NODE:
            name, next_pos = read_cstr(blob, pos)
            pos = _align4(next_pos)
            if not stack:
                path = "/"
            else:
                parent_path = stack[-1].path
                path = f"/{name}" if parent_path == "/" else f"{parent_path}/{name}"
            node = FdtNode(name=name, path=path)
            if stack:
                stack[-1].children.append(node)
            else:
                root = node
            stack.append(node)
        elif token == FDT_END_NODE:
            if not stack:
                raise ValueError("Unexpected FDT_END_NODE")
            stack.pop()
        elif token == FDT_PROP:
            prop_len, nameoff = struct.unpack_from(">II", blob, pos)
            pos += 8
            val = blob[pos : pos + prop_len]
            pos = _align4(pos + prop_len)
            prop_name, _ = read_cstr(blob, off_dt_strings + nameoff)
            if stack:
                stack[-1].props[prop_name] = val
        elif token == FDT_NOP:
            continue
        elif token == FDT_END:
            break
        else:
            raise ValueError(f"Unknown FDT token {token} at offset {pos - 4}")

    if root is None:
        raise ValueError("Empty FDT (no root node)")
    return root


def _u32_cells(data: bytes) -> List[int]:
    n = len(data) // 4
    return list(struct.unpack_from(f">{n}I", data, 0))


def _read_cell_val(cells: Sequence[int], idx: int, count: int) -> int:
    val = 0
    for i in range(count):
        val = (val << 32) | cells[idx + i]
    return val


def _get_u32(node: FdtNode, prop: str, default: int) -> int:
    raw = node.props.get(prop)
    if raw is None or len(raw) < 4:
        return default
    return struct.unpack_from(">I", raw, 0)[0]


def _get_str(node: FdtNode, prop: str, default: str = "") -> str:
    raw = node.props.get(prop)
    if not raw:
        return default
    return raw.split(b"\x00", 1)[0].decode("utf-8", errors="replace")


def _get_strlist(node: FdtNode, prop: str) -> List[str]:
    raw = node.props.get(prop)
    if not raw:
        return []
    return [s.decode("utf-8", errors="replace") for s in raw.split(b"\x00") if s]


def extract_fdt_memory(root: FdtNode) -> dict:
    addr_cells = _get_u32(root, "#address-cells", 2)
    size_cells = _get_u32(root, "#size-cells", 2)

    model = _get_str(root, "model", "Unknown Qualcomm Device")
    compat = _get_strlist(root, "compatible")

    banks: List[Range] = []
    for child in root.children:
        if _get_str(child, "device_type") == "memory" and "reg" in child.props:
            cells = _u32_cells(child.props["reg"])
            stride = addr_cells + size_cells
            for i in range(0, len(cells) - stride + 1, stride):
                base = _read_cell_val(cells, i, addr_cells)
                size = _read_cell_val(cells, i + addr_cells, size_cells)
                if size > 0:
                    banks.append(Range(base=base, end=base + size, name=child.name, category="RAM"))

    banks.sort(key=lambda r: r.base)

    # Merge directly adjacent memory banks
    merged_banks: List[Range] = []
    for b in banks:
        if merged_banks and merged_banks[-1].end == b.base:
            merged_banks[-1].end = b.end
        else:
            merged_banks.append(Range(b.base, b.end, b.name, b.category))

    hard_locked: List[Range] = []
    boot_active: List[Range] = []
    suspect_vm: List[Range] = []
    linux_only_free: List[Tuple[str, int]] = []

    res_node = next((c for c in root.children if c.name == "reserved-memory"), None)
    if res_node is not None:
        r_ac = _get_u32(res_node, "#address-cells", addr_cells)
        r_sc = _get_u32(res_node, "#size-cells", size_cells)
        stride = r_ac + r_sc
        for child in res_node.children:
            nomap = "no-map" in child.props
            reusable = "reusable" in child.props
            label = _get_str(child, "label", "")
            lname = f"{child.name} {label}".lower()

            if "reg" in child.props:
                cells = _u32_cells(child.props["reg"])
                for i in range(0, len(cells) - stride + 1, stride):
                    base = _read_cell_val(cells, i, r_ac)
                    size = _read_cell_val(cells, i + r_ac, r_sc)
                    if size == 0:
                        continue
                    rng = Range(base=base, end=base + size, name=child.name)
                    if any(k in lname for k in ("splash", "framebuffer", "cont_splash")):
                        rng.category = "BOOT_ACTIVE"
                        rng.note = "Active display framebuffer"
                        boot_active.append(rng)
                    elif nomap:
                        rng.category = "HARD_LOCKED"
                        rng.note = "no-map hardware/firmware region"
                        hard_locked.append(rng)
                    elif reusable:
                        rng.category = "SUSPECT_VM"
                        rng.note = "static reusable (potential Gunyah/TZ VM or QDSS)"
                        suspect_vm.append(rng)
                    else:
                        rng.category = "HARD_LOCKED"
                        rng.note = "static non-reusable reservation"
                        hard_locked.append(rng)
            elif "size" in child.props:
                cells = _u32_cells(child.props["size"])
                if len(cells) >= r_sc:
                    size = _read_cell_val(cells, 0, r_sc)
                    if size > 0 and reusable and not nomap:
                        linux_only_free.append((child.name, size))

    hard_locked.sort(key=lambda r: r.base)
    boot_active.sort(key=lambda r: r.base)
    suspect_vm.sort(key=lambda r: r.base)

    # Detect SoC family & SMMU OAS hint
    soc_hint = "unknown"
    oas_bits = 36
    joined_compat = " ".join(compat).lower()
    for pat, soc, bits in [
        ("sm8750", "SM8750", 36),
        ("sun", "SM8750", 36),
        ("sm8650", "SM8650", 36),
        ("pineapple", "SM8650", 36),
        ("sm8550", "SM8550", 36),
        ("kalama", "SM8550", 36),
        ("sm8475", "SM8475", 36),
        ("sm8450", "SM8450", 36),
        ("sm8350", "SM8350", 36),
        ("sm8250", "SM8250", 36),
        ("sm8150", "SM8150", 36),
    ]:
        if pat in joined_compat or pat in model.lower():
            soc_hint = soc
            oas_bits = bits
            break

    return {
        "model": model,
        "compatible": compat,
        "soc": soc_hint,
        "oas_bits_hint": oas_bits,
        "banks": merged_banks,
        "raw_banks": banks,
        "hard_locked": hard_locked,
        "boot_active": boot_active,
        "suspect_vm": suspect_vm,
        "linux_only_free": linux_only_free,
    }


def parse_iomem(text: str) -> Tuple[List[Range], List[Range], bool]:
    """Parse /proc/iomem. Returns (system_ram, reserved_subranges, valid_non_zero)."""
    ram: List[Range] = []
    reserved: List[Range] = []
    any_nonzero = False
    for line in text.splitlines():
        m = re.match(r"^([0-9a-fA-F]+)-([0-9a-fA-F]+)\s*:\s*System RAM", line)
        if m:
            s, e = int(m.group(1), 16), int(m.group(2), 16) + 1
            if s != 0 or e != 1:
                any_nonzero = True
                ram.append(Range(s, e, "System RAM", "RAM"))
            continue
        m2 = re.match(r"^\s+([0-9a-fA-F]+)-([0-9a-fA-F]+)\s*:\s*(.+)", line)
        if m2:
            s, e = int(m2.group(1), 16), int(m2.group(2), 16) + 1
            if s >= 0x80000000 and (s != 0 or e != 1):
                any_nonzero = True
                reserved.append(Range(s, e, m2.group(3).strip(), "IOMEM_RES"))
    return ram, reserved, any_nonzero


def parse_dmesg_smmu_oas(text: str) -> Optional[int]:
    """Extract hardware OAS bits from Linux arm-smmu dmesg lines."""
    for m in re.finditer(r"IAS\s+\d+-bit,\s+OAS\s+(\d+)-bit", text):
        return int(m.group(1))
    for m in re.finditer(r"OAS[=:\s]+(\d+)", text):
        val = int(m.group(1))
        if 32 <= val <= 48:
            return val
    return None


def subtract_ranges(pieces: List[Range], cuts: Sequence[Range]) -> List[Range]:
    out = [Range(p.base, p.end, p.name, p.category) for p in pieces]
    for cut in cuts:
        nxt: List[Range] = []
        for p in out:
            if cut.end <= p.base or cut.base >= p.end:
                nxt.append(p)
                continue
            if cut.base > p.base:
                nxt.append(Range(p.base, cut.base, p.name, p.category))
            if cut.end < p.end:
                nxt.append(Range(cut.end, p.end, p.name, p.category))
        out = nxt
    return [r for r in out if r.size > 0]


def align_inward(rng: Range, align: int) -> Optional[Range]:
    b = (rng.base + align - 1) & ~(align - 1)
    e = rng.end & ~(align - 1)
    if e <= b:
        return None
    return Range(b, e, rng.name, rng.category, rng.note)


def merge_ranges(ranges: Sequence[Range]) -> List[Range]:
    if not ranges:
        return []
    srt = sorted(ranges, key=lambda r: (r.base, r.end))
    out = [Range(srt[0].base, srt[0].end, srt[0].name, srt[0].category, srt[0].note)]
    for r in srt[1:]:
        if r.base <= out[-1].end:
            out[-1].end = max(out[-1].end, r.end)
        else:
            out.append(Range(r.base, r.end, r.name, r.category, r.note))
    return out


def nominal_ddr_gib(total_ram_bytes: int) -> int:
    gib = total_ram_bytes / GIB
    for tier in (4, 6, 8, 12, 16, 24, 32):
        if gib <= tier + 0.1:
            return tier
    return int(gib + 0.99)


def simulate_darwinboot_and_qms(
    banks: Sequence[Range],
    hard_locked: Sequence[Range],
    boot_active: Sequence[Range],
    suspect_vm: Sequence[Range],
    extra_reserved: Sequence[Range],
    oas_bits: int,
    policy: str = "all-available",
    outside_slots: int = 64,
    uefi_overhead_mib: int = 64,
) -> dict:
    """Simulate QcomMemorySetupDxe + DarwinBoot + QcomMemorySetup kernel adoption."""
    pa_limit = 1 << oas_bits
    clipped_banks: List[Range] = []
    for b in banks:
        if b.base >= pa_limit:
            continue
        clipped_banks.append(Range(b.base, min(b.end, pa_limit), b.name, "RAM"))

    # Subtract HARD_LOCKED + BOOT_ACTIVE + extra_reserved (what QcomMemorySetupDxe excludes from GCD)
    dxe_cuts = merge_ranges(list(hard_locked) + list(boot_active) + list(extra_reserved))
    free_runs = subtract_ranges(clipped_banks, dxe_cuts)

    # Also treat post-hwfence / suspect_vm as excluded from main window, marked suspect_probe_only
    suspect_cuts = merge_ranges(list(suspect_vm))
    # Detect Qualcomm post-hwfence firmware-held region if suspect_vm lies in 0xe6000000..0xff800000
    for s in suspect_cuts:
        if 0xE6000000 <= s.base < 0xFF800000:
            pass

    clean_runs = subtract_ranges(free_runs, suspect_cuts)
    aligned_clean = [a for r in clean_runs if (a := align_inward(r, BLOCK_2M)) and a.size >= 16 * MIB]
    aligned_clean.sort(key=lambda r: r.base)

    total_dt_ram = sum(b.size for b in banks)
    ddr_gib = nominal_ddr_gib(total_dt_ram)

    # Pick main window size (4 GiB for <=8 GiB devices, 6 GiB for >=12 GiB devices)
    desired_win_mib = 6144 if ddr_gib >= 12 else 4096
    desired_win = desired_win_mib * MIB

    # Choose best contiguous clean run for main window (highest usable, preferring >4G if available)
    best_run = max(aligned_clean, key=lambda r: r.size) if aligned_clean else None
    if best_run is None:
        raise RuntimeError("No usable clean DRAM run >= 16 MiB found")

    if best_run.size < desired_win + PAGE_SIZE:
        # Shrink to fit largest 2 MiB-aligned window <= best_run.size - 16 MiB
        win_size = ((best_run.size - 16 * MIB) // BLOCK_2M) * BLOCK_2M
        win_size = max(256 * MIB, min(win_size, 6144 * MIB))
    else:
        win_size = desired_win

    win_base = best_run.base + 0x4000
    win_end = win_base + win_size

    # Simulate DarwinOutsideRanges() on clean_runs (both below and above [win_base, win_end))
    outside_runs: List[Range] = []
    for r in clean_runs:
        parts = []
        if r.base < win_base:
            parts.append(Range(r.base, min(r.end, win_base)))
        if r.end > win_end:
            parts.append(Range(max(r.base, win_end), r.end))
        for p in parts:
            if policy == "high-only" and p.end <= 0x100000000:
                continue
            a = align_inward(p, PAGE_SIZE)
            if a and a.size >= MIB:
                outside_runs.append(a)

    # Keep largest `outside_slots` runs, then sort ascending by base (exact DarwinOutsideRanges logic)
    if len(outside_runs) > outside_slots:
        outside_runs.sort(key=lambda r: r.size, reverse=True)
        outside_runs = outside_runs[:outside_slots]
    outside_runs.sort(key=lambda r: r.base)

    # Account for UEFI boot services overhead in low bank (<4G)
    low_outside = sum(r.size for r in outside_runs if r.end <= 0x100000000)
    high_outside = sum(r.size for r in outside_runs if r.base >= 0x100000000)
    low_usable_est = max(0, low_outside - uefi_overhead_mib * MIB) if low_outside > 0 else 0
    total_outside_est = high_outside + low_usable_est
    total_ios_bytes = win_size + total_outside_est

    # Estimate 2 MiB L2 block coverage for aperture mappings
    l2_bytes = 0
    for r in outside_runs:
        a2 = align_inward(r, BLOCK_2M)
        if a2:
            l2_bytes += a2.size
    l2_ratio = (l2_bytes / sum(r.size for r in outside_runs)) if outside_runs else 1.0

    return {
        "ddr_gib": ddr_gib,
        "total_dt_ram_bytes": total_dt_ram,
        "hidden_firmware_bytes": max(0, ddr_gib * GIB - total_dt_ram),
        "main_window_base": win_base,
        "main_window_size": win_size,
        "outside_runs": outside_runs,
        "high_outside_bytes": high_outside,
        "low_outside_bytes": low_usable_est,
        "total_outside_bytes": total_outside_est,
        "expected_hw_memsize": total_ios_bytes,
        "l2_block_ratio": l2_ratio,
        "highest_pa": max((r.end - 1 for r in clipped_banks), default=0),
    }


def render_toml(info: dict, sim: dict, extra_reserved: Sequence[Range], policy: str) -> str:
    codename = info.get("codename") or "unknown"
    lines = [
        f"# Auto-generated by qcom-memsetup-probe for {codename} ({info['soc']}, {sim['ddr_gib']} GiB)",
        f"# Model: {info['model']}",
        "[components]",
        'memory_setup = "QcomMemorySetup"',
        "",
        "[payload.memory_setup]",
        f'policy = "{policy}"',
        f"base_window_mib = {sim['main_window_size'] // MIB}",
        "outside_slots = 64",
        f"max_pa_bits = {info['oas_bits']}",
        "low32_dma_reserve_mib = 0",
    ]
    if info["boot_active"]:
        sp = info["boot_active"][0]
        lines.append(f'splash_preserve = "{sp.base:#x}:{sp.size:#x}"')
    if info["suspect_vm"]:
        lines.append("suspect_probe_only = [")
        for s in info["suspect_vm"]:
            lines.append(f'  "{s.base:#x}:{s.size:#x}",   # {s.name} ({s.size / MIB:.1f} MiB)')
        lines.append("]")
    else:
        lines.append("suspect_probe_only = []")
    if extra_reserved:
        lines.append("extra_reserved = [")
        lines.append('  "0xd0000000:0x10000",   # Qualcomm ADSP fixed audio DMA buffer')
        for e in extra_reserved:
            lines.append(f'  "{e.base:#x}:{e.size:#x}",   # {e.name or "board reservation"}')
        lines.append("]")
    else:
        lines.append('extra_reserved = ["0xd0000000:0x10000"]')
    lines.append("")
    return "\n".join(lines)


def render_markdown(info: dict, sim: dict, policy: str) -> str:
    cma_total = sum(sz for _, sz in info["linux_only_free"])
    hard_total = sum(r.size for r in info["hard_locked"])
    suspect_total = sum(r.size for r in info["suspect_vm"])
    splash_total = sum(r.size for r in info["boot_active"])
    hw_cap = sim["ddr_gib"] * GIB - sim["hidden_firmware_bytes"] - hard_total - splash_total
    eff_pct = (sim["expected_hw_memsize"] / hw_cap * 100.0) if hw_cap > 0 else 0.0

    lines = [
        f"# QcomMemorySetup 内存全景报告：{info['model']} (`{info['soc']}`)",
        "",
        f"- **标称物理内存**：{sim['ddr_gib']} GiB",
        f"- **DT `/memory` 总可见容量**：{sim['total_dt_ram_bytes'] / GIB:.3f} GiB ({sim['total_dt_ram_bytes'] / MIB:.1f} MiB)",
        f"- **SMMU OAS 位宽核验**：`{info['oas_bits']}-bit`（最高物理地址 `{sim['highest_pa']:#x}`，{'安全 ✅' if sim['highest_pa'] < (1 << info['oas_bits']) else '超限 ⚠️ 已自动裁剪'}）",
        f"- **收编策略**：`{policy}`",
        "",
        "## 1. 四色安全分类汇总",
        "",
        "| 分类 | 段数 | 总容量 | 处理策略 |",
        "|---|---:|---:|---|",
        f"| 🔴 隐藏区 (TZ/Gunyah/XBL) | - | {sim['hidden_firmware_bytes'] / MIB:.1f} MiB | 硬件不可见，自动隔离 |",
        f"| 🔴 静态硬保留 (`no-map`) | {len(info['hard_locked'])} | {hard_total / MIB:.1f} MiB | 自动排除，永不触碰 |",
        f"| 🟠 引导活跃区 (`splash`) | {len(info['boot_active'])} | {splash_total / MIB:.1f} MiB | 保留供显示帧缓冲使用 |",
        f"| 🟡 Gunyah VM 可疑区 | {len(info['suspect_vm'])} | {suspect_total / MIB:.1f} MiB | 移出主窗口，按需探针核验 |",
        f"| 🟢 回收 Android 动态 CMA | {len(info['linux_only_free'])} | +{cma_total / MIB:.1f} MiB | Linux 私有动态区，全部释放给 iOS |",
        "",
        "## 2. DarwinBoot + QcomMemorySetup 模拟分配结果",
        "",
        f"- **主窗口**：`{sim['main_window_size'] // MIB} MiB` @ `{sim['main_window_base']:#x}`",
        f"- **扩展收编**：`+{sim['total_outside_bytes'] / MIB:.1f} MiB`（高端 `+{sim['high_outside_bytes'] / MIB:.1f} MiB` + 低端净可用 `+{sim['low_outside_bytes'] / MIB:.1f} MiB`）",
        f"- **预计 iOS `hw.memsize`**：**`{sim['expected_hw_memsize'] / GIB:.2f} GiB`**（占物理硬件可用上限的 **{eff_pct:.1f}%**）",
        f"- **2 MiB L2 大页孔径覆盖率**：**`{sim['l2_block_ratio'] * 100:.1f}%`**",
        "",
        "### 扩展收编段明细",
        "",
        "| # | 物理起始地址 | 物理结束地址 | 容量 (MiB) | 区域 |",
        "|---:|---|---|---:|---|",
    ]
    for idx, r in enumerate(sim["outside_runs"], 1):
        zone = "高端 (>4G)" if r.base >= 0x100000000 else "低端 (<4G)"
        lines.append(f"| {idx} | `{r.base:#012x}` | `{r.end:#012x}` | {r.size / MIB:.2f} | {zone} |")
    lines.append("")
    return "\n".join(lines)


def build_sheng_fixture_fdt() -> dict:
    """Synthetic sheng (Xiaomi Pad 6S Pro, SM8550 12 GiB) fixture for offline regression."""
    return {
        "model": "Xiaomi Pad 6S Pro 12.4 (sheng fixture)",
        "codename": "sheng",
        "compatible": ["xiaomi,sheng", "qcom,sm8550"],
        "soc": "SM8550",
        "oas_bits_hint": 36,
        "oas_bits": 36,
        "banks": [
            Range(0x80000000, 0x100000000, "memory@80000000", "RAM"),
            Range(0x880000000, 0x8BB300000, "memory@880000000", "RAM"),
            Range(0x8C0000000, 0xB00000000, "memory@8c0000000", "RAM"),
        ],
        "hard_locked": [
            Range(0x80000000, 0xA2000000, "mpss_adsp_tz_low", "HARD_LOCKED"),
            Range(0xD4D00000, 0xE3940000, "mpss_dsm_tz_merged", "HARD_LOCKED"),
            Range(0xFF800000, 0xFFE00000, "llcc_lpi", "HARD_LOCKED"),
        ],
        "boot_active": [
            Range(0xB8000000, 0xBAB00000, "splash_region", "BOOT_ACTIVE"),
        ],
        "suspect_vm": [
            Range(0xE6720000, 0xFF800000, "post_hwfence_trust_ui_oem_vm", "SUSPECT_VM"),
        ],
        "linux_only_free": [
            ("linux,cma", 32 * MIB),
            ("non_secure_display_region", 128 * MIB),
            ("qseecom_region", 36 * MIB),
        ],
    }


def collect_via_adb(adb_serial: Optional[str], dest: Path) -> None:
    base_cmd = ["adb"] + (["-s", adb_serial] if adb_serial else [])

    def run_adb_shell(cmd: str, binary: bool = False) -> bytes:
        p = subprocess.run(base_cmd + ["shell", cmd], capture_output=True, check=False)
        return p.stdout if binary else p.stdout

    # Try su first, fall back to plain shell
    su_test = run_adb_shell("su -c id 2>/dev/null").decode("utf-8", "ignore")
    use_su = "uid=0" in su_test

    def pull_or_cat(remote: str, local: Path) -> bool:
        if use_su:
            data = run_adb_shell(f"su -c 'cat {remote} 2>/dev/null'", binary=True)
        else:
            data = run_adb_shell(f"cat {remote} 2>/dev/null", binary=True)
        if data:
            local.write_bytes(data)
            return True
        return False

    if not pull_or_cat("/sys/firmware/fdt", dest / "active.dtb"):
        raise RuntimeError(
            "Failed to read /sys/firmware/fdt via adb. Ensure USB debugging is authorized "
            "(or run qcom-memprobe-android.sh with root/su on device)."
        )
    pull_or_cat("/proc/iomem", dest / "iomem.txt")
    pull_or_cat("/proc/meminfo", dest / "meminfo.txt")
    dmesg_cmd = "su -c 'dmesg 2>/dev/null'" if use_su else "dmesg 2>/dev/null"
    dmesg = run_adb_shell(dmesg_cmd)
    if dmesg:
        (dest / "dmesg.txt").write_bytes(dmesg)
    board = run_adb_shell("getprop ro.product.board").decode("utf-8", "ignore").strip()
    if board:
        (dest / "codename.txt").write_text(board + "\n", encoding="utf-8")


def parse_extra_reserved(items: Sequence[str]) -> List[Range]:
    out: List[Range] = []
    for item in items:
        if ":" not in item:
            raise ValueError(f"Invalid --extra-reserved format (want base:size): {item}")
        b_s, sz_s = item.split(":", 1)
        b, sz = int(b_s, 0), int(sz_s, 0)
        out.append(Range(b, b + sz, "extra_reserved", "EXTRA"))
    return out


def analyze_capture(
    capture_dir: Optional[Path] = None,
    fdt_path: Optional[Path] = None,
    sheng_fixture: bool = False,
    policy: str = "all-available",
    extra_reserved: Sequence[Range] = (),
) -> Tuple[dict, dict]:
    if sheng_fixture:
        info = build_sheng_fixture_fdt()
    else:
        if fdt_path is None:
            assert capture_dir is not None
            for cand in ("active.dtb", "fdt", "fdt.dtb"):
                p = capture_dir / cand
                if p.exists():
                    fdt_path = p
                    break
        if fdt_path is None or not fdt_path.exists():
            raise FileNotFoundError("Could not find binary FDT (active.dtb / fdt)")

        root = parse_fdt_blob(fdt_path.read_bytes())
        info = extract_fdt_memory(root)
        info["oas_bits"] = info["oas_bits_hint"]
        codename = fdt_path.parent.name
        if capture_dir is not None:
            if (capture_dir / "codename.txt").exists():
                codename = (capture_dir / "codename.txt").read_text(encoding="utf-8").strip()
            elif "nt01" in capture_dir.name.lower() or "qvanise" in capture_dir.name.lower():
                codename = "qvanise"
            if (capture_dir / "dmesg.txt").exists():
                oas = parse_dmesg_smmu_oas((capture_dir / "dmesg.txt").read_text("utf-8", "ignore"))
                if oas:
                    info["oas_bits"] = oas
            if (capture_dir / "iomem.txt").exists():
                ram, iomem_res, valid = parse_iomem((capture_dir / "iomem.txt").read_text("utf-8", "ignore"))
                info["iomem_valid"] = valid
                info["iomem_ram_bytes"] = sum(r.size for r in ram) if valid else 0
                info["iomem_reserved_count"] = len(iomem_res) if valid else 0
        info["codename"] = codename

    sim = simulate_darwinboot_and_qms(
        banks=info["banks"],
        hard_locked=info["hard_locked"],
        boot_active=info["boot_active"],
        suspect_vm=info["suspect_vm"],
        extra_reserved=extra_reserved,
        oas_bits=info["oas_bits"],
        policy=policy,
    )
    return info, sim


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="QcomMemorySetup probe & config generator")
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--adb", action="store_true", help="Collect live FDT/iomem from connected Android device")
    src.add_argument("--from-capture", type=Path, help="Analyze offline capture directory (active.dtb, iomem.txt)")
    src.add_argument("--from-fdt", type=Path, help="Analyze a single binary FDT/DTB file")
    src.add_argument("--from-sheng-fixture", action="store_true", help="Run against built-in sheng SM8550 12G fixture")
    ap.add_argument("--serial", help="ADB device serial (with --adb)")
    ap.add_argument("--policy", choices=["all-available", "high-only"], default="all-available")
    ap.add_argument("--extra-reserved", action="append", default=[], help="Extra board reservation base:size (repeatable)")
    ap.add_argument("--out-dir", type=Path, help="Directory to write memory_setup.toml and MEMORY-MAP.md")
    ap.add_argument("--json", action="store_true", help="Print machine-readable JSON summary")
    args = ap.parse_args(argv)

    extra = parse_extra_reserved(args.extra_reserved)
    tmp_dir: Optional[Path] = None
    try:
        if args.adb:
            tmp_dir = Path(tempfile.mkdtemp(prefix="qcom-memprobe-"))
            collect_via_adb(args.serial, tmp_dir)
            info, sim = analyze_capture(capture_dir=tmp_dir, policy=args.policy, extra_reserved=extra)
        elif args.from_capture:
            info, sim = analyze_capture(capture_dir=args.from_capture, policy=args.policy, extra_reserved=extra)
        elif args.from_fdt:
            info, sim = analyze_capture(fdt_path=args.from_fdt, policy=args.policy, extra_reserved=extra)
        else:
            info, sim = analyze_capture(sheng_fixture=True, policy=args.policy, extra_reserved=extra)

        toml_text = render_toml(info, sim, extra, args.policy)
        md_text = render_markdown(info, sim, args.policy)

        if args.out_dir:
            args.out_dir.mkdir(parents=True, exist_ok=True)
            (args.out_dir / "memory_setup.toml").write_text(toml_text, encoding="utf-8")
            (args.out_dir / "MEMORY-MAP.md").write_text(md_text, encoding="utf-8")

        if args.json:
            payload = {
                "model": info["model"],
                "codename": info.get("codename", "unknown"),
                "soc": info["soc"],
                "oas_bits": info["oas_bits"],
                "ddr_gib": sim["ddr_gib"],
                "total_dt_ram_bytes": sim["total_dt_ram_bytes"],
                "hidden_firmware_bytes": sim["hidden_firmware_bytes"],
                "hard_locked_bytes": sum(r.size for r in info["hard_locked"]),
                "boot_active_bytes": sum(r.size for r in info["boot_active"]),
                "suspect_vm_bytes": sum(r.size for r in info["suspect_vm"]),
                "linux_only_free_bytes": sum(sz for _, sz in info["linux_only_free"]),
                "main_window_base": sim["main_window_base"],
                "main_window_size": sim["main_window_size"],
                "high_outside_bytes": sim["high_outside_bytes"],
                "low_outside_bytes": sim["low_outside_bytes"],
                "total_outside_bytes": sim["total_outside_bytes"],
                "expected_hw_memsize": sim["expected_hw_memsize"],
                "l2_block_ratio": round(sim["l2_block_ratio"], 4),
                "outside_runs": [
                    {"base": r.base, "end": r.end, "size": r.size} for r in sim["outside_runs"]
                ],
            }
            print(json.dumps(payload, indent=2))
        else:
            print(f"[1/4] Device: {info['model']} ({info.get('codename')} / {info['soc']}), DDR: {sim['ddr_gib']} GiB")
            print(
                f"[2/4] Classified: hidden={sim['hidden_firmware_bytes']/MIB:.1f}M, "
                f"hard_locked={sum(r.size for r in info['hard_locked'])/MIB:.1f}M, "
                f"splash={sum(r.size for r in info['boot_active'])/MIB:.1f}M, "
                f"suspect={sum(r.size for r in info['suspect_vm'])/MIB:.1f}M, "
                f"linux_cma_reclaimed=+{sum(sz for _, sz in info['linux_only_free'])/MIB:.1f}M"
            )
            print(
                f"[3/4] SMMU OAS={info['oas_bits']}-bit, highest_pa={sim['highest_pa']:#x} "
                f"({'OK' if sim['highest_pa'] < (1 << info['oas_bits']) else 'CLIPPED'})"
            )
            print(
                f"[4/4] Simulated: main={sim['main_window_size']//MIB}M @ {sim['main_window_base']:#x}, "
                f"outside=+{sim['total_outside_bytes']/MIB:.1f}M "
                f"(high=+{sim['high_outside_bytes']/MIB:.1f}M, low=+{sim['low_outside_bytes']/MIB:.1f}M), "
                f"expected hw.memsize={sim['expected_hw_memsize']/GIB:.2f} GiB, "
                f"2M-block={sim['l2_block_ratio']*100:.1f}%"
            )
            if args.out_dir:
                print(f"Wrote: {args.out_dir / 'memory_setup.toml'}")
                print(f"Wrote: {args.out_dir / 'MEMORY-MAP.md'}")
            else:
                print("\n" + toml_text)
        return 0
    finally:
        if tmp_dir and tmp_dir.exists():
            shutil.rmtree(tmp_dir, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
