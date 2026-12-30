"""Tests for doctor, clean, doc, scaffold kinds, and hook hygiene checks."""

import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
import uuid


PLUGIN = Path(__file__).resolve().parents[1]
CLI = PLUGIN / "scripts/fpga_wb.py"
HOOK_CONFIG = json.loads((PLUGIN / "hooks.json").read_text(encoding="utf-8"))


class WorkbenchHygieneTest(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()

    def run_cli(self, *args):
        return subprocess.run(
            [sys.executable, "-B", str(CLI), *map(str, args)],
            cwd=self.root,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )

    def test_subsystem_module_board_scaffold_and_doctor_pass(self):
        sub = self.root / "demo_sub"
        self.assertEqual(self.run_cli("new", "--kind", "subsystem", "--subsystem", str(sub)).returncode, 0)
        self.assertEqual(
            self.run_cli("new", "--kind", "module", "--subsystem", str(sub), "--name", "demo_ip", "--clock", "i_clk=8").returncode,
            0,
        )
        self.assertEqual(
            self.run_cli("new", "--kind", "board", "--subsystem", str(sub), "--name", "demo_top_prj", "--part", "xc7a100tfgg484-2").returncode,
            0,
        )
        # Sync lint with real RTL SHA256
        self.assertEqual(self.run_cli("doc", "sync-lint", str(sub / "demo_ip"), "--check").returncode, 0)
        doc = self.run_cli("doctor", str(sub), "--strict", "--json")
        self.assertEqual(doc.returncode, 0, doc.stdout + doc.stderr)
        payload = json.loads(doc.stdout)
        self.assertTrue(payload["passed"])
        self.assertEqual(payload["errors"], 0)
        self.assertEqual(payload["warnings"], 0)

    def test_doctor_detects_mirror_dated_md_and_clean_preserves_sources(self):
        sub = self.root / "demo_sub"
        self.run_cli("new", "--kind", "subsystem", "--subsystem", str(sub))
        self.run_cli("new", "--kind", "module", "--subsystem", str(sub), "--name", "demo_ip", "--clock", "i_clk=8")
        self.run_cli("new", "--kind", "board", "--subsystem", str(sub), "--name", "demo_top_prj")

        # Inject violations: RTL mirror, dated md, module-level build/ (EXTRA), and temp files
        (sub / "demo_top_prj/rtl/demo_ip.sv").write_text("// mirror", encoding="utf-8")
        (sub / "demo_ip/spec/BOARD_2026_12_08.md").write_text("# log\n", encoding="utf-8")
        (sub / "demo_ip/verif/comp.py").write_text("print(1)\n", encoding="utf-8")
        (sub / "demo_ip/build/verif").mkdir(parents=True, exist_ok=True)
        (sub / "demo_ip/build/verif/sim.log").write_text("ok", encoding="utf-8")
        (sub / "build/demo_ip/verif").mkdir(parents=True, exist_ok=True)
        (sub / "build/demo_ip/verif/sim.log").write_text("ok", encoding="utf-8")
        (sub / "demo_ip/synth/.Xil").mkdir(parents=True, exist_ok=True)
        (sub / "demo_ip/synth/.Xil/tmp.txt").write_text("x", encoding="utf-8")

        doc = self.run_cli("doctor", str(sub), "--skip-core", "--json")
        self.assertEqual(doc.returncode, 1)
        codes = {i["code"] for i in json.loads(doc.stdout)["issues"]}
        self.assertTrue({"D1", "D2", "D3"}.issubset(codes), codes)

        # Clean dry-run & apply
        dry = self.run_cli("clean", str(sub), "--dry-run", "--json")
        self.assertEqual(dry.returncode, 0)
        self.assertTrue((sub / "build/demo_ip/verif/sim.log").exists())

        applied = self.run_cli("clean", str(sub), "--apply", "--json")
        self.assertEqual(applied.returncode, 0)
        self.assertFalse((sub / "build").exists())
        self.assertFalse((sub / "demo_ip/build").exists())
        self.assertFalse((sub / "demo_ip/synth/.Xil").exists())
        # Protected scripts/sources & .gitkeep must remain intact
        self.assertTrue((sub / "demo_ip/rtl/demo_ip.sv").is_file())
        self.assertTrue((sub / "demo_ip/verif/run.do").is_file())
        self.assertTrue((sub / "demo_ip/verif/comp.py").is_file())
        self.assertTrue((sub / "demo_ip/verif/models/.gitkeep").is_file())

    def test_rigid_schema_missing_extra_and_init_skeleton(self):
        sub = self.root / "demo_sub"
        self.assertEqual(self.run_cli("new", "--kind", "subsystem", "--subsystem", str(sub)).returncode, 0)
        self.assertEqual(
            self.run_cli("new", "--kind", "module", "--subsystem", str(sub), "--name", "demo_ip", "--clock", "i_clk=8").returncode,
            0,
        )
        self.assertEqual(
            self.run_cli("new", "--kind", "board", "--subsystem", str(sub), "--name", "demo_top_prj").returncode,
            0,
        )
        self.assertEqual(self.run_cli("doc", "sync-lint", str(sub / "demo_ip"), "--check").returncode, 0)

        # Optional rtl/arch/ is allowed without error; rtl/misc/ is rejected as EXTRA
        (sub / "demo_ip/rtl/arch/xilinx7").mkdir(parents=True)
        (sub / "demo_ip/rtl/arch/xilinx7/phy_io.sv").write_text("// arch\n", encoding="utf-8")
        self.assertEqual(self.run_cli("doc", "sync-lint", str(sub / "demo_ip"), "--check").returncode, 0)
        self.assertEqual(self.run_cli("doctor", str(sub), "--strict", "--json").returncode, 0)

        (sub / "demo_ip/rtl/misc").mkdir()
        extra_doc = self.run_cli("doctor", str(sub), "--skip-core", "--json")
        self.assertEqual(extra_doc.returncode, 1)
        self.assertIn("EXTRA", extra_doc.stdout)
        (sub / "demo_ip/rtl/misc").rmdir()

        # Remove a rigid directory and a doc -> doctor fails with MISSING -> init-skeleton restores
        import shutil
        shutil.rmtree(sub / "demo_ip/verif/models")
        (sub / "demo_top_prj/doc/pitfalls.md").unlink()
        sentinel = sub / "demo_ip/spec/spec.md"
        original_spec = sentinel.read_text(encoding="utf-8")

        missing_doc = self.run_cli("doctor", str(sub), "--skip-core", "--json")
        self.assertEqual(missing_doc.returncode, 1)
        self.assertIn("MISSING", missing_doc.stdout)

        init_res = self.run_cli("init-skeleton", str(sub), "--json")
        self.assertEqual(init_res.returncode, 0, init_res.stderr)
        self.assertTrue((sub / "demo_ip/verif/models/.gitkeep").is_file())
        self.assertTrue((sub / "demo_top_prj/doc/pitfalls.md").is_file())
        self.assertEqual(sentinel.read_text(encoding="utf-8"), original_spec)

        final_doc = self.run_cli("doctor", str(sub), "--strict", "--json")
        self.assertEqual(final_doc.returncode, 0, final_doc.stdout)

        # Subsystem-level build/ is allowed; module-level build/ is rejected
        (sub / "build/demo_ip/verif").mkdir(parents=True, exist_ok=True)
        self.assertEqual(self.run_cli("doctor", str(sub), "--strict", "--json").returncode, 0)
        clean_dry = json.loads(self.run_cli("clean", str(sub), "--dry-run", "--json").stdout)
        self.assertEqual(clean_dry["targets"], ["build"])

    def test_run_vivado_isolates_cwd_under_subsystem_build(self):
        sub = self.root / "demo_sub"
        self.run_cli("new", "--kind", "subsystem", "--subsystem", str(sub))
        self.run_cli("new", "--kind", "module", "--subsystem", str(sub), "--name", "demo_ip", "--clock", "i_clk=8")
        self.run_cli("new", "--kind", "board", "--subsystem", str(sub), "--name", "demo_top_prj")

        mock = self.root / "mock_vivado.cmd"
        mock.write_text("@echo off\r\necho cwd=%CD%>vivado_cwd.txt\r\nexit /b 0\r\n", encoding="utf-8")

        res_synth = self.run_cli("run", "synth", str(sub / "demo_ip"), "--vivado", str(mock), "--skip-est")
        self.assertEqual(res_synth.returncode, 0, res_synth.stderr)
        synth_cwd = (sub / "build/demo_ip/synth/vivado_cwd.txt").read_text(encoding="utf-8").strip()
        self.assertEqual(synth_cwd, f"cwd={sub / 'build' / 'demo_ip' / 'synth'}")
        self.assertFalse((sub / "demo_ip/vivado_cwd.txt").exists())

        res_board = self.run_cli("run", "board", str(sub / "demo_top_prj"), "--step", "create", "--vivado", str(mock))
        self.assertEqual(res_board.returncode, 0, res_board.stderr)
        board_cwd = (sub / "build/demo_top_prj/vivado/vivado_cwd.txt").read_text(encoding="utf-8").strip()
        self.assertEqual(board_cwd, f"cwd={sub / 'build' / 'demo_top_prj' / 'vivado'}")
        self.assertFalse((sub / "demo_top_prj/vivado_cwd.txt").exists())

    def test_spec_requires_diagram_seven_sections_and_no_abs_paths(self):
        sub = self.root / "demo_sub"
        self.run_cli("new", "--kind", "subsystem", "--subsystem", str(sub))
        self.run_cli("new", "--kind", "module", "--subsystem", str(sub), "--name", "demo_ip", "--clock", "i_clk=8")
        self.run_cli("doc", "sync-lint", str(sub / "demo_ip"), "--check")
        spec = sub / "demo_ip/spec/spec.md"
        # Missing diagram & section 7 & absolute path
        spec.write_text("# demo_ip\n\nC:\\Work\\demo\\rtl\\demo_ip.sv\n\n## 1. 功能\n", encoding="utf-8")
        doc = self.run_cli("doctor", str(sub), "--skip-core", "--json")
        self.assertEqual(doc.returncode, 1)
        msgs = " ".join(i["message"] for i in json.loads(doc.stdout)["issues"])
        self.assertIn("缺少标准标题", msgs)
        self.assertIn("功能框架图", msgs)
        self.assertIn("绝对路径", msgs)

    def test_add_change_updates_spec_revision_history_and_warns_over_12(self):
        sub = self.root / "demo_sub"
        self.run_cli("new", "--kind", "subsystem", "--subsystem", str(sub))
        self.run_cli("new", "--kind", "module", "--subsystem", str(sub), "--name", "demo_ip", "--clock", "i_clk=8")
        self.run_cli("doc", "sync-lint", str(sub / "demo_ip"), "--check")

        res = self.run_cli(
            "doc", "add-change", str(sub / "demo_ip"),
            "--version", "v1.1", "--summary", "改用同步读 BRAM", "--date", "2026-12-08",
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        spec_text = (sub / "demo_ip/spec/spec.md").read_text(encoding="utf-8")
        self.assertIn("**版本**：`v1.1`", spec_text)
        self.assertIn("| v1.1 | 2026-12-08 | 改用同步读 BRAM |", spec_text)
        self.assertEqual(self.run_cli("doctor", str(sub), "--strict", "--json").returncode, 0)

        for i in range(2, 15):
            self.run_cli("doc", "add-change", str(sub / "demo_ip"), "--version", f"v1.{i}", "--summary", f"change {i}")
        doc_strict = self.run_cli("doctor", str(sub), "--strict", "--skip-core", "--json")
        self.assertEqual(doc_strict.returncode, 1)
        self.assertIn("超过 12 条", doc_strict.stdout)

    def test_doc_update_synth_verif_and_hook_hygiene(self):
        sub = self.root / "demo_sub"
        self.run_cli("new", "--kind", "subsystem", "--subsystem", str(sub))
        self.run_cli("new", "--kind", "module", "--subsystem", str(sub), "--name", "demo_ip", "--clock", "i_clk=8")
        mod = sub / "demo_ip"
        reports = mod / "synth/reports"
        reports.mkdir(parents=True, exist_ok=True)
        (reports / "utilization.rpt").write_text(
            "| Slice LUTs* | 123 | 0 | 63400 |\n| Slice Registers | 456 | 0 | 126800 |\n"
            "| Register as Latch | 0 |\n| Block RAM Tile | 1.5 |\n| DSPs | 0 |\n",
            encoding="utf-8",
        )
        (reports / "timing_summary.rpt").write_text(
            "Design Timing Summary\n---------------------\n"
            "  1.234  0.000  0  500  0.055  0.000  0  500\n"
            "Logic Levels: 4\n",
            encoding="utf-8",
        )
        self.assertEqual(self.run_cli("doc", "update-synth", str(mod)).returncode, 0)
        synth_md = (mod / "synth/synth.md").read_text(encoding="utf-8")
        self.assertIn("`123 / 456 / 0 / 1.5 / 0`", synth_md)
        self.assertIn("`1.234 / 0.000 / 0.055 / 0.000 / - / 4`", synth_md)

        self.assertEqual(
            self.run_cli("doc", "add-pitfall", str(mod), "--title", "Reset", "--symptom", "X", "--cause", "Y", "--rule", "Z").returncode,
            0,
        )
        self.assertIn("### P1. Reset", (mod / "spec/pitfalls.md").read_text(encoding="utf-8"))

        # Test hook W01 on write_file
        conv = str(uuid.uuid4())
        art = self.root / "brain" / conv
        art.mkdir(parents=True)
        bad_doc = mod / "spec/BOARD_2026_12_08.md"
        bad_doc.write_text("# bad\n", encoding="utf-8")
        post_cmd = HOOK_CONFIG["fpga-rtl-post-edit"]["PostToolUse"][0]["hooks"][0]["command"]
        pre_cmd = HOOK_CONFIG["fpga-rtl-post-edit"]["PreInvocation"][0]["command"]
        post_payload = {
            "conversationId": conv,
            "workspacePaths": [str(sub)],
            "artifactDirectoryPath": str(art),
            "toolCall": {"name": "write_file", "args": {"TargetFile": str(bad_doc)}},
        }
        res_post = subprocess.run(post_cmd, shell=True, cwd=PLUGIN, input=json.dumps(post_payload), capture_output=True, text=True)
        self.assertEqual(res_post.returncode, 0, res_post.stderr)
        res_pre = subprocess.run(pre_cmd, shell=True, cwd=PLUGIN, input=json.dumps(post_payload), capture_output=True, text=True)
        self.assertEqual(res_pre.returncode, 0, res_pre.stderr)
        self.assertIn("W01", res_pre.stdout)

    def test_group2_wpws_synth_log_and_update_impl(self):
        sys.path.insert(0, str(PLUGIN / "skills/fpga-rtl-rules/scripts"))
        from workbench_doc import parse_drc_report, parse_synth_log_counts, parse_timing_report

        sub = self.root / "demo_sub"
        self.run_cli("new", "--kind", "subsystem", "--subsystem", str(sub))
        self.run_cli("new", "--kind", "module", "--subsystem", str(sub), "--name", "demo_ip", "--clock", "i_clk=8")
        self.run_cli("new", "--kind", "board", "--subsystem", str(sub), "--name", "demo_top_prj", "--part", "xc7a100tfgg484-2")

        mod = sub / "demo_ip"
        (mod / "synth/reports/utilization.rpt").write_text(
            "| Slice LUTs* | 200 | 0 | 63400 |\n| Slice Registers | 300 | 0 | 126800 |\n"
            "| Register as Latch | 0 |\n| Block RAM Tile | 1 |\n| DSPs | 2 |\n",
            encoding="utf-8",
        )
        (mod / "synth/reports/timing_summary.rpt").write_text(
            "Design Timing Summary\n---------------------\n"
            "  2.500  0.000  0  100  0.120  0.000  0  100  3.100  0.000  0  50\n"
            "Logic Levels: 5\n",
            encoding="utf-8",
        )
        t12 = parse_timing_report(mod / "synth/reports/timing_summary.rpt")
        self.assertEqual(t12["wpws"], "3.100")

        synth_build = sub / "build/demo_ip/synth"
        synth_build.mkdir(parents=True, exist_ok=True)
        (synth_build / "run_synth.log").write_text(
            "119 Infos, 12 Warnings, 1 Critical Warnings and 0 Errors encountered.\n",
            encoding="utf-8",
        )
        self.assertEqual(parse_synth_log_counts(synth_build / "run_synth.log")["warnings"], "12")

        # Custom section 3 should be preserved across update-synth
        (mod / "synth/synth.md").write_text(
            "# demo_ip\n\n## 3. CDC 与告警说明\n\n- 自定义豁免：仅复位异步路径已约束。\n\n## 4. 阶段限制\n\n- x\n",
            encoding="utf-8",
        )
        self.assertEqual(self.run_cli("doc", "update-synth", str(mod)).returncode, 0)
        synth_md = (mod / "synth/synth.md").read_text(encoding="utf-8")
        self.assertIn("`2.500 / 0.000 / 0.120 / 0.000 / 3.100 / 5`", synth_md)
        self.assertIn("`0 / 1 / 12 / 0 (100)`", synth_md)
        self.assertIn("自定义豁免：仅复位异步路径已约束。", synth_md)

        board = sub / "demo_top_prj"
        rep_dir = board / "doc/reports"
        (rep_dir / "utilization_impl.rpt").write_text(
            "| Slice LUTs | 1000 | 0 | 63400 |\n| Slice Registers | 2000 | 0 | 126800 |\n"
            "| Register as Latch | 0 |\n| Block RAM Tile | 4.5 |\n| DSPs | 1 |\n",
            encoding="utf-8",
        )
        (rep_dir / "timing_summary_impl.rpt").write_text(
            "Design Timing Summary\n---------------------\n"
            "  0.403  0.000  0  42373  0.048  0.000  0  42324  0.264  0.000  0  18618\n",
            encoding="utf-8",
        )
        (rep_dir / "drc_impl.rpt").write_text(
            "+--------+----------+-------------------+--------+\n"
            "| DPIP-1 | Warning  | Input pipelining  | 2      |\n"
            "| RT-10  | Warning  | No routable loads | 5      |\n"
            "+--------+----------+-------------------+--------+\n",
            encoding="utf-8",
        )
        (rep_dir / "clock_interaction_impl.rpt").write_text("ok\n", encoding="utf-8")
        self.assertEqual(parse_drc_report(rep_dir / "drc_impl.rpt")["warning"], 7)

        (board / "doc/impl.md").write_text(
            "# demo_top_prj\n\n## 3. 交付产物\n\n- 自定义产物：`bit/custom.bit`\n",
            encoding="utf-8",
        )
        res_impl = self.run_cli("doc", "update-impl", str(board), "--clocks", "125 MHz", "--date", "2026-12-08")
        self.assertEqual(res_impl.returncode, 0, res_impl.stderr)
        impl_md = (board / "doc/impl.md").read_text(encoding="utf-8")
        self.assertIn("**结论**：PASS", impl_md)
        self.assertIn("`1000 / 2000 / 0 / 4.5 / 1`", impl_md)
        self.assertIn("`0.403 / 0.000 / 0.048 / 0.000 / 0.264`", impl_md)
        self.assertIn("`0 / 0 / 7`", impl_md)
        self.assertIn("自定义产物：`bit/custom.bit`", impl_md)
        self.assertEqual(self.run_cli("doctor", str(sub), "--skip-core", "--json").returncode, 0)

    def test_group3_templates_and_modelsim_ini_hygiene(self):
        sub = self.root / "demo_sub"
        self.run_cli("new", "--kind", "subsystem", "--subsystem", str(sub))
        self.run_cli("new", "--kind", "module", "--subsystem", str(sub), "--name", "demo_ip", "--clock", "i_clk=8")
        self.run_cli("new", "--kind", "board", "--subsystem", str(sub), "--name", "demo_top_prj", "--part", "xc7a100tfgg484-2")

        mod_run_do = (sub / "demo_ip/verif/run.do").read_text(encoding="utf-8")
        self.assertIn("-cover sbcef", mod_run_do)
        self.assertIn("others =", mod_run_do)
        self.assertIn("-modelsimini", mod_run_do)

        board = sub / "demo_top_prj"
        self.assertIn("LIB_RTL", (board / "prj/rtl_sources.tcl").read_text(encoding="utf-8"))
        self.assertIn("create_project", (board / "prj/create_project.tcl").read_text(encoding="utf-8"))
        self.assertIn("write_bitstream", (board / "prj/build_bit.tcl").read_text(encoding="utf-8"))
        self.assertIn("XILINX_LOCAL_USER_DATA", (board / "prj/run_vivado.ps1").read_text(encoding="utf-8"))
        board_run_do = (board / "verif/run.do").read_text(encoding="utf-8")
        self.assertIn("others =", board_run_do)
        self.assertIn("-modelsimini", board_run_do)

        # Stray modelsim.ini outside build/ must fail doctor D1, trigger hook W02, and be cleaned
        stray_ini = sub / "demo_ip/verif/modelsim.ini"
        stray_ini.write_text("[Library]\n", encoding="utf-8")
        doc = self.run_cli("doctor", str(sub), "--skip-core", "--json")
        self.assertEqual(doc.returncode, 1)
        self.assertIn("D1", {i["code"] for i in json.loads(doc.stdout)["issues"]})

        conv = str(uuid.uuid4())
        art = self.root / "brain" / conv
        art.mkdir(parents=True)
        post_cmd = HOOK_CONFIG["fpga-rtl-post-edit"]["PostToolUse"][0]["hooks"][0]["command"]
        pre_cmd = HOOK_CONFIG["fpga-rtl-post-edit"]["PreInvocation"][0]["command"]
        payload = {
            "conversationId": conv,
            "workspacePaths": [str(sub)],
            "artifactDirectoryPath": str(art),
            "toolCall": {"name": "write_file", "args": {"TargetFile": str(stray_ini)}},
        }
        subprocess.run(post_cmd, shell=True, cwd=PLUGIN, input=json.dumps(payload), capture_output=True, text=True)
        res_pre = subprocess.run(pre_cmd, shell=True, cwd=PLUGIN, input=json.dumps(payload), capture_output=True, text=True)
        self.assertIn("W02", res_pre.stdout)

        self.assertEqual(self.run_cli("clean", str(sub), "--apply", "--json").returncode, 0)
        self.assertFalse(stray_ini.exists())

    def test_subsystem_dev_log_scaffold_skeleton_and_doc_cli(self):
        sub = self.root / "devlog_sub"
        res_sub = self.run_cli("new", "--kind", "subsystem", "--subsystem", str(sub))
        self.assertEqual(res_sub.returncode, 0, res_sub.stderr)
        dev_log = sub / "DEV_LOG.md"
        self.assertTrue(dev_log.is_file())
        content0 = dev_log.read_text(encoding="utf-8")
        self.assertIn("## 速查索引", content0)
        self.assertIn("## 一、方案与架构决策记录（ADR）", content0)
        self.assertIn("## 二、问题排查与踩坑复盘（ISS）", content0)
        self.assertIn("## 三、待后续优化 / 已知折中项（Open Trade-offs）", content0)

        # Create a child module and verify add-adr & add-issue resolve up to subsystem DEV_LOG.md
        res_mod = self.run_cli(
            "new", "--kind", "module", "--subsystem", str(sub), "--name", "demo_ip", "--clock", "i_clk=5",
        )
        self.assertEqual(res_mod.returncode, 0, res_mod.stderr)
        mod = sub / "demo_ip"

        res_adr = self.run_cli(
            "doc", "add-adr", str(mod),
            "--title", "行缓存采用双 Bank BRAM",
            "--modules", "demo_ip",
            "--context", "KU5P 200MHz 吞吐 1 pixel/clk",
            "--chosen", "双 Bank BRAM 乒乓",
            "--benefits", "省 1200 LUTRAM，WNS +1.8ns",
            "--tradeoffs", "多占 2 块 BRAM36",
            "--rejected", "方案 B（LUTRAM）：布线拥塞且 WNS 不收敛",
            "--rejected", "方案 C（URAM）：最小深度浪费且跨 SLR",
            "--evidence", "OOC WNS +1.8ns",
            "--commit", "abc1234",
            "--date", "2026-12-29",
        )
        self.assertEqual(res_adr.returncode, 0, res_adr.stderr)
        self.assertIn("ADR-001", res_adr.stdout)

        res_iss = self.run_cli(
            "doc", "add-issue", str(mod),
            "--title", "for 循环组合链达 42 级导致时序违例",
            "--modules", "demo_ip",
            "--stage", "OOC综合",
            "--symptom", "WNS -2.3ns, Logic Levels 42",
            "--cause", "always_comb 内串行累加进位链",
            "--fix", "改二叉树并拆两级流水",
            "--verify", "重跑 OOC WNS +1.2ns，已同步 pitfalls.md",
            "--commit", "def5678",
            "--date", "2026-12-29",
        )
        self.assertEqual(res_iss.returncode, 0, res_iss.stderr)
        self.assertIn("ISS-001", res_iss.stdout)

        text = dev_log.read_text(encoding="utf-8")
        self.assertIn("| `ADR-001` | 2026-12-29 | 架构选型 | `demo_ip` | 行缓存采用双 Bank BRAM | 已定案 |", text)
        self.assertIn("| `ISS-001` | 2026-12-29 | OOC综合 | `demo_ip` | for 循环组合链达 42 级导致时序违例 | 已解决 |", text)
        self.assertIn("### [ADR-001] 2026-12-29 | 行缓存采用双 Bank BRAM", text)
        self.assertIn("方案 B（LUTRAM）", text)
        self.assertIn("方案 C（URAM）", text)
        self.assertIn("### [ISS-001] 2026-12-29 | for 循环组合链达 42 级导致时序违例", text)

        # Bare subsystem missing DEV_LOG.md is restored cleanly by init-skeleton
        sub2 = self.root / "devlog_sub_init"
        sub2.mkdir()
        (sub2 / ".fpga-workbench.json").write_text('{"kind": "subsystem", "name": "devlog_sub_init"}\n', encoding="utf-8")
        res_init = self.run_cli("init-skeleton", str(sub2), "--json")
        self.assertEqual(res_init.returncode, 0, res_init.stderr)
        self.assertIn("DEV_LOG.md", json.loads(res_init.stdout)["created"])
        self.assertTrue((sub2 / "DEV_LOG.md").is_file())

    def test_doc_reproduction_commands_use_fsk_wb_run_and_add_td(self):
        sub = self.root / "run_doc_sub"
        self.assertEqual(self.run_cli("new", "--kind", "subsystem", "--subsystem", str(sub)).returncode, 0)
        self.assertEqual(
            self.run_cli("new", "--kind", "module", "--subsystem", str(sub), "--name", "demo_ip", "--clock", "i_clk=8").returncode,
            0,
        )
        self.assertEqual(
            self.run_cli("new", "--kind", "board", "--subsystem", str(sub), "--name", "demo_top_prj").returncode,
            0,
        )
        mod = sub / "demo_ip"
        board = sub / "demo_top_prj"

        verif_tmpl = (mod / "verif/verif.md").read_text(encoding="utf-8")
        self.assertIn("fpga_wb.py run sim demo_ip", verif_tmpl)
        self.assertIn("verif/run_all.ps1", verif_tmpl)
        synth_tmpl = (mod / "synth/synth.md").read_text(encoding="utf-8")
        self.assertIn("fpga_wb.py run synth demo_ip", synth_tmpl)
        self.assertIn("synth/run_synth.ps1", synth_tmpl)

        reports = mod / "synth/reports"
        reports.mkdir(parents=True, exist_ok=True)
        util_rpt = reports / "utilization.rpt"
        util_rpt.write_text(
            "| Slice LUTs* | 123 | 0 | 63400 |\n| Slice Registers | 456 | 0 | 126800 |\n"
            "| Register as Latch | 0 |\n| Block RAM Tile | 1.5 |\n| DSPs | 0 |\n",
            encoding="utf-8",
        )
        (reports / "timing_summary.rpt").write_text(
            "Design Timing Summary\n---------------------\n"
            "  1.234  0.000  0  500  0.055  0.000  0  500\nLogic Levels: 4\n",
            encoding="utf-8",
        )
        res_synth = self.run_cli("doc", "update-synth", str(mod))
        self.assertEqual(res_synth.returncode, 0, res_synth.stderr)
        synth_md = (mod / "synth/synth.md").read_text(encoding="utf-8")
        self.assertIn("python -B <skill>/scripts/fpga_wb.py run synth demo_ip", synth_md)
        self.assertIn("synth/run_synth.ps1", synth_md)

        rtl = mod / "rtl/demo_ip.sv"
        rtl.write_text(rtl.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        old = util_rpt.stat().st_mtime - 100
        os.utime(util_rpt, (old, old))
        res_stale = self.run_cli("doc", "update-synth", str(mod))
        self.assertEqual(res_stale.returncode, 0, res_stale.stderr)
        self.assertIn("fpga_wb.py run synth demo_ip", res_stale.stderr)

        res_verif = self.run_cli("doc", "update-verif", str(mod))
        self.assertEqual(res_verif.returncode, 0, res_verif.stderr)
        verif_md = (mod / "verif/verif.md").read_text(encoding="utf-8")
        self.assertIn("python -B <skill>/scripts/fpga_wb.py run sim demo_ip", verif_md)
        self.assertIn("verif/run_all.ps1", verif_md)

        res_impl = self.run_cli("doc", "update-impl", str(board), "--date", "2026-12-30")
        self.assertEqual(res_impl.returncode, 0, res_impl.stderr)
        impl_md = (board / "doc/impl.md").read_text(encoding="utf-8")
        self.assertIn("python -B <skill>/scripts/fpga_wb.py run board demo_top_prj --step create", impl_md)
        self.assertIn("python -B <skill>/scripts/fpga_wb.py run board demo_top_prj --step bit", impl_md)
        self.assertIn("prj/run_vivado.ps1", impl_md)

        dev_log = sub / "DEV_LOG.md"
        self.assertIn("<!-- DEV_LOG_TD_END -->", dev_log.read_text(encoding="utf-8"))
        res_td1 = self.run_cli(
            "doc", "add-td", str(mod),
            "--modules", "demo_ip",
            "--tradeoff", "先单拍实现",
            "--trigger", "频率提升到 250MHz",
            "--ref", "ADR-001",
            "--date", "2026-12-30",
        )
        self.assertEqual(res_td1.returncode, 0, res_td1.stderr)
        self.assertIn("TD-001", res_td1.stdout)
        text1 = dev_log.read_text(encoding="utf-8")
        self.assertIn("**最后更新**：2026-12-30", text1)
        self.assertIn("| `TD-001` | 2026-12-30 | 折中项 | `demo_ip` | 先单拍实现 | 待优化 |", text1)
        self.assertIn("| `TD-001` | `demo_ip` | 先单拍实现 | 频率提升到 250MHz | ADR-001 |", text1)
        self.assertLess(text1.index("| `TD-001` | `demo_ip` |"), text1.index("<!-- DEV_LOG_TD_END -->"))

        res_td2 = self.run_cli(
            "doc", "add-td", str(mod),
            "--modules", "demo_ip",
            "--tradeoff", "第二项折中",
            "--trigger", "后续优化",
            "--date", "2026-12-31",
        )
        self.assertEqual(res_td2.returncode, 0, res_td2.stderr)
        self.assertIn("TD-002", res_td2.stdout)
        text2 = dev_log.read_text(encoding="utf-8")
        self.assertIn("**最后更新**：2026-12-31", text2)
        self.assertIn("| `TD-002` | `demo_ip` | 第二项折中 | 后续优化 | - |", text2)
        self.assertLess(text2.index("TD-002"), text2.index("<!-- DEV_LOG_TD_END -->"))

    def test_doc_devlog_commands_reject_non_subsystem_target(self):
        solo = self.root / "solo_mod"
        (solo / "rtl").mkdir(parents=True)
        (solo / ".fpga-workbench.json").write_text(
            json.dumps({
                "kind": "module",
                "name": "solo_mod",
                "top": "solo_mod",
                "clocks": {"i_clk": "8"},
                "part": "xc7a100tfgg484-2",
            }),
            encoding="utf-8",
        )
        cases = [
            ("add-adr", ["--title", "t", "--modules", "solo_mod", "--context", "c", "--chosen", "a", "--benefits", "b", "--rejected", "r"]),
            ("add-issue", ["--title", "t", "--modules", "solo_mod", "--symptom", "s", "--cause", "c", "--fix", "f"]),
            ("add-td", ["--modules", "solo_mod", "--tradeoff", "x", "--trigger", "y"]),
        ]
        for subcmd, extra in cases:
            with self.subTest(subcmd=subcmd):
                res = self.run_cli("doc", subcmd, str(solo), *extra)
                self.assertNotEqual(res.returncode, 0)
                self.assertIn(
                    "未找到 kind=subsystem 的子系统根目录，禁止在模块目录内创建 DEV_LOG.md",
                    res.stderr,
                )
                self.assertFalse((solo / "DEV_LOG.md").exists())


if __name__ == "__main__":
    unittest.main()
