#!/system/bin/sh
# QcomMemorySetup zero-dependency Android capture script.
# Runs on stock Android /system/bin/sh, Termux, Magisk/KernelSU shell, or TWRP.
# Produces a compact capture directory (and .tar.gz if tar/gzip are available)
# consumable by: python3 tools/qcom-memsetup-probe.py --from-capture <dir>

set -eu

BOARD="$(getprop ro.product.board 2>/dev/null || uname -n || echo qcom)"
BOARD="$(echo "$BOARD" | tr -cd 'A-Za-z0-9_.-')"
[ -n "$BOARD" ] || BOARD="qcom"

OUT_DIR="${1:-/sdcard/qcom-memprobe-${BOARD}}"
mkdir -p "$OUT_DIR"

echo "=== QcomMemorySetup Android Probe ($BOARD) ==="
echo "$BOARD" > "$OUT_DIR/codename.txt"
getprop ro.product.model 2>/dev/null > "$OUT_DIR/model.txt" || true
getprop ro.board.platform 2>/dev/null > "$OUT_DIR/platform.txt" || true

if [ -r /sys/firmware/fdt ]; then
  cat /sys/firmware/fdt > "$OUT_DIR/active.dtb"
  echo "[OK] Captured /sys/firmware/fdt ($(wc -c < "$OUT_DIR/active.dtb") bytes)"
else
  echo "[WARN] /sys/firmware/fdt not readable (run as root/su for full capture)" >&2
fi

if [ -r /proc/iomem ]; then
  cat /proc/iomem > "$OUT_DIR/iomem.txt"
  echo "[OK] Captured /proc/iomem"
fi

if [ -r /proc/meminfo ]; then
  cat /proc/meminfo > "$OUT_DIR/meminfo.txt"
  echo "[OK] Captured /proc/meminfo"
fi

if command -v dmesg >/dev/null 2>&1; then
  dmesg 2>/dev/null | grep -E "arm-smmu|smmu|Machine model|Memory:|OAS|IAS" > "$OUT_DIR/dmesg.txt" || true
  echo "[OK] Captured dmesg SMMU/Memory lines"
fi

if command -v tar >/dev/null 2>&1; then
  TAR_OUT="${OUT_DIR}.tar.gz"
  tar -czf "$TAR_OUT" -C "$(dirname "$OUT_DIR")" "$(basename "$OUT_DIR")" 2>/dev/null && \
    echo "[OK] Archive ready: $TAR_OUT" || true
fi

echo "Done. Pull $OUT_DIR to host and run:"
echo "  python3 tools/qcom-memsetup-probe.py --from-capture $OUT_DIR --out-dir out/$BOARD"
