# -*- coding: utf-8 -*-
"""Unit tests for workbench_est_timing.py (fsk_wb.py est-timing)."""

from __future__ import annotations

from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest import mock


SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import workbench_est_timing as est  # noqa: E402


def _make_tools(root: Path) -> dict:
    tool_dir = root / "tools"
    tool_dir.mkdir(parents=True, exist_ok=True)
    yosys = tool_dir / "yosys.exe"
    verilator = tool_dir / "verilator_bin.exe"
    yosys.write_bytes(b"yosys-stub")
    verilator.write_bytes(b"verilator-stub")
    return {
        "oss_cad_root": tool_dir,
        "yosys_bin": yosys,
        "yosys_env_paths": [],
        "verilator_bin": verilator,
        "verilator_root": None,
        "verilator_env_paths": [],
    }


def _make_module_tree(root: Path, name: str = "demo_ip", *, manifest_extra: dict | None = None) -> tuple[Path, Path]:
    sub = root / "sub"
    sub.mkdir(parents=True, exist_ok=True)
    (sub / ".fpga-workbench.json").write_text(
        json.dumps({"kind": "subsystem", "name": "sub"}),
        encoding="utf-8",
    )
    mod = sub / name
    (mod / "rtl").mkdir(parents=True, exist_ok=True)
    manifest = {
        "kind": "module",
        "name": name,
        "top": name,
        "clocks": {"i_clk": "8"},
        "part": "xcku5p-ffvb676-2-i",
        "deps": [],
    }
    if manifest_extra:
        manifest.update(manifest_extra)
    (mod / ".fpga-workbench.json").write_text(json.dumps(manifest), encoding="utf-8")
    (mod / "rtl" / f"{name}.sv").write_text(f"module {name};\nendmodule\n", encoding="utf-8")
    return mod, sub / "build" / name


def _clean_est_report(name: str = "demo_ip") -> dict:
    return {
        "schema_version": est.EST_SCHEMA_VERSION,
        "target": name,
        "tools": {"oss_cad_root": None, "yosys": None, "verilator": None},
        "any_hard_error": False,
        "any_unavailable": False,
        "any_high_risk": False,
        "disclaimer": "test disclaimer",
        "results": [{
            "module": name,
            "top": name,
            "part": "xcku5p-ffvb676-2-i",
            "family": "xcup",
            "family_note": None,
            "clock_ns": 8.0,
            "clock_name": "i_clk",
            "target_mhz": 125.0,
            "source_count": 1,
            "sources": [],
            "status": "ok",
            "verilator": {
                "status": "pass",
                "returncode": 0,
                "elapsed_s": 0.1,
                "error_count": 0,
                "blocking_warning_count": 0,
                "review_warning_count": 0,
                "advisory_warning_count": 0,
                "code_counts": {},
                "errors": [],
                "blocking_warnings": [],
                "review_warnings": [],
                "advisory_warnings": [],
            },
            "yosys": {
                "status": "pass",
                "returncode": 0,
                "elapsed_s": 0.2,
                "mode": "synth-xilinx",
                "ltp_module": name,
                "raw_ltp_levels": 4,
                "equiv_logic_levels": 4,
                "hop_breakdown": {
                    "lut": 4,
                    "carry4": 0,
                    "carry8": 0,
                    "lutram": 0,
                    "muxf": 0,
                    "other": 0,
                    "folded_carry8": 0,
                },
                "est_delay_ns": 1.57,
                "est_fmax_mhz": 637.0,
                "risk": "LOW",
                "risk_reason": "mock",
                "startpoint": "a",
                "endpoint": "b",
                "named_waypoints": [],
                "resources": {
                    "est_luts": 10,
                    "lut_primitives": 10,
                    "ffs": 5,
                    "srls": 0,
                    "carries": 0,
                    "muxfs": 0,
                    "lutram_prims": 0,
                    "brams": 0,
                    "urams": 0,
                    "dsps": 0,
                },
            },
        }],
    }


