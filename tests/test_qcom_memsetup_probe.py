#!/usr/bin/env python3
"""Automated regression tests for tools/qcom-memsetup-probe.py (Gate P1)."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

WORKTREE = Path(__file__).resolve().parent.parent
PROBE = WORKTREE / "probe" / "qcom-memsetup-probe.py"
ANDROID_SH = WORKTREE / "probe" / "qcom-memprobe-android.sh"
NT01_CAPTURE = Path(os.environ["QCOM_MEMSETUP_CAPTURE_DIR"]) if os.environ.get("QCOM_MEMSETUP_CAPTURE_DIR") else None


class QcomMemsetupProbeTest(unittest.TestCase):
    def test_android_script_syntax(self):
        res = subprocess.run(["sh", "-n", str(ANDROID_SH)], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr)

    def test_nt01_real_capture(self):
        if NT01_CAPTURE is None or not (NT01_CAPTURE / "active.dtb").exists():
            self.skipTest("NT01 live capture not present")
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td)
            res = subprocess.run(
                [
                    sys.executable,
                    str(PROBE),
                    "--from-capture",
                    str(NT01_CAPTURE),
                    "--extra-reserved",
                    "0xd7f80000:0x80000",
                    "--out-dir",
                    str(out_dir),
                    "--json",
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            data = json.loads(res.stdout)
            self.assertEqual(data["ddr_gib"], 16)
            self.assertEqual(data["oas_bits"], 36)
            self.assertEqual(data["main_window_size"], 6144 * 1024 * 1024)
            self.assertEqual(data["main_window_base"], 0x8C0004000)
            # Reclaimed Android dynamic CMA should be ~448 MiB
            self.assertGreaterEqual(data["linux_only_free_bytes"], 400 * 1024 * 1024)
            # Expected hw.memsize should be >= 14.0 GiB on 16 GiB NT01
            self.assertGreaterEqual(data["expected_hw_memsize"], int(14.0 * 1024**3))
            # 2 MiB L2 block coverage should be > 98%
            self.assertGreaterEqual(data["l2_block_ratio"], 0.98)
            toml_text = (out_dir / "memory_setup.toml").read_text(encoding="utf-8")
            md_text = (out_dir / "MEMORY-MAP.md").read_text(encoding="utf-8")
            self.assertIn('memory_setup = "QcomMemorySetup"', toml_text)
            self.assertIn("base_window_mib = 6144", toml_text)
            self.assertIn("0xe3940000:0x2b00000", toml_text)
            self.assertIn("0xd7f80000:0x80000", toml_text)
            self.assertIn("QcomMemorySetup", md_text)

    def test_nt01_high_only_policy(self):
        if NT01_CAPTURE is None or not (NT01_CAPTURE / "active.dtb").exists():
            self.skipTest("NT01 live capture not present")
        res = subprocess.run(
            [
                sys.executable,
                str(PROBE),
                "--from-capture",
                str(NT01_CAPTURE),
                "--policy",
                "high-only",
                "--json",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        data = json.loads(res.stdout)
        self.assertEqual(data["low_outside_bytes"], 0)
        self.assertGreaterEqual(data["expected_hw_memsize"], int(13.8 * 1024**3))

    def test_sheng_sm8550_fixture(self):
        res = subprocess.run(
            [sys.executable, str(PROBE), "--from-sheng-fixture", "--json"],
            capture_output=True,
            text=True,
            check=True,
        )
        data = json.loads(res.stdout)
        self.assertEqual(data["soc"], "SM8550")
        self.assertEqual(data["ddr_gib"], 12)
        self.assertEqual(data["main_window_size"], 6144 * 1024 * 1024)
        self.assertGreaterEqual(data["expected_hw_memsize"], int(10.0 * 1024**3))
        self.assertGreater(data["high_outside_bytes"], 3 * 1024**3)
        self.assertGreater(data["low_outside_bytes"], 500 * 1024**2)


if __name__ == "__main__":
    unittest.main()
