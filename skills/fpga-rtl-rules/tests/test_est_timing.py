# -*- coding: utf-8 -*-
"""Unit tests for workbench_est_timing.py (fsk_wb.py est-timing)."""

from __future__ import annotations

from pathlib import Path
import sys
import unittest
from unittest import mock


SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import workbench_est_timing as est  # noqa: E402


class EstTimingUnitTests(unittest.TestCase):
    def test_classify_xilinx_family(self):
        self.assertEqual(est.classify_xilinx_family("xcku5p-ffvb676-2-i"), ("xcup", None))
        self.assertEqual(est.classify_xilinx_family("xcvu9p-flga2104-2-e"), ("xcup", None))
        self.assertEqual(est.classify_xilinx_family("xcku040-ffva1156-2-e"), ("xcu", None))
        self.assertEqual(est.classify_xilinx_family("xc7a100tfgg484-2"), ("xc7", None))
        fam, note = est.classify_xilinx_family("xcvm1802-vsva2197-2MP-e-S")
        self.assertEqual(fam, "xcup")
        self.assertIn("Versal", note or "")
        fam2, note2 = est.classify_xilinx_family(None)
        self.assertEqual(fam2, "xcup")
        self.assertIsNotNone(note2)

    def test_extract_min_clock_ns(self):
        self.assertEqual(est.extract_min_clock_ns({"clocks": {"i_clk": "5.000", "i_slow": "10.0"}}), (5.0, "i_clk"))
        self.assertEqual(est.extract_min_clock_ns({"clocks": {"a": 8, "b": 4.0}}), (4.0, "b"))
        self.assertEqual(est.extract_min_clock_ns({}), (None, None))

    def test_verilator_defines_strip_synthesis(self):
        self.assertEqual(est._verilator_defines(["SYNTHESIS", "WIDTH=16", "SYNTHESIS=1"]), ["WIDTH=16"])

    def test_parse_verilator_windows_paths_and_three_tiers(self):
        sample = "\n".join([
            r"%Error: C:/Work/demo/rtl/top.sv:12:5: Syntax error",
            r"%Warning-LATCH: C:\Work\demo\rtl\top.sv:40:1: Latch inferred for signal 'foo'",
            r"%Warning-WIDTHTRUNC: C:/Work/demo/rtl/top.sv:55:10: Operator ASSIGNDLY expects 8 bits",
            r"%Warning-UNUSEDSIGNAL: C:/Work/demo/rtl/top.sv:60:1: Signal is not used: 'dbg'",
            r"%Warning-TIMESCALEMOD: C:/repo/tools/semantic_lint/stubs/amd/unisim_prims.sv:3:8: Timescale missing",
        ])
        parsed = est.parse_verilator_output(sample)
        self.assertEqual(len(parsed["errors"]), 1)
        self.assertEqual(parsed["errors"][0]["file"], "C:/Work/demo/rtl/top.sv")
        self.assertEqual(parsed["errors"][0]["line"], 12)
        self.assertEqual(len(parsed["blocking_warnings"]), 1)
        self.assertEqual(parsed["blocking_warnings"][0]["code"], "LATCH")
        self.assertEqual(parsed["blocking_warnings"][0]["line"], 40)
        self.assertEqual(len(parsed["review_warnings"]), 1)
        self.assertEqual(parsed["review_warnings"][0]["code"], "WIDTHTRUNC")
        self.assertEqual(len(parsed["advisory_warnings"]), 1)
        self.assertEqual(parsed["advisory_warnings"][0]["code"], "UNUSEDSIGNAL")
        # Stub warning must be filtered out
        self.assertNotIn("TIMESCALEMOD", parsed["code_counts"])

    def test_parse_yosys_xcup_carry4_folding_and_risk_tiers(self):
        sample = """
=== sl_div_pipe ===
     1310   LUT4
      268   CARRY4
     1614   FDRE
       44   SRL16E
   Estimated number of LCs:       1310

4. Executing LTP pass (find longest path).
Longest topological path in sl_div_pipe (length=7):
    0: \\den_stg[4] [103]
    1: $abc$1.A [4] (via $auto$abc_ops_reintegrate.cc:777:reintegrate$1)
    2: $abc$1$i1 (via $auto$alumacc.cc:581:replace_alu$1.genblk1.slice[0].genblk1.carry4)
    3: $abc$1$i2 (via $auto$alumacc.cc:581:replace_alu$1.genblk1.slice[1].genblk1.carry4)
    4: $abc$1$i3 (via $auto$alumacc.cc:581:replace_alu$1.genblk1.slice[2].genblk1.carry4)
    5: $abc$1$i4 (via $auto$alumacc.cc:581:replace_alu$1.genblk1.slice[3].genblk1.carry4)
    6: $abc$1$i5 (via $auto$alumacc.cc:581:replace_alu$1.genblk1.slice[4].genblk1.carry4)
    7: $abc$1$o1 (via $auto$abc_ops_reintegrate.cc:777:reintegrate$2)
"""
        # On xcup: 2 LUT + ceil(5/2)=3 CARRY8 => 5 equiv levels
        res_up = est.parse_yosys_output(sample, "xcup", 5.0)
        self.assertEqual(res_up["raw_ltp_levels"], 7)
        self.assertEqual(res_up["equiv_logic_levels"], 5)
        self.assertEqual(res_up["hop_breakdown"]["folded_carry8"], 3)
        self.assertEqual(res_up["risk"], "LOW")
        self.assertEqual(res_up["startpoint"], "den_stg[4][103]")
        self.assertEqual(res_up["resources"]["est_luts"], 1310)
        self.assertEqual(res_up["resources"]["ffs"], 1614)
        self.assertEqual(res_up["resources"]["srls"], 44)

        # On xc7: no CARRY8 folding => 2 LUT + 5 CARRY4 = 7 equiv levels
        res_7 = est.parse_yosys_output(sample, "xc7", 8.0)
        self.assertEqual(res_7["equiv_logic_levels"], 7)
        self.assertEqual(res_7["hop_breakdown"]["folded_carry8"], 0)
        self.assertEqual(res_7["risk"], "LOW")

        # Tight clock -> HIGH risk (est_delay ~1.40ns vs 0.8ns clock => ratio > 1.35)
        res_high = est.parse_yosys_output(sample, "xcup", 0.8)
        self.assertEqual(res_high["risk"], "HIGH")

    def test_build_yosys_script_exposes_xpm_and_supports_fast_coarse(self):
        closure = est.manifest_closure.Closure(
            target=Path("C:/demo/mod"),
            module_dir=Path("C:/demo/mod"),
            sources=[Path("C:/demo/mod/rtl/foo.sv")],
            target_files=[Path("C:/demo/mod/rtl/foo.sv")],
            incdirs=[Path("C:/demo/mod/rtl")],
            defines=["SYNTHESIS", "FOO=1"],
            param_overrides=["WIDTH=16"],
            use_amd_stubs=True,
            top="foo",
        )
        script_full = est.build_yosys_script(closure, "foo", "xcup", fast_coarse=False)
        self.assertIn("read_slang --std 1800-2023 --empty-blackboxes --ignore-assertions", script_full)
        self.assertIn("expose -input t:\\xpm_* t:MMCME* t:PLLE*", script_full)
        self.assertIn("t:IDELAY* t:ODELAY* t:ISERDES* t:OSERDES* t:DSP48*", script_full)
        self.assertIn("delete t:\\xpm_* t:MMCME* t:PLLE*", script_full)
        self.assertIn("synth_xilinx -family xcup -noiopad -top foo -uram", script_full)
        self.assertIn("-G WIDTH=16", script_full)
        self.assertIn("delete t:FD*", script_full)

        script_coarse = est.build_yosys_script(closure, "foo", "xc7", fast_coarse=True)
        self.assertIn("-run begin:coarse", script_coarse)
        self.assertNotIn("-uram", script_coarse)
        self.assertIn("delete t:$dff", script_coarse)

    def test_estimate_target_too_large_is_non_fatal_and_missing_top_lists_modules(self):
        fake_closure = est.manifest_closure.Closure(
            target=Path("C:/demo/lib"),
            module_dir=Path("C:/demo/lib"),
            manifest={"kind": "module", "top": "lib_name"},
            sources=[Path("C:/demo/lib/rtl/a.sv")],
            target_files=[Path("C:/demo/lib/rtl/a.sv")],
            top="lib_name",
        )
        with mock.patch.object(est.manifest_closure, "collect_closures", return_value=[fake_closure]), \
             mock.patch.object(est, "_declared_modules", return_value=["comp_a", "comp_b"]):
            rep = est.estimate_target(Path("C:/demo/lib"))
        self.assertTrue(rep["any_hard_error"])
        self.assertEqual(rep["results"][0]["status"], "unresolved")
        self.assertIn("comp_a", rep["results"][0]["errors"][0])

        ok_closure = est.manifest_closure.Closure(
            target=Path("C:/demo/big"),
            module_dir=Path("C:/demo/big"),
            manifest={"kind": "module", "top": "big_top", "part": "xcku5p-ffvb676-2-i", "clocks": {"i_clk": "5.0"}},
            sources=[Path("C:/demo/big/rtl/big_top.sv")],
            target_files=[Path("C:/demo/big/rtl/big_top.sv")],
            top="big_top",
            part="xcku5p-ffvb676-2-i",
        )
        fake_tools = {
            "oss_cad_root": Path("C:/DevSoft/OssCadSuite"),
            "yosys_bin": Path("C:/DevSoft/OssCadSuite/bin/yosys.exe"),
            "yosys_env_paths": [],
            "verilator_bin": Path("C:/DevSoft/OssCadSuite/bin/verilator_bin.exe"),
            "verilator_root": None,
            "verilator_env_paths": [],
        }
        with mock.patch.object(est.manifest_closure, "collect_closures", return_value=[ok_closure]), \
             mock.patch.object(est, "_declared_modules", return_value=["big_top"]), \
             mock.patch.object(est, "discover_tools", return_value=fake_tools), \
             mock.patch.object(est, "run_verilator_lint", return_value={
                 "status": "pass", "returncode": 0, "elapsed_s": 0.1,
                 "error_count": 0, "blocking_warning_count": 0, "review_warning_count": 0, "advisory_warning_count": 0,
                 "code_counts": {}, "errors": [], "blocking_warnings": [], "review_warnings": [], "advisory_warnings": [],
             }), \
             mock.patch.object(est, "run_yosys_est", return_value={
                 "status": "too_large", "elapsed_s": 30.0, "note": "too large",
             }):
            rep2 = est.estimate_target(Path("C:/demo/big"))
        self.assertFalse(rep2["any_hard_error"])
        self.assertEqual(rep2["results"][0]["status"], "too_large")
        txt = est.render_text(rep2)
        self.assertIn("TOO_LARGE", txt)


if __name__ == "__main__":
    unittest.main()