def _pregate_item(*, errors: list, error_count: int, verilator_status: str = "fail") -> dict:
    return {
        "results": [{
            "module": "m",
            "status": "fail",
            "verilator": {
                "status": verilator_status,
                "error_count": error_count,
                "blocking_warning_count": 0,
                "errors": errors,
                "blocking_warnings": [],
                "code_counts": {},
            },
            "yosys": {"status": "pass", "risk": "LOW"},
        }]
    }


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
        self.assertIn("t:IDDR* t:ODDR*", script_full)
        self.assertIn("t:RX_BITSLICE t:TX_BITSLICE t:BITSLICE_CONTROL t:GTYE4_*", script_full)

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

    def test_compute_est_cache_key_tracks_headers_tools_and_stubs_config(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            sub = root / "sub"
            mod = sub / "demo_ip"
            (mod / "rtl").mkdir(parents=True)
            (mod / "verif").mkdir(parents=True)
            (sub / ".fpga-workbench.json").write_text(
                json.dumps({"kind": "subsystem", "name": "sub"}), encoding="utf-8"
            )
            manifest = {
                "kind": "module",
                "name": "demo_ip",
                "top": "demo_ip",
                "clocks": {"i_clk": "8"},
                "part": "xcku5p-ffvb676-2-i",
            }
            manifest_path = mod / ".fpga-workbench.json"
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            (mod / "rtl/demo_ip.sv").write_text("module demo_ip; endmodule\n", encoding="utf-8")
            header = mod / "rtl/demo_cfg.svh"
            header.write_text("`define W 8\n", encoding="utf-8")
            tool_dir = root / "tools"
            tool_dir.mkdir()
            yosys = tool_dir / "yosys.exe"
            verilator = tool_dir / "verilator_bin.exe"
            yosys.write_bytes(b"yosys-v1")
            verilator.write_bytes(b"verilator-v1")
            tools = {
                "oss_cad_root": tool_dir,
                "yosys_bin": yosys,
                "yosys_env_paths": [],
                "verilator_bin": verilator,
                "verilator_root": None,
                "verilator_env_paths": [],
            }

            key0, meta = est.compute_est_cache_key(mod, tools=tools)
            self.assertIsNotNone(key0)
            self.assertEqual(len(key0), 64)
            self.assertEqual(meta["top"], "demo_ip")
            self.assertEqual(meta["family"], "xcup")
            self.assertEqual(meta["header_count"], 1)

            # Modifying a nested header must invalidate the cache key.
            nested = mod / "rtl/inc/defs.svh"
            nested.parent.mkdir(parents=True)
            nested.write_text("`define DEFS 1\n", encoding="utf-8")
            key_nested, meta_nested = est.compute_est_cache_key(mod, tools=tools)
            self.assertNotEqual(key0, key_nested)
            self.assertEqual(meta_nested["header_count"], 2)
            nested.write_text("`define DEFS 2\n", encoding="utf-8")
            key_nested2, _ = est.compute_est_cache_key(mod, tools=tools)
            self.assertNotEqual(key_nested, key_nested2)

            # Headers under skipped build/test/backup directories must not pollute the cache key.
            (mod / "verif/tb_defs.svh").write_text("`define VERIF_ONLY 1\n", encoding="utf-8")
            skipped_build = mod / "rtl/build/generated.svh"
            skipped_build.parent.mkdir(parents=True)
            skipped_build.write_text("`define GEN 1\n", encoding="utf-8")
            skipped_bak = mod / "rtl/_bak_old/legacy.svh"
            skipped_bak.parent.mkdir(parents=True)
            skipped_bak.write_text("`define OLD 1\n", encoding="utf-8")
            key_skipped, _ = est.compute_est_cache_key(mod, tools=tools)
            self.assertEqual(key_nested2, key_skipped)

            header.write_text("`define W 16\n", encoding="utf-8")
            key_header, _ = est.compute_est_cache_key(mod, tools=tools)
            self.assertNotEqual(key_skipped, key_header)

            key_fast, _ = est.compute_est_cache_key(mod, tools=tools, fast_coarse=True)
            self.assertNotEqual(key_header, key_fast)
            key_strict, _ = est.compute_est_cache_key(mod, tools=tools, verilator_strict=True)
            self.assertNotEqual(key_header, key_strict)
            key_timeout, _ = est.compute_est_cache_key(mod, tools=tools, timeout=60)
            self.assertNotEqual(key_header, key_timeout)

            yosys.write_bytes(b"yosys-v2-with-more-bytes")
            key_tool, _ = est.compute_est_cache_key(mod, tools=tools)
            self.assertNotEqual(key_header, key_tool)

            manifest["semantic"] = {"use_amd_stubs": False}
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            key_stubs, _ = est.compute_est_cache_key(mod, tools=tools)
            self.assertNotEqual(key_tool, key_stubs)

    def test_compute_est_cache_key_preserves_source_and_incdir_order(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            sub = root / "sub"
            mod = sub / "ordered_ip"
            (mod / "rtl/inc1").mkdir(parents=True)
            (mod / "rtl/inc2").mkdir(parents=True)
            (sub / ".fpga-workbench.json").write_text(
                json.dumps({"kind": "subsystem", "name": "sub"}), encoding="utf-8"
            )
            manifest_path = mod / ".fpga-workbench.json"
            manifest = {
                "kind": "module",
                "name": "ordered_ip",
                "top": "ordered_ip",
                "clocks": {"i_clk": "8"},
                "part": "xcku5p-ffvb676-2-i",
                "semantic": {
                    "sources": ["rtl/a.sv", "rtl/b.sv"],
                    "incdirs": ["rtl/inc1", "rtl/inc2"],
                },
            }
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            (mod / "rtl/a.sv").write_text("module ordered_ip; endmodule\n", encoding="utf-8")
            (mod / "rtl/b.sv").write_text("module helper_b; endmodule\n", encoding="utf-8")
            tool_dir = root / "tools"
            tool_dir.mkdir()
            yosys = tool_dir / "yosys.exe"
            verilator = tool_dir / "verilator_bin.exe"
            yosys.write_bytes(b"yosys")
            verilator.write_bytes(b"verilator")
            tools = {
                "oss_cad_root": tool_dir,
                "yosys_bin": yosys,
                "yosys_env_paths": [],
                "verilator_bin": verilator,
                "verilator_root": None,
                "verilator_env_paths": [],
            }

            key0, _ = est.compute_est_cache_key(mod, tools=tools)
            self.assertIsNotNone(key0)

            manifest["semantic"]["sources"] = ["rtl/b.sv", "rtl/a.sv"]
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            key_sources, _ = est.compute_est_cache_key(mod, tools=tools)
            self.assertNotEqual(key0, key_sources)

            manifest["semantic"]["sources"] = ["rtl/a.sv", "rtl/b.sv"]
            manifest["semantic"]["incdirs"] = ["rtl/inc2", "rtl/inc1"]
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            key_incdirs, _ = est.compute_est_cache_key(mod, tools=tools)
            self.assertNotEqual(key0, key_incdirs)
            self.assertNotEqual(key_sources, key_incdirs)

    def test_main_standalone_est_timing_uses_content_hash_cache_and_no_cache(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            mod, build_root = _make_module_tree(root)
            tools = _make_tools(root)
            calls = []
            report = _clean_est_report()

            def fake_estimate(*_args, **_kwargs):
                calls.append(1)
                return json.loads(json.dumps(report))

            cache_path = build_root / "est_timing_cache.json"
            out = io.StringIO()
            with mock.patch.object(est, "discover_tools", return_value=tools), \
                 mock.patch.object(est, "estimate_target", side_effect=fake_estimate), \
                 redirect_stdout(out):
                rc = est.main([str(mod)])
            self.assertEqual(rc, 0, out.getvalue())
            self.assertEqual(len(calls), 1)
            self.assertTrue(cache_path.is_file())
            payload = json.loads(cache_path.read_text(encoding="utf-8"))
            self.assertEqual(payload["cache_schema_version"], est.CACHE_SCHEMA_VERSION)
            self.assertEqual(payload["report"]["schema_version"], est.EST_SCHEMA_VERSION)
            self.assertNotIn("(cached)", out.getvalue())

            out2 = io.StringIO()
            with mock.patch.object(est, "discover_tools", return_value=tools), \
                 mock.patch.object(est, "estimate_target", side_effect=fake_estimate), \
                 redirect_stdout(out2):
                rc2 = est.main([str(mod)])
            self.assertEqual(rc2, 0, out2.getvalue())
            self.assertEqual(len(calls), 1)
            self.assertIn("(cached)", out2.getvalue())

            out3 = io.StringIO()
            with mock.patch.object(est, "discover_tools", return_value=tools), \
                 mock.patch.object(est, "estimate_target", side_effect=fake_estimate), \
                 redirect_stdout(out3):
                rc3 = est.main([str(mod), "--json"])
            self.assertEqual(rc3, 0, out3.getvalue())
            data3 = json.loads(out3.getvalue())
            self.assertTrue(data3["cached"])
            self.assertEqual(data3["schema_version"], est.EST_SCHEMA_VERSION)
            self.assertEqual(len(calls), 1)
            self.assertNotIn("cached", json.loads(cache_path.read_text(encoding="utf-8"))["report"])

            rtl = mod / "rtl/demo_ip.sv"
            rtl.write_text(rtl.read_text(encoding="utf-8") + "// cache invalidation\n", encoding="utf-8")
            out4 = io.StringIO()
            with mock.patch.object(est, "discover_tools", return_value=tools), \
                 mock.patch.object(est, "estimate_target", side_effect=fake_estimate), \
                 redirect_stdout(out4):
                rc4 = est.main([str(mod), "--json"])
            self.assertEqual(rc4, 0, out4.getvalue())
            data4 = json.loads(out4.getvalue())
            self.assertFalse(data4["cached"])
            self.assertEqual(len(calls), 2)
            key_after_rtl = json.loads(cache_path.read_text(encoding="utf-8"))["cache_key"]
            self.assertNotEqual(payload["cache_key"], key_after_rtl)

            out5 = io.StringIO()
            with mock.patch.object(est, "discover_tools", return_value=tools), \
                 mock.patch.object(est, "estimate_target", side_effect=fake_estimate), \
                 redirect_stdout(out5):
                rc5 = est.main([str(mod), "--no-cache", "--json"])
            self.assertEqual(rc5, 0, out5.getvalue())
            data5 = json.loads(out5.getvalue())
            self.assertFalse(data5["cached"])
            self.assertEqual(len(calls), 3)
            self.assertEqual(json.loads(cache_path.read_text(encoding="utf-8"))["cache_key"], key_after_rtl)

    def test_main_est_timing_no_cache_and_excluded_flags_never_read_or_write_cache(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            mod, build_root = _make_module_tree(root, "fresh_ip")
            tools = _make_tools(root)
            calls = []
            report = _clean_est_report("fresh_ip")

            def fake_estimate(*_args, **_kwargs):
                calls.append(1)
                return json.loads(json.dumps(report))

            cache_path = build_root / "est_timing_cache.json"
            cases = [
                [str(mod), "--no-cache", "--json"],
                [str(mod), "--no-verilator", "--json"],
                [str(mod), "--no-yosys", "--json"],
                [str(mod), "--fast-coarse", "--json"],
                [str(mod), "--clock-ns", "5", "--json"],
                [str(mod), "--top", "fresh_ip", "--json"],
                [str(mod), "--part", "xc7a100tfgg484-2", "--json"],
                [str(mod), "--family", "xc7", "--json"],
                [str(mod), "--verilator-strict", "--json"],
            ]
            for argv in cases:
                out = io.StringIO()
                with mock.patch.object(est, "discover_tools", return_value=tools), \
                     mock.patch.object(est, "estimate_target", side_effect=fake_estimate), \
                     redirect_stdout(out):
                    rc = est.main(argv)
                self.assertEqual(rc, 0, (argv, out.getvalue()))
                self.assertFalse(json.loads(out.getvalue())["cached"], argv)
                self.assertFalse(cache_path.exists(), argv)
            self.assertEqual(len(calls), len(cases))

            # Standalone module outside a subsystem must not create any build cache.
            solo = root / "solo_ip"
            (solo / "rtl").mkdir(parents=True)
            (solo / ".fpga-workbench.json").write_text(
                json.dumps({"kind": "module", "name": "solo_ip", "top": "solo_ip", "clocks": {"i_clk": "8"}, "part": "xc7a100tfgg484-2"}),
                encoding="utf-8",
            )
            (solo / "rtl/solo_ip.sv").write_text("module solo_ip; endmodule\n", encoding="utf-8")
            out_solo = io.StringIO()
            with mock.patch.object(est, "estimate_target", side_effect=fake_estimate), \
                 redirect_stdout(out_solo):
                rc_solo = est.main([str(solo)])
            self.assertEqual(rc_solo, 0, out_solo.getvalue())
            self.assertFalse((root / "build").exists())
            self.assertFalse((solo / "build").exists())

    def test_evaluate_pregate_blocks_real_verilator_errors_and_allows_only_missing_modules(self):
        missing_errors = [
            {"code": "MODMISSING", "file": "rtl/m.sv", "line": 3, "message": "missing module"},
            {"code": "OTHER", "file": "rtl/m.sv", "line": 4, "message": "Cannot find file containing module: ip_core"},
            {"code": "OTHER", "message": "Module not found: foo"},
            {"code": "OTHER", "message": "UNKNOWN MODULE bar"},
        ]
        for err in missing_errors:
            with self.subTest(missing=err):
                verdict = est.evaluate_pregate(_pregate_item(errors=[err], error_count=1))
                self.assertEqual(verdict["action"], "warn", verdict)
                self.assertTrue(any("缺模块" in reason for reason in verdict["reasons"]), verdict)

        blocking_cases = [
            ([{"code": "SYNTAX", "file": "rtl/m.sv", "line": 9, "message": "syntax error"}], 1),
            ([{"code": "UNDECLARED", "message": "undeclared signal foo"}], 1),
            ([], 2),
            ([{"code": "MODMISSING", "message": "Cannot find file containing module"}], 0),
            ([
                {"code": "MODMISSING", "message": "Cannot find file containing module"},
                {"code": "SYNTAX", "file": "rtl/m.sv", "line": 9, "message": "syntax error"},
            ], 2),
        ]
        for errors, count in blocking_cases:
            with self.subTest(errors=errors, count=count):
                verdict = est.evaluate_pregate(_pregate_item(errors=errors, error_count=count), allow_high_risk=True)
                self.assertEqual(verdict["action"], "block", verdict)
                self.assertTrue(any("真实 %Error" in reason for reason in verdict["reasons"]), verdict)

        malformed = est.evaluate_pregate({"results": [{"module": "m", "status": "ok"}]})
        self.assertEqual(malformed["action"], "warn")
        self.assertTrue(malformed["reasons"])

        yosys_fail = _pregate_item(errors=[], error_count=0)
        yosys_fail["results"][0]["verilator"]["status"] = "pass"
        yosys_fail["results"][0]["yosys"] = {"status": "fail", "error": "boom"}
        self.assertFalse(est.should_cache_report(yosys_fail))
        self.assertTrue(est.should_cache_report(_pregate_item(
            errors=[{"code": "MODMISSING", "message": "Cannot find file containing module"}],
            error_count=1,
        )))

    def test_scan_header_files_keeps_explicit_arch_incdir_and_skips_backup_substrings(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            mod, _ = _make_module_tree(
                root,
                "arch_ip",
                manifest_extra={"semantic": {"sources": ["rtl/arch_ip.sv"], "incdirs": ["rtl/arch"]}},
            )
            arch_dir = mod / "rtl/arch"
            arch_dir.mkdir(parents=True)
            header = arch_dir / "defs.svh"
            header.write_text("`define W 8\n", encoding="utf-8")
            tools = _make_tools(root)

            key0, meta0 = est.compute_est_cache_key(mod, tools=tools)
            self.assertEqual(meta0["header_count"], 1)
            header.write_text("`define W 16\n", encoding="utf-8")
            key1, _ = est.compute_est_cache_key(mod, tools=tools)
            self.assertNotEqual(key0, key1)

            nested = arch_dir / "inc"
            nested.mkdir()
            (nested / "nested.svh").write_text("`define N 1\n", encoding="utf-8")
            entries = est._scan_header_files([mod / "rtl"], explicit_incdirs=[nested])
            names = {Path(entry["path"]).name for entry in entries}
            self.assertIn("nested.svh", names)

            self.assertTrue(est._is_skipped_header_dir("foo_bak_bar"))
            self.assertTrue(est._is_skipped_header_dir("x_archive_y"))
            self.assertTrue(est._is_skipped_header_dir("arch"))
            self.assertFalse(est._is_skipped_header_dir("rtl"))

    def test_parse_verilator_output_ignores_exiting_summary_lines(self):
        missing_only = "\n".join([
            "%Error: rtl/top.sv:12:5: Cannot find file containing module: 'enc_ip'",
            "%Error: Exiting due to 1 error(s)",
        ])
        parsed_missing = est.parse_verilator_output(missing_only)
        self.assertEqual(len(parsed_missing["errors"]), 1)
        self.assertEqual(parsed_missing["code_counts"], {"ERROR": 1})
        verdict_missing = est.evaluate_pregate({
            "results": [{
                "module": "top",
                "status": "fail",
                "verilator": {
                    "status": "fail",
                    "error_count": len(parsed_missing["errors"]),
                    "blocking_warning_count": len(parsed_missing["blocking_warnings"]),
                    "errors": parsed_missing["errors"],
                    "blocking_warnings": parsed_missing["blocking_warnings"],
                    "code_counts": parsed_missing["code_counts"],
                },
                "yosys": {"status": "pass", "risk": "LOW"},
            }],
        })
        self.assertEqual(verdict_missing["action"], "warn", verdict_missing)
        self.assertTrue(any("缺模块" in reason for reason in verdict_missing["reasons"]), verdict_missing)

        syntax_only = "\n".join([
            "%Error: rtl/top.sv:9:1: syntax error, unexpected 'endmodule'",
            "%Error: Exiting due to 1 error(s)",
        ])
        parsed_syntax = est.parse_verilator_output(syntax_only)
        self.assertEqual(len(parsed_syntax["errors"]), 1)
        self.assertEqual(parsed_syntax["code_counts"], {"ERROR": 1})
        verdict_syntax = est.evaluate_pregate({
            "results": [{
                "module": "top",
                "status": "fail",
                "verilator": {
                    "status": "fail",
                    "error_count": len(parsed_syntax["errors"]),
                    "blocking_warning_count": len(parsed_syntax["blocking_warnings"]),
                    "errors": parsed_syntax["errors"],
                    "blocking_warnings": parsed_syntax["blocking_warnings"],
                    "code_counts": parsed_syntax["code_counts"],
                },
                "yosys": {"status": "pass", "risk": "LOW"},
            }],
        })
        self.assertEqual(verdict_syntax["action"], "block", verdict_syntax)
        self.assertTrue(any("真实 %Error" in reason for reason in verdict_syntax["reasons"]), verdict_syntax)

        warning_summary = "\n".join([
            "%Warning-WIDTHTRUNC: rtl/top.sv:55:10: Operator ASSIGNDLY expects 8 bits",
            "%Warning: Exiting due to 1 warning(s)",
        ])
        parsed_warning = est.parse_verilator_output(warning_summary)
        self.assertEqual(len(parsed_warning["review_warnings"]), 1)
        self.assertEqual(parsed_warning["advisory_warnings"], [])
        self.assertEqual(parsed_warning["code_counts"], {"WIDTHTRUNC": 1})

    def test_run_verilator_lint_records_full_missing_module_flag_before_truncation(self):
        closure = est.manifest_closure.Closure(
            target=Path("C:/demo/mod"),
            module_dir=Path("C:/demo/mod"),
            manifest={"kind": "module", "top": "top"},
            sources=[Path("C:/demo/mod/rtl/top.sv")],
            target_files=[Path("C:/demo/mod/rtl/top.sv")],
            top="top",
        )
        tools = {
            "verilator_bin": Path("C:/tools/verilator_bin.exe"),
            "verilator_root": None,
            "verilator_env_paths": [],
        }

        def lint(lines):
            proc = mock.Mock(returncode=1, stdout="\n".join(lines), stderr="")
            with mock.patch.object(est.subprocess, "run", return_value=proc):
                return est.run_verilator_lint(closure, "top", tools)

        missing_lines = [
            f"%Error: rtl/top.sv:{line}:5: Cannot find file containing module: 'ip_{line}'"
            for line in range(1, 17)
        ] + ["%Error: Exiting due to 16 error(s)"]
        res_missing = lint(missing_lines)
        self.assertEqual(res_missing["error_count"], 16)
        self.assertEqual(len(res_missing["errors"]), 15)
        self.assertTrue(res_missing["all_errors_missing_module"])
        self.assertEqual(res_missing["code_counts"], {"ERROR": 16})
        verdict_missing = est.evaluate_pregate({"results": [{
            "module": "top",
            "status": "fail",
            "verilator": res_missing,
            "yosys": {"status": "pass", "risk": "LOW"},
        }]})
        self.assertEqual(verdict_missing["action"], "warn", verdict_missing)
        self.assertTrue(any("缺模块" in reason for reason in verdict_missing["reasons"]), verdict_missing)

        mixed_lines = missing_lines[:15] + [
            "%Error: rtl/top.sv:99:1: syntax error, unexpected 'endmodule'",
            "%Error: Exiting due to 16 error(s)",
        ]
        res_mixed = lint(mixed_lines)
        self.assertEqual(res_mixed["error_count"], 16)
        self.assertEqual(len(res_mixed["errors"]), 15)
        self.assertFalse(res_mixed["all_errors_missing_module"])
        verdict_mixed = est.evaluate_pregate({"results": [{
            "module": "top",
            "status": "fail",
            "verilator": res_mixed,
            "yosys": {"status": "pass", "risk": "LOW"},
        }]})
        self.assertEqual(verdict_mixed["action"], "block", verdict_mixed)
        self.assertTrue(any("真实 %Error" in reason for reason in verdict_mixed["reasons"]), verdict_mixed)

    def test_evaluate_pregate_requires_full_proof_for_missing_module_warn(self):
        short = _pregate_item(
            errors=[{"code": "MODMISSING", "file": "rtl/m.sv", "line": 3, "message": "Cannot find file containing module"}],
            error_count=2,
        )
        verdict_short = est.evaluate_pregate(short)
        self.assertEqual(verdict_short["action"], "block", verdict_short)
        self.assertTrue(any("真实 %Error" in reason for reason in verdict_short["reasons"]), verdict_short)

        truncated = _pregate_item(
            errors=[
                {"code": "MODMISSING", "file": "rtl/m.sv", "line": line, "message": "Cannot find file containing module"}
                for line in range(1, 16)
            ],
            error_count=16,
        )
        truncated["results"][0]["verilator"]["all_errors_missing_module"] = False
        verdict_truncated = est.evaluate_pregate(truncated)
        self.assertEqual(verdict_truncated["action"], "block", verdict_truncated)

        proven = _pregate_item(
            errors=[
                {"code": "MODMISSING", "file": "rtl/m.sv", "line": line, "message": "Cannot find file containing module"}
                for line in range(1, 16)
            ],
            error_count=16,
        )
        proven["results"][0]["verilator"]["all_errors_missing_module"] = True
        verdict_proven = est.evaluate_pregate(proven)
        self.assertEqual(verdict_proven["action"], "warn", verdict_proven)

    def test_evaluate_pregate_warns_when_either_tool_dict_or_status_is_invalid(self):
        good = {
            "module": "m",
            "status": "ok",
            "verilator": {
                "status": "pass",
                "error_count": 0,
                "blocking_warning_count": 0,
                "errors": [],
                "blocking_warnings": [],
            },
            "yosys": {"status": "pass", "risk": "LOW"},
        }
        self.assertEqual(est.evaluate_pregate({"results": [json.loads(json.dumps(good))]})["action"], "pass")

        cases = []
        no_yosys = json.loads(json.dumps(good))
        del no_yosys["yosys"]
        cases.append(("missing_yosys", no_yosys))
        no_verilator = json.loads(json.dumps(good))
        del no_verilator["verilator"]
        cases.append(("missing_verilator", no_verilator))
        empty_yosys = json.loads(json.dumps(good))
        empty_yosys["yosys"] = {}
        cases.append(("empty_yosys", empty_yosys))
        empty_verilator = json.loads(json.dumps(good))
        empty_verilator["verilator"] = {}
        cases.append(("empty_verilator", empty_verilator))
        bad_verilator_status = json.loads(json.dumps(good))
        bad_verilator_status["verilator"]["status"] = "bogus"
        cases.append(("bad_verilator_status", bad_verilator_status))
        missing_yosys_status = json.loads(json.dumps(good))
        del missing_yosys_status["yosys"]["status"]
        cases.append(("missing_yosys_status", missing_yosys_status))
        for name, item in cases:
            with self.subTest(case=name):
                verdict = est.evaluate_pregate({"results": [item]})
                self.assertEqual(verdict["action"], "warn", (name, verdict))
                self.assertTrue(any("工具" in reason for reason in verdict["reasons"]), (name, verdict))

        hard = json.loads(json.dumps(good))
        del hard["yosys"]
        hard["verilator"].update({
            "status": "fail",
            "blocking_warning_count": 1,
            "blocking_warnings": [{"code": "LATCH", "file": "rtl/m.sv", "line": 1, "message": "latch"}],
        })
        self.assertEqual(est.evaluate_pregate({"results": [hard]})["action"], "block")

    def test_main_est_timing_part_override_never_reads_or_writes_slot_cache(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            mod, build_root = _make_module_tree(root, "part_ip")
            tools = _make_tools(root)
            calls = []
            report = _clean_est_report("part_ip")

            def fake_estimate(*_args, **_kwargs):
                calls.append(1)
                return json.loads(json.dumps(report))

            cache_path = build_root / "est_timing_cache.json"
            with mock.patch.object(est, "discover_tools", return_value=tools), \
                 mock.patch.object(est, "estimate_target", side_effect=fake_estimate), \
                 redirect_stdout(io.StringIO()):
                rc = est.main([str(mod), "--json"])
            self.assertEqual(rc, 0)
            self.assertTrue(cache_path.is_file())
            cached_payload = cache_path.read_text(encoding="utf-8")

            out = io.StringIO()
            with mock.patch.object(est, "discover_tools", return_value=tools) as discover_mock, \
                 mock.patch.object(est, "estimate_target", side_effect=fake_estimate), \
                 redirect_stdout(out):
                rc_part = est.main([str(mod), "--part", "xc7a100tfgg484-2", "--json"])
            self.assertEqual(rc_part, 0, out.getvalue())
            self.assertFalse(json.loads(out.getvalue())["cached"])
            self.assertEqual(len(calls), 2)
            self.assertEqual(discover_mock.call_count, 0)
            self.assertEqual(cache_path.read_text(encoding="utf-8"), cached_payload)


if __name__ == "__main__":
    unittest.main()
