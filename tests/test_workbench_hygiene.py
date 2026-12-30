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

    def test_sync_lint_parses_cdc_report_and_blocks_fake_pass(self):
        sub = self.root / "cdc_sub"
        self.assertEqual(self.run_cli("new", "--kind", "subsystem", "--subsystem", str(sub)).returncode, 0)
        self.assertEqual(
            self.run_cli(
                "new", "--kind", "module", "--subsystem", str(sub), "--name", "cdc_ip",
                "--clock", "i_clk=8",
            ).returncode,
            0,
        )
        mod = sub / "cdc_ip"
        # Upgrade manifest to 2 clocks so cmd_sync_lint exercises multi-clock CDC report parsing
        manifest_path = mod / ".fpga-workbench.json"
        mdata = json.loads(manifest_path.read_text(encoding="utf-8"))
        mdata["clocks"] = {"i_clk": 8, "i_clk_b": 5}
        manifest_path.write_text(json.dumps(mdata), encoding="utf-8")
        # Fake passing verif.md and synth.md so only CDC status determines overall verdict
        (mod / "verif/verif.md").write_text(
            "# cdc_ip — 验证与覆盖率报告\n\n- **结论**：PASS ｜ **日期**：2026-12-30 ｜ **工具**：QuestaSim\n",
            encoding="utf-8",
        )
        (mod / "synth/synth.md").write_text(
            "# cdc_ip — OOC 综合报告\n\n- **结论**：PASS ｜ **日期**：2026-12-30 ｜ **工具**：Vivado\n",
            encoding="utf-8",
        )
        # 1) Missing cdc.rpt -> 待运行 & overall PARTIAL
        self.assertEqual(self.run_cli("doc", "sync-lint", str(mod), "--check").returncode, 0)
        lint1 = (mod / "spec/lint.md").read_text(encoding="utf-8")
        self.assertIn("**总结论**：PARTIAL", lint1)
        self.assertIn("| CDC 检查 | 待运行 |", lint1)

        # 2) cdc.rpt with Unsafe > 0 -> FAIL & overall FAIL (no fake PASS!)
        rpt_dir = mod / "synth/reports"
        rpt_dir.mkdir(parents=True, exist_ok=True)
        (rpt_dir / "cdc.rpt").write_text(
            "| Source Clock | Dest Clock | Endpoints | Safe | Unsafe | Unknown |\n"
            "| --- | --- | --- | --- | --- | --- |\n"
            "| i_clk_a | i_clk_b | 10 | 8 | 2 | 0 |\n",
            encoding="utf-8",
        )
        self.assertEqual(self.run_cli("doc", "sync-lint", str(mod), "--check").returncode, 0)
        lint2 = (mod / "spec/lint.md").read_text(encoding="utf-8")
        self.assertIn("**总结论**：FAIL", lint2)
        self.assertIn("| CDC 检查 | FAIL | Unsafe=2 / Unknown=0 |", lint2)

        # 3) cdc.rpt with Unsafe=0 / Unknown=0 -> PASS & overall PASS
        (rpt_dir / "cdc.rpt").write_text(
            "| Source Clock | Dest Clock | Endpoints | Safe | Unsafe | Unknown |\n"
            "| --- | --- | --- | --- | --- | --- |\n"
            "| i_clk_a | i_clk_b | 10 | 10 | 0 | 0 |\n",
            encoding="utf-8",
        )
        self.assertEqual(self.run_cli("doc", "sync-lint", str(mod), "--check").returncode, 0)
        lint3 = (mod / "spec/lint.md").read_text(encoding="utf-8")
        self.assertIn("**总结论**：PASS", lint3)
        self.assertIn("| CDC 检查 | PASS | Unsafe=0 / Unknown=0 |", lint3)

    def test_doctor_d4_allows_positive_small_phase_shift_mcp(self):
        sub = self.root / "mcp_sub"
        self.assertEqual(self.run_cli("new", "--kind", "subsystem", "--subsystem", str(sub)).returncode, 0)
        self.assertEqual(
            self.run_cli(
                "new", "--kind", "module", "--subsystem", str(sub), "--name", "mcp_ip",
                "--clock", "i_clk_a=8", "--clock", "i_clk_b=8",
            ).returncode,
            0,
        )
        mod = sub / "mcp_ip"
        xdc = mod / "synth/mcp_ip.xdc"
        xdc.write_text(
            xdc.read_text(encoding="utf-8")
            + "\nset_multicycle_path 2 -setup -end -from [get_clocks i_clk_a] -to [get_clocks i_clk_b]\n"
            + "set_multicycle_path 0 -hold -end -from [get_clocks i_clk_a] -to [get_clocks i_clk_b]\n",
            encoding="utf-8",
        )
        res = self.run_cli("doctor", str(mod), "--skip-core", "--json")
        payload = json.loads(res.stdout)
        mcp_warns = [i for i in payload["issues"] if i["code"] == "D4" and "set_multicycle_path" in i["message"]]
        self.assertEqual(mcp_warns, [], mcp_warns)

    def test_doctor_d4_two_line_posedge_blocking_and_run_do_sva_check(self):
        sub = self.root / "verif_d4_sub"
        self.assertEqual(self.run_cli("new", "--kind", "subsystem", "--subsystem", str(sub)).returncode, 0)
        self.assertEqual(
            self.run_cli("new", "--kind", "module", "--subsystem", str(sub), "--name", "d4_ip", "--clock", "i_clk=8").returncode,
            0,
        )
        mod = sub / "d4_ip"
        # Scaffolded run.do must already include assertion count -fails check -> 0 SVA warnings
        res_clean = self.run_cli("doctor", str(mod), "--skip-core", "--json")
        clean_issues = json.loads(res_clean.stdout)["issues"]
        self.assertFalse(
            any(i["code"] == "D4" and "SVA 断言失败计数" in i["message"] for i in clean_issues),
            clean_issues,
        )

        # Strip SVA fail check from run.do and inject 2-line posedge blocking drive into TB
        (mod / "verif/run.do").write_text("onerror {quit -f -code 1}\nrun -all\nquit -f -code 0\n", encoding="utf-8")
        (mod / "verif/tb_bad_drive.sv").write_text(
            "module tb_bad;\n"
            "  task automatic drive_one();\n"
            "    @(posedge i_clk);\n"
            "    i_valid = 1'b1;\n"
            "  endtask\n"
            "endmodule\n",
            encoding="utf-8",
        )
        res_bad = self.run_cli("doctor", str(mod), "--skip-core", "--json")
        bad_issues = json.loads(res_bad.stdout)["issues"]
        self.assertTrue(
            any(i["code"] == "D4" and "SVA 断言失败计数" in i["message"] for i in bad_issues),
            bad_issues,
        )
        self.assertTrue(
            any(i["code"] == "D4" and i["severity"] == "ERROR" and "阻塞赋值" in i["message"] for i in bad_issues),
            bad_issues,
        )

    def test_v040_doc_ooc_d4_and_deps_sha256_gates(self):
        import workbench_doc
        import workbench_ooc_gate

        # 1) Dynamic MREG/PREG column lookup in DSP preliminary mapping table (shifted column order)
        log_path = self.root / "shifted_dsp.log"
        log_path.write_text(
            "DSP: Preliminary Mapping Report\n"
            "| Module | ExtraCol | Mapping | MREG | PREG |\n"
            "| --- | --- | --- | --- | --- |\n"
            "| u_mul | foo | A*B | 0 | 1 |\n"
            "Report End\n",
            encoding="utf-8",
        )
        audit = workbench_doc.parse_ooc_audit_findings(self.root, log_path)
        self.assertEqual(audit["dsp_no_mreg_or_preg"], 1)

        # 2) OOC gate device_sites aligns with UG949 Table 17 with zero 2x split on US+ CLB rows
        util_txt = "| CLB | 50 | 0 | 4000 | 1.25 |\n| CLB LUTs | 100 | 0 | 32000 | 0.31 |\n| CLB Registers | 500 | 0 | 64000 | 0.78 |\n"
        self.assertEqual(workbench_ooc_gate._parse_utilization_text(util_txt, "7series")["device_sites"], 8000)
        self.assertEqual(workbench_ooc_gate._parse_utilization_text(util_txt, "ultrascale_plus")["device_sites"], 8000)
        self.assertEqual(workbench_ooc_gate._parse_utilization_text(util_txt, "versal")["device_sites"], 1000)
        util_clb_only = "| CLB | 50 | 0 | 4000 | 1.25 |\n"
        self.assertEqual(workbench_ooc_gate._parse_utilization_text(util_clb_only, "ultrascale_plus")["device_sites"], 8000)
        util_luts_only = "| CLB LUTs | 100 | 0 | 32000 | 0.31 |\n"
        self.assertEqual(workbench_ooc_gate._parse_utilization_text(util_luts_only, "ultrascale_plus")["device_sites"], 8000)
        self.assertEqual(workbench_ooc_gate._parse_utilization_text(util_luts_only, "versal")["device_sites"], 1000)
        # UG906 2026.2 blocking rules include CDC-14, TIMING-42, TIMING-54, TIMING-56
        for rid in ("CDC-14", "TIMING-42", "TIMING-54", "TIMING-56"):
            self.assertIn(rid, workbench_doc._OOC_BLOCKING_IDS)
        self.assertIn("TIMING-42", workbench_doc._BOARD_METHODOLOGY_BLOCKING_IDS)

        # 2b) RQA parser handles real Vivado descriptive score cell and Overall QoR Assessment header
        rqa_file = self.root / "rqa_test.rpt"
        rqa_file.write_text(
            "| QoR Assessment Score | 3 - Design runs have a small chance of success |\n",
            encoding="utf-8",
        )
        self.assertEqual(workbench_doc.parse_rqa_report(rqa_file), {"score": 3})
        rqa_file.write_text("| Overall QoR Assessment | 4 - Good chance of timing closure |\n", encoding="utf-8")
        self.assertEqual(workbench_doc.parse_rqa_report(rqa_file), {"score": 4})

        # 2c) D4 set_bus_skew without set_max_delay -datapath_only, TIMING-42 get_pins (exempting get_clocks -of_objects), and TB local exemptions
        sub_xdc = self.root / "v040_xdc_sub"
        self.assertEqual(self.run_cli("new", "--kind", "subsystem", "--subsystem", str(sub_xdc)).returncode, 0)
        self.assertEqual(
            self.run_cli(
                "new", "--kind", "module", "--subsystem", str(sub_xdc), "--name", "bus_ip",
                "--clock", "i_clk_a=8", "--clock", "i_clk_b=5",
            ).returncode,
            0,
        )
        bmod = sub_xdc / "bus_ip"
        bxdc = bmod / "synth/bus_ip.xdc"
        bxdc.write_text(
            bxdc.read_text(encoding="utf-8") + "\nset_bus_skew -from [get_cells a] -to [get_cells b] 4.0\n",
            encoding="utf-8",
        )
        (bmod / "verif/tb_sample_ok.sv").write_text(
            "module tb_ok;\n"
            "  task automatic sample_out(output logic [7:0] obs);\n"
            "    int cyc;\n"
            "    logic [7:0] exp_data;\n"
            "    logic pkt_last;\n"
            "    @(posedge i_clk_a) cyc = cyc + 1;\n"
            "    @(posedge i_clk_a);\n"
            "    exp_data = ref_queue[idx];\n"
            "    pkt_last = (k == len - 1);\n"
            "    obs = o_tdata;\n"
            "  endtask\n"
            "endmodule\n",
            encoding="utf-8",
        )
        b_issues = json.loads(self.run_cli("doctor", str(bmod), "--skip-core", "--json").stdout)["issues"]
        self.assertTrue(any(i["code"] == "D4" and "set_bus_skew" in i["message"] for i in b_issues), b_issues)
        self.assertFalse(any(i["code"] == "D4" and "阻塞赋值" in i["message"] for i in b_issues), b_issues)

        # Nested get_clocks -of_objects [get_pins ...] must NOT trigger TIMING-42
        bxdc.write_text(
            bxdc.read_text(encoding="utf-8")
            + "\nset_max_delay -datapath_only 4.0 -from [get_clocks -of_objects [get_pins u_mmcm/CLKOUT0]] -to [get_clocks i_clk_b]\n",
            encoding="utf-8",
        )
        b_issues_ok = json.loads(self.run_cli("doctor", str(bmod), "--skip-core", "--json").stdout)["issues"]
        self.assertFalse(any(i["code"] == "D4" and "TIMING-42" in i["message"] for i in b_issues_ok), b_issues_ok)

        # Direct outer get_pins MUST trigger TIMING-42
        bxdc.write_text(
            bxdc.read_text(encoding="utf-8") + "\nset_max_delay -datapath_only 4.0 -from [get_pins u_a/Q] -to [get_cells u_b]\n",
            encoding="utf-8",
        )
        b_issues2 = json.loads(self.run_cli("doctor", str(bmod), "--skip-core", "--json").stdout)["issues"]
        self.assertTrue(any(i["code"] == "D4" and "TIMING-42" in i["message"] for i in b_issues2), b_issues2)

        # 3) D4 multi-clock set_max_delay missing -datapath_only & XPM run_synth.tcl missing auto_detect_xpm
        sub = self.root / "v040_sub"
        self.assertEqual(self.run_cli("new", "--kind", "subsystem", "--subsystem", str(sub)).returncode, 0)
        self.assertEqual(
            self.run_cli("new", "--kind", "module", "--subsystem", str(sub), "--name", "dep_pkg", "--clock", "i_clk=8").returncode,
            0,
        )
        dep_dir = sub / "dep_pkg"
        dep_m = json.loads((dep_dir / ".fpga-workbench.json").read_text(encoding="utf-8"))
        dep_m["is_package"] = True
        (dep_dir / ".fpga-workbench.json").write_text(json.dumps(dep_m, indent=2), encoding="utf-8")
        (dep_dir / "rtl/dep_pkg.sv").write_text("package dep_pkg;\n  localparam int W = 8;\nendpackage\n", encoding="utf-8")

        self.assertEqual(
            self.run_cli(
                "new", "--kind", "module", "--subsystem", str(sub), "--name", "cdc_ip",
                "--clock", "i_clk_a=8", "--clock", "i_clk_b=5",
            ).returncode,
            0,
        )
        mod = sub / "cdc_ip"
        mod_m = json.loads((mod / ".fpga-workbench.json").read_text(encoding="utf-8"))
        mod_m["deps"] = ["dep_pkg"]
        (mod / ".fpga-workbench.json").write_text(json.dumps(mod_m, indent=2), encoding="utf-8")
        (mod / "rtl/cdc_ip.sv").write_text(
            "module cdc_ip(input logic i_clk_a, input logic i_clk_b, input logic i_d, output logic o_q);\n"
            "  xpm_cdc_single u_s(.src_clk(i_clk_a), .src_in(i_d), .dest_clk(i_clk_b), .dest_out(o_q));\n"
            "endmodule\n",
            encoding="utf-8",
        )
        xdc = mod / "synth/cdc_ip.xdc"
        xdc.write_text(
            xdc.read_text(encoding="utf-8") + "\nset_max_delay 5.0 -from [get_clocks i_clk_a] -to [get_clocks i_clk_b]\n",
            encoding="utf-8",
        )
        tcl = mod / "synth/run_synth.tcl"
        tcl.write_text(tcl.read_text(encoding="utf-8").replace("auto_detect_xpm", "noop_removed"), encoding="utf-8")

        # Sync lint records deps_sha256, then mutating dep_pkg triggers D6 stale warning
        self.assertEqual(self.run_cli("doc", "sync-lint", str(mod)).returncode, 0)
        self.assertIn("deps_sha256:", (mod / "spec/lint.md").read_text(encoding="utf-8"))
        (dep_dir / "rtl/dep_pkg.sv").write_text("package dep_pkg;\n  localparam int W = 16;\nendpackage\n", encoding="utf-8")

        res = self.run_cli("doctor", str(mod), "--skip-core", "--json")
        issues = json.loads(res.stdout)["issues"]
        self.assertTrue(any(i["code"] == "D4" and "-datapath_only" in i["message"] for i in issues), issues)
        self.assertTrue(any(i["code"] == "D4" and "auto_detect_xpm" in i["message"] for i in issues), issues)
        self.assertTrue(any(i["code"] == "D6" and "deps_sha256" in i["message"] for i in issues), issues)

        # 4) V32a / V35a / V35b / V35c checker messages must NOT contain stale WAIVE hints
        check_dir = PLUGIN / "skills/fpga-rtl-rules/tools/format_tidy/fpga_rtl_format_check"
        for rule_file in (
            "fpga_rtl_format_check_construct_v32a.py",
            "fpga_rtl_format_check_construct_v35a.py",
            "fpga_rtl_format_check_construct_v35b.py",
            "fpga_rtl_format_check_construct_v35c.py",
        ):
            txt = (check_dir / rule_file).read_text(encoding="utf-8")
            self.assertNotIn("// WAIVE[", txt, rule_file)

    def test_v042_path_slicer_d6_status_board_xdc_and_p2_fixes(self):
        scripts_dir = str(PLUGIN / "skills/fpga-rtl-rules/scripts")
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        import workbench_clean
        import workbench_ooc_gate
        import workbench_path_slicer
        import workbench_status

        # 1) path_slicer progressive trimming never corrupts file/ref/pattern_hint/net metadata
        sv_file = self.root / "very_long_subsystem_directory_name/rtl/long_datapath_module_name.sv"
        sv_file.parent.mkdir(parents=True, exist_ok=True)
        sv_file.write_text("\n".join(f"assign sig_{i} = a_{i} + b_{i} + c_{i} + d_{i};" for i in range(1, 60)), encoding="utf-8")
        tsv = self.root / "crit_paths.tsv"
        tsv.write_text(
            "FILE\tLINE\tSLACK\tLOGIC_LEVELS\tLOGIC_PCT\n"
            f"{sv_file.as_posix()}\t20\t-0.500\t16\t62.0\n"
            f"{sv_file.as_posix()}\t45\t-0.300\t14\t58.0\n",
            encoding="utf-8",
        )
        sliced = workbench_path_slicer.build_crit_slice(tsv, max_tokens=200)
        self.assertTrue(sliced["slices"])
        for sl in sliced["slices"]:
            self.assertEqual(sl["file"], sv_file.resolve().as_posix())
            self.assertTrue(sl["ref"].startswith(sv_file.resolve().as_posix() + ":"))

        # 2) doctor D6 + status evidence: sync-lint alone must NOT make stale verif.md/synth.md green,
        #    and prose containing "未运行" in section 5 must NOT mark PASS doc as not_run
        sub = self.root / "v042_fresh_sub"
        self.assertEqual(self.run_cli("new", "--kind", "subsystem", "--subsystem", str(sub)).returncode, 0)
        self.assertEqual(
            self.run_cli("new", "--kind", "module", "--subsystem", str(sub), "--name", "m_fresh", "--clock", "i_clk=8").returncode,
            0,
        )
        mod = sub / "m_fresh"
        old_hash = "deadbeef1234"
        (mod / "verif/verif.md").write_text(
            f"# m_fresh — 验证报告\n\n- **结论**：PASS ｜ **日期**：2026-12-30 ｜ **工具**：QuestaSim ｜ `rtl_sha256: {old_hash}`\n\n"
            "## 1. 复现命令\n\n## 2. 仿真结果\n\n## 3. 覆盖率汇总\n\n## 4. 关键验证场景\n\n"
            "## 5. 验证边界与未覆盖项\n\n- 板级联调尚未运行。\n",
            encoding="utf-8",
        )
        (mod / "synth/synth.md").write_text(
            f"# m_fresh — 综合报告\n\n- **结论**：PASS ｜ **日期**：2026-12-30 ｜ **工具**：Vivado ｜ `rtl_sha256: {old_hash}`\n"
            "- **器件**：`xc7a100tfgg484-2`\n\n## 1. 复现命令\n\n## 2. 资源与时序汇总\n\n## 3. CDC 与告警说明\n\n## 4. 阶段限制\n",
            encoding="utf-8",
        )
        # Refresh ONLY spec/lint.md
        self.assertEqual(self.run_cli("doc", "sync-lint", str(mod)).returncode, 0)
        ev = workbench_status.evidence(mod, "verif", "verif.md", {".rpt", ".log"}, 0)
        self.assertEqual(ev["status"], "documented")
        doc_issues = json.loads(self.run_cli("doctor", str(mod), "--skip-core", "--json").stdout)["issues"]
        d6_paths = [i["path"] for i in doc_issues if i["code"] == "D6"]
        self.assertTrue(any("verif/verif.md" in p for p in d6_paths), doc_issues)
        self.assertTrue(any("synth/synth.md" in p for p in d6_paths), doc_issues)

        # 3) board XDC multiline set_input_delay missing -min AND {[get_pins ...]} TIMING-42
        self.assertEqual(
            self.run_cli("new", "--kind", "board", "--subsystem", str(sub), "--name", "b_xdc_prj").returncode,
            0,
        )
        bdir = sub / "b_xdc_prj"
        bxdc = bdir / "xdc/b_xdc_prj.xdc"
        bxdc.parent.mkdir(parents=True, exist_ok=True)
        bxdc.write_text(
            "create_clock -name clk_a -period 8.0 [get_ports i_clk_a]\n"
            "create_clock -name clk_b -period 5.0 [get_ports i_clk_b]\n"
            "set_input_delay -clock [get_clocks clk_a] -max 1.0 {\n"
            "  [get_ports i_din]\n"
            "}\n"
            "set_max_delay -datapath_only 4.0 -from {[get_pins u_a/Q]} -to [get_cells u_b]\n",
            encoding="utf-8",
        )
        b_issues = json.loads(self.run_cli("doctor", str(bdir), "--skip-core", "--json").stdout)["issues"]
        self.assertTrue(any(i["code"] == "D4" and "缺少 -min" in i["message"] for i in b_issues), b_issues)
        self.assertTrue(any(i["code"] == "D4" and "TIMING-42" in i["message"] for i in b_issues), b_issues)

        # 4) P2: .wdb in clean REMOVABLE_EXTENSIONS & rda_logic_levels range keys in workbench_ooc_gate
        self.assertIn(".wdb", workbench_clean.REMOVABLE_EXTENSIONS)
        rdir = self.root / "ooc_rda_rng"
        rdir.mkdir(parents=True, exist_ok=True)
        (rdir / "rda_logic_levels.json").write_text(json.dumps({"levels": {"10-12": 3, "13-15": 0}}), encoding="utf-8")
        res_ooc = workbench_ooc_gate.evaluate_module_ooc(
            reports_dir=rdir,
            manifest={"part": "xcku5p-ffvb676-2-i", "clocks": {"i_clk": 5.0}},
            timing={"wns": "1.200", "levels": "-"},
            util={},
        )
        self.assertEqual(res_ooc["timing"]["logic_levels"], 12)

    def test_v043_path_slicer_budget_status_tristate_and_d6_info(self):
        scripts_dir = str(PLUGIN / "skills/fpga-rtl-rules/scripts")
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        import workbench_path_slicer
        import workbench_status

        # 1) path_slicer: strict <= max_tokens invariant across tight and ultra-tiny budgets,
        #    and snippet micro-trimming avoids unnecessarily popping the last slice on 1-5 token bump.
        slicer_dir = self.root / "v043_slicer"
        slicer_dir.mkdir(parents=True, exist_ok=True)
        rtl_file = slicer_dir / "crit_mod.sv"
        rtl_lines = [f"    assign sig_{i} = in_{i} ^ 32'hA5A5_5A5A; // line {i}" for i in range(1, 25)]
        rtl_file.write_text("\n".join(rtl_lines) + "\n", encoding="utf-8")
        tsv = slicer_dir / "crit_paths.tsv"
        tsv.write_text(
            "FILE_NAME\tLINE_NUMBER\tSLACK\tLOGIC_LEVELS\tLOGIC_PCT\n"
            f"{rtl_file.name}\t10\t-0.300\t12\t75.0\n",
            encoding="utf-8",
        )
        base_payload = workbench_path_slicer.build_crit_slice(tsv, part="xcku5p-ffvb676-2-i", max_tokens=600)
        base_tokens = workbench_path_slicer.estimate_tokens(
            json.dumps(base_payload, ensure_ascii=False, separators=(",", ":"))
        )
        self.assertEqual(base_payload["estimated_tokens"], base_tokens)
        # Tight budget just 3 tokens below base_tokens should trim snippet/window rather than pop the slice
        tight_payload = workbench_path_slicer.build_crit_slice(
            tsv, part="xcku5p-ffvb676-2-i", max_tokens=max(80, base_tokens - 3)
        )
        tight_text = json.dumps(tight_payload, ensure_ascii=False, separators=(",", ":"))
        self.assertLessEqual(workbench_path_slicer.estimate_tokens(tight_text), max(80, base_tokens - 3))
        self.assertTrue(tight_payload["slices"], tight_payload)
        self.assertEqual(tight_payload["estimated_tokens"], workbench_path_slicer.estimate_tokens(tight_text))
        # Ultra-tiny budget (10 tokens = MIN_MAX_TOKENS) strictly satisfies <= 10 and keeps estimated_tokens,
        # while < 10 raises ValueError consistently across build_crit_slice and dump_crit_slice.
        tiny_payload = workbench_path_slicer.build_crit_slice(tsv, part="xcku5p-ffvb676-2-i", max_tokens=10)
        tiny_text = json.dumps(tiny_payload, ensure_ascii=False, separators=(",", ":"))
        self.assertLessEqual(workbench_path_slicer.estimate_tokens(tiny_text), 10)
        self.assertEqual(tiny_payload["estimated_tokens"], workbench_path_slicer.estimate_tokens(tiny_text))
        with self.assertRaises(ValueError):
            workbench_path_slicer.build_crit_slice(tsv, part="xcku5p-ffvb676-2-i", max_tokens=9)
        with self.assertRaises(ValueError):
            workbench_path_slicer.dump_crit_slice(tiny_payload, None, max_tokens=9)
        # dump_crit_slice on mutated payload (2-digit -> 3-digit estimated_tokens jump) must strictly fit <= max_tokens
        mutated = workbench_path_slicer.build_crit_slice(tsv, part="xc7a", max_tokens=50)
        src_slice = dict(base_payload["slices"][0])
        mutated["slices"] = [dict(src_slice), dict(src_slice)]
        mutated_tok = workbench_path_slicer.estimate_tokens(
            json.dumps(mutated, ensure_ascii=False, separators=(",", ":"))
        )
        for budget in (max(120, mutated_tok - 1), max(120, mutated_tok - 5), 190):
            dumped = workbench_path_slicer.dump_crit_slice(mutated, None, max_tokens=budget)
            dumped_obj = json.loads(dumped)
            dumped_tok = workbench_path_slicer.estimate_tokens(dumped)
            self.assertLessEqual(dumped_tok, budget)
            self.assertEqual(dumped_obj["estimated_tokens"], dumped_tok)

        # 2) status evidence() tri-state: explicit mismatched rtl_sha256 overrides newer artifact mtime
        sub = self.root / "v043_status_sub"
        self.assertEqual(self.run_cli("new", "--kind", "subsystem", "--subsystem", str(sub)).returncode, 0)
        self.assertEqual(
            self.run_cli("new", "--kind", "module", "--subsystem", str(sub), "--name", "m_tri", "--clock", "i_clk=8").returncode,
            0,
        )
        mdir = sub / "m_tri"
        (mdir / "rtl/m_tri.sv").write_text("module m_tri(input logic i_clk, output logic o_y); assign o_y = 1'b0; endmodule\n", encoding="utf-8")
        # Write mismatched rtl_sha256 in verif.md AND create a newer artifact (simulating git checkout mtime)
        (mdir / "verif/verif.md").write_text("# Verif\n- **结论**：PASS\n- rtl_sha256: 000000000000\n", encoding="utf-8")
        sim_log = mdir / "verif/sim.log"
        sim_log.write_text("PASS\n", encoding="utf-8")
        rtl_ns = (mdir / "rtl/m_tri.sv").stat().st_mtime_ns
        os.utime(sim_log, ns=(rtl_ns + 5_000_000_000, rtl_ns + 5_000_000_000))
        # Legacy synth.md WITHOUT rtl_sha256 and newer artifact stays evidence_present (absent -> mtime)
        (mdir / "synth/synth.md").write_text("# Synth\n- **结论**：PASS\n", encoding="utf-8")
        synth_rpt = mdir / "synth/timing.rpt"
        synth_rpt.write_text("WNS 1.0\n", encoding="utf-8")
        os.utime(synth_rpt, ns=(rtl_ns + 5_000_000_000, rtl_ns + 5_000_000_000))

        st = workbench_status.collect(sub)
        m_st = [m for m in st["modules"] if m["path"] == "m_tri"][0]
        self.assertEqual(m_st["verification"]["status"], "possibly_stale")
        self.assertEqual(m_st["synthesis"]["status"], "evidence_present")

        # 3) doctor D6: non-not-run synth.md without rtl_sha256 emits INFO (non-blocking),
        #    while plain "未运行。" verif.md does NOT emit D6 INFO.
        doc_res = self.run_cli("doctor", str(mdir), "--skip-core", "--json")
        doc_data = json.loads(doc_res.stdout)
        d6_info = [
            i for i in doc_data["issues"]
            if i["code"] == "D6" and i["severity"] == "INFO" and "synth/synth.md" in i["path"]
        ]
        self.assertTrue(d6_info, doc_data["issues"])
        (mdir / "verif/verif.md").write_text("未运行。\n", encoding="utf-8")
        doc_res2 = self.run_cli("doctor", str(mdir), "--skip-core", "--json")
        doc_data2 = json.loads(doc_res2.stdout)
        d6_verif_info = [
            i for i in doc_data2["issues"]
            if i["code"] == "D6" and "verif/verif.md" in i["path"]
        ]
        self.assertFalse(d6_verif_info, doc_data2["issues"])


if __name__ == "__main__":
    unittest.main()
