"""Mock tests for run sim/synth est-timing pre-gate, content-hash cache and skip paths."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import types
import unittest
from unittest import mock


PLUGIN = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = PLUGIN / "skills/fpga-rtl-rules/scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import workbench_est_timing as est_timing  # noqa: E402
import workbench_run as runner  # noqa: E402


def _fake_tools(root: Path) -> dict:
    tool_dir = root / "_fake_tools"
    tool_dir.mkdir(parents=True, exist_ok=True)
    yosys = tool_dir / "yosys.exe"
    verilator = tool_dir / "verilator_bin.exe"
    for path in (yosys, verilator):
        if not path.exists():
            path.write_bytes(b"stub")
    return {
        "oss_cad_root": tool_dir,
        "yosys_bin": yosys,
        "yosys_env_paths": [],
        "verilator_bin": verilator,
        "verilator_root": None,
        "verilator_env_paths": [],
    }


def _verilator_result(status: str = "pass", *, blocking: int = 0, errors: int = 0) -> dict:
    blocking_warnings = []
    if blocking:
        blocking_warnings = [{
            "level": "warning",
            "code": "LATCH",
            "file": "rtl/demo_ip.sv",
            "line": 12,
            "message": "Latch inferred",
        }]
    error_items = []
    if errors:
        error_items = [{
            "level": "error",
            "code": "MODMISSING",
            "file": "rtl/demo_ip.sv",
            "line": 3,
            "message": "Cannot find file containing module",
        }]
    code_counts = {}
    if blocking:
        code_counts["LATCH"] = blocking
    if errors:
        code_counts["MODMISSING"] = errors
    return {
        "status": status,
        "returncode": 0 if status in ("pass", "warn") else 1,
        "elapsed_s": 0.05,
        "error_count": errors,
        "blocking_warning_count": blocking,
        "review_warning_count": 0,
        "advisory_warning_count": 0,
        "code_counts": code_counts,
        "errors": error_items,
        "blocking_warnings": blocking_warnings,
        "review_warnings": [],
        "advisory_warnings": [],
    }


def _yosys_result(status: str = "pass", *, risk: str = "LOW", **extra) -> dict:
    result = {
        "status": status,
        "returncode": 0 if status in ("pass", "too_large") else 1,
        "elapsed_s": 0.2,
    }
    if status == "pass":
        result.update({
            "mode": "synth-xilinx",
            "ltp_module": "demo_ip",
            "raw_ltp_levels": 4,
            "equiv_logic_levels": 4,
            "hop_breakdown": {
                "lut": 4, "carry4": 0, "carry8": 0, "lutram": 0,
                "muxf": 0, "other": 0, "folded_carry8": 0,
            },
            "est_delay_ns": 3.1,
            "est_fmax_mhz": 322.6,
            "risk": risk,
            "risk_reason": "mock risk reason",
            "startpoint": "a",
            "endpoint": "b",
            "named_waypoints": [],
            "resources": {
                "est_luts": 10, "lut_primitives": 10, "ffs": 5, "srls": 0,
                "carries": 0, "muxfs": 0, "lutram_prims": 0, "brams": 0,
                "urams": 0, "dsps": 0,
            },
        })
    elif status == "too_large":
        result["note"] = "模块规模较大，Yosys 快速综合超过 30s"
    elif status in ("unavailable", "fail"):
        result["error"] = f"mock {status} error"
    result.update(extra)
    return result


def _make_subsystem(base: Path, name: str = "sub") -> Path:
    sub = base / name
    sub.mkdir(parents=True, exist_ok=True)
    (sub / ".fpga-workbench.json").write_text(
        json.dumps({"kind": "subsystem", "name": name}),
        encoding="utf-8",
    )
    return sub


def _make_module(container: Path, name: str = "demo_ip", *, manifest_extra: dict | None = None) -> Path:
    mod = container / name
    (mod / "rtl").mkdir(parents=True, exist_ok=True)
    (mod / "verif").mkdir(parents=True, exist_ok=True)
    (mod / "synth").mkdir(parents=True, exist_ok=True)
    manifest = {
        "kind": "module",
        "name": name,
        "top": name,
        "spec": "spec/spec.md",
        "clocks": {"i_clk": "8"},
        "part": "xcku5p-ffvb676-2-i",
        "deps": [],
    }
    if manifest_extra:
        manifest.update(manifest_extra)
    (mod / ".fpga-workbench.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    (mod / "rtl" / f"{name}.sv").write_text(
        f"module {name} (\n"
        "    input  logic i_clk,\n"
        "    output logic o_q\n"
        ");\n"
        "    always_ff @(posedge i_clk) begin\n"
        "        o_q <= ~o_q;\n"
        "    end\n"
        "endmodule\n",
        encoding="utf-8",
    )
    (mod / "verif/run_all.ps1").write_text("# mock sim entry\n", encoding="utf-8")
    (mod / "synth/run_synth.tcl").write_text("# mock synth tcl\n", encoding="utf-8")
    return mod


class RunPregateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.tools = _fake_tools(self.root)
        self.discover_calls = 0
        self.verilator_calls = 0
        self.yosys_calls = 0
        self.launches: list[list[str]] = []
        self.verilator_result = _verilator_result("pass")
        self.yosys_result = _yosys_result("pass", risk="LOW")

    def _run(self, argv: list):
        verilator_result = self.verilator_result
        yosys_result = self.yosys_result

        def fake_discover(*_args, **_kwargs):
            self.discover_calls += 1
            return self.tools

        def fake_verilator(*_args, **_kwargs):
            self.verilator_calls += 1
            return json.loads(json.dumps(verilator_result))

        def fake_yosys(*_args, **_kwargs):
            self.yosys_calls += 1
            return json.loads(json.dumps(yosys_result))

        def fake_launch(cmd, **_kwargs):
            self.launches.append([str(part) for part in cmd])
            return types.SimpleNamespace(returncode=0)

        args = [str(part) for part in argv]
        if args and args[0] == "run":
            args = args[1:]
        out = io.StringIO()
        with mock.patch.object(est_timing, "discover_tools", side_effect=fake_discover), \
             mock.patch.object(est_timing, "run_verilator_lint", side_effect=fake_verilator), \
             mock.patch.object(est_timing, "run_yosys_est", side_effect=fake_yosys), \
             mock.patch.object(runner, "find_pwsh", return_value="fake-pwsh"), \
             mock.patch.object(runner, "find_vivado", return_value="fake-vivado"), \
             mock.patch.object(runner.subprocess, "run", side_effect=fake_launch), \
             redirect_stdout(out):
            rc = runner.main(args)
        return rc, out.getvalue()

    def test_sim_cache_write_hit_and_content_hash_invalidation(self):
        sub = _make_subsystem(self.root)
        mod = _make_module(sub)
        build_root = sub / "build/demo_ip"
        cache_path = build_root / "est_timing_cache.json"

        rc, out = self._run(["run", "sim", mod])
        self.assertEqual(rc, 0, out)
        self.assertEqual((self.verilator_calls, self.yosys_calls), (1, 1))
        self.assertEqual(len(self.launches), 1)
        self.assertTrue(cache_path.is_file())
        payload = json.loads(cache_path.read_text(encoding="utf-8"))
        self.assertEqual(set(payload), {"cache_schema_version", "cache_key", "report"})
        self.assertEqual(payload["cache_schema_version"], 1)
        self.assertEqual(payload["report"]["schema_version"], 2)
        key0 = payload["cache_key"]

        # Second run: cache hit, zero tool rerun.
        rc2, out2 = self._run(["run", "sim", mod])
        self.assertEqual(rc2, 0, out2)
        self.assertEqual((self.verilator_calls, self.yosys_calls), (1, 1))
        self.assertIn("(cached)", out2)
        self.assertEqual(len(self.launches), 2)

        # RTL content change -> cache miss and rerun.
        rtl = mod / "rtl/demo_ip.sv"
        rtl.write_text(rtl.read_text(encoding="utf-8") + "// rtl change\n", encoding="utf-8")
        rc3, out3 = self._run(["run", "sim", mod])
        self.assertEqual(rc3, 0, out3)
        self.assertEqual((self.verilator_calls, self.yosys_calls), (2, 2))
        self.assertNotIn("(cached)", out3)
        key1 = json.loads(cache_path.read_text(encoding="utf-8"))["cache_key"]
        self.assertNotEqual(key0, key1)

        # Header file add/change -> cache miss and rerun.
        header = mod / "rtl/demo_ip_cfg.svh"
        header.write_text("`define DEMO_W 8\n", encoding="utf-8")
        rc4, out4 = self._run(["run", "sim", mod])
        self.assertEqual(rc4, 0, out4)
        self.assertEqual((self.verilator_calls, self.yosys_calls), (3, 3))
        header.write_text("`define DEMO_W 16\n", encoding="utf-8")
        rc5, out5 = self._run(["run", "sim", mod])
        self.assertEqual(rc5, 0, out5)
        self.assertEqual((self.verilator_calls, self.yosys_calls), (4, 4))

        # Manifest clocks change -> cache miss and rerun.
        manifest_path = mod / ".fpga-workbench.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["clocks"] = {"i_clk": "5.0"}
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        rc6, out6 = self._run(["run", "sim", mod])
        self.assertEqual(rc6, 0, out6)
        self.assertEqual((self.verilator_calls, self.yosys_calls), (5, 5))

    def test_cache_key_invalidates_on_manifest_fields_and_cli_part(self):
        sub = _make_subsystem(self.root)
        mod = _make_module(sub)
        key0, meta0 = est_timing.compute_est_cache_key(mod, tools=self.tools)
        self.assertIsNotNone(key0)
        self.assertEqual(len(key0), 64)
        self.assertEqual(meta0["top"], "demo_ip")

        manifest_path = mod / ".fpga-workbench.json"
        base_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

        def write_manifest(**changes):
            data = json.loads(json.dumps(base_manifest))
            data.update(changes)
            manifest_path.write_text(json.dumps(data), encoding="utf-8")

        write_manifest(top="other_top")
        key_top, _ = est_timing.compute_est_cache_key(mod, tools=self.tools)
        self.assertNotEqual(key0, key_top)

        write_manifest(part="xc7a100tfgg484-2")
        key_part, _ = est_timing.compute_est_cache_key(mod, tools=self.tools)
        self.assertNotEqual(key0, key_part)

        write_manifest(clocks={"i_clk": "4.0"})
        key_clk, _ = est_timing.compute_est_cache_key(mod, tools=self.tools)
        self.assertNotEqual(key0, key_clk)

        write_manifest()
        key_cli, _ = est_timing.compute_est_cache_key(mod, part="xc7a100tfgg484-2", tools=self.tools)
        self.assertNotEqual(key0, key_cli)

        key_again, _ = est_timing.compute_est_cache_key(mod, tools=self.tools)
        self.assertEqual(key0, key_again)

    def test_synth_pregate_uses_part_override_and_cache(self):
        sub = _make_subsystem(self.root)
        mod = _make_module(sub)
        cache_path = sub / "build/demo_ip/est_timing_cache.json"

        rc, out = self._run(["run", "synth", mod, "--vivado", "fake-vivado"])
        self.assertEqual(rc, 0, out)
        self.assertEqual((self.verilator_calls, self.yosys_calls), (1, 1))
        self.assertTrue(cache_path.is_file())
        self.assertTrue((sub / "build/demo_ip/synth").is_dir())
        self.assertIn("-tclargs", self.launches[-1])
        self.assertIn("xcku5p-ffvb676-2-i", self.launches[-1])

        rc2, out2 = self._run(["run", "synth", mod, "--vivado", "fake-vivado"])
        self.assertEqual(rc2, 0, out2)
        self.assertEqual((self.verilator_calls, self.yosys_calls), (1, 1))
        self.assertIn("(cached)", out2)

        rc3, out3 = self._run([
            "run", "synth", mod, "--vivado", "fake-vivado", "--part", "xc7a100tfgg484-2",
        ])
        self.assertEqual(rc3, 0, out3)
        self.assertEqual((self.verilator_calls, self.yosys_calls), (2, 2))
        self.assertNotIn("(cached)", out3)
        self.assertIn("-tclargs", self.launches[-1])
        self.assertEqual(self.launches[-1][-1], "xc7a100tfgg484-2")
        self.assertNotIn("xcku5p-ffvb676-2-i", self.launches[-1])

    def test_corrupt_or_mismatched_cache_is_miss_and_rebuilt(self):
        sub = _make_subsystem(self.root)
        mod = _make_module(sub)
        build_root = sub / "build/demo_ip"
        build_root.mkdir(parents=True, exist_ok=True)
        cache_path = build_root / "est_timing_cache.json"
        cache_path.write_text("{ broken json", encoding="utf-8")

        rc, out = self._run(["run", "sim", mod])
        self.assertEqual(rc, 0, out)
        self.assertEqual((self.verilator_calls, self.yosys_calls), (1, 1))
        payload = json.loads(cache_path.read_text(encoding="utf-8"))
        self.assertEqual(payload["cache_schema_version"], 1)

        payload["cache_schema_version"] = 99
        cache_path.write_text(json.dumps(payload), encoding="utf-8")
        rc2, out2 = self._run(["run", "sim", mod])
        self.assertEqual(rc2, 0, out2)
        self.assertEqual((self.verilator_calls, self.yosys_calls), (2, 2))

        payload = json.loads(cache_path.read_text(encoding="utf-8"))
        payload["cache_key"] = "0" * 64
        cache_path.write_text(json.dumps(payload), encoding="utf-8")
        rc3, out3 = self._run(["run", "sim", mod])
        self.assertEqual(rc3, 0, out3)
        self.assertEqual((self.verilator_calls, self.yosys_calls), (3, 3))

        rc4, out4 = self._run(["run", "sim", mod])
        self.assertEqual(rc4, 0, out4)
        self.assertEqual((self.verilator_calls, self.yosys_calls), (3, 3))
        self.assertIn("(cached)", out4)

        # Cached report must match current est schema and carry a non-empty results list.
        payload = json.loads(cache_path.read_text(encoding="utf-8"))
        payload["report"]["schema_version"] = 1
        cache_path.write_text(json.dumps(payload), encoding="utf-8")
        rc5, out5 = self._run(["run", "sim", mod])
        self.assertEqual(rc5, 0, out5)
        self.assertEqual((self.verilator_calls, self.yosys_calls), (4, 4))
        self.assertNotIn("(cached)", out5)

        payload = json.loads(cache_path.read_text(encoding="utf-8"))
        payload["report"]["results"] = []
        cache_path.write_text(json.dumps(payload), encoding="utf-8")
        rc6, out6 = self._run(["run", "sim", mod])
        self.assertEqual(rc6, 0, out6)
        self.assertEqual((self.verilator_calls, self.yosys_calls), (5, 5))
        self.assertNotIn("(cached)", out6)

        payload = json.loads(cache_path.read_text(encoding="utf-8"))
        payload["report"]["results"] = "not-a-list"
        cache_path.write_text(json.dumps(payload), encoding="utf-8")
        rc7, out7 = self._run(["run", "sim", mod])
        self.assertEqual(rc7, 0, out7)
        self.assertEqual((self.verilator_calls, self.yosys_calls), (6, 6))
        self.assertNotIn("(cached)", out7)

    def test_cache_write_failure_warns_without_changing_return_code(self):
        sub = _make_subsystem(self.root)
        mod = _make_module(sub)
        err = io.StringIO()
        with mock.patch.object(Path, "write_text", side_effect=OSError("disk full")):
            with redirect_stderr(err):
                rc, out = self._run(["run", "sim", mod])
        self.assertEqual(rc, 0, out)
        self.assertEqual(len(self.launches), 1)
        self.assertIn("写入 est-timing 缓存失败", err.getvalue())
        self.assertFalse((sub / "build/demo_ip/est_timing_cache.json").exists())

    def test_cache_serialization_failure_warns_and_leaves_no_empty_build_dir(self):
        sub = _make_subsystem(self.root)
        _make_module(sub)
        build_root = sub / "build/demo_ip"
        report = {"schema_version": 2, "results": [{"module": "demo_ip", "bad": {1, 2}}]}
        err = io.StringIO()
        with redirect_stderr(err):
            runner.write_est_cache(build_root, "a" * 64, report)
        self.assertIn("写入 est-timing 缓存失败", err.getvalue())
        self.assertFalse(build_root.exists())
        self.assertFalse((build_root / "est_timing_cache.json").exists())

    def test_evaluate_pregate_empty_or_malformed_report_warns(self):
        for report in (None, [], {}, {"results": None}, {"results": "bad"}, {"results": []}):
            with self.subTest(report=repr(report)):
                verdict = est_timing.evaluate_pregate(report)
                self.assertEqual(verdict["action"], "warn", verdict)
                self.assertTrue(verdict["reasons"], verdict)
                self.assertTrue(verdict["summary_lines"], verdict)

        malformed_entry = est_timing.evaluate_pregate({"results": ["not-a-dict"]})
        self.assertEqual(malformed_entry["action"], "warn")
        self.assertTrue(malformed_entry["reasons"])

    def test_verilator_blocking_codes_block_even_when_reported_count_is_zero(self):
        result = {
            "module": "top",
            "status": "fail",
            "verilator": {
                "status": "fail",
                "returncode": 1,
                "elapsed_s": 0.1,
                "error_count": 0,
                "blocking_warning_count": 0,
                "review_warning_count": 0,
                "advisory_warning_count": 0,
                "code_counts": {"LATCH": 1},
                "errors": [],
                "blocking_warnings": [],
                "review_warnings": [],
                "advisory_warnings": [],
            },
            "yosys": _yosys_result("pass", risk="LOW"),
        }
        verdict = est_timing.evaluate_pregate({"results": [result]})
        self.assertEqual(verdict["action"], "block")
        self.assertTrue(any("LATCH" in reason for reason in verdict["reasons"]), verdict["reasons"])

        result_from_warning = json.loads(json.dumps(result))
        result_from_warning["verilator"]["code_counts"] = {}
        result_from_warning["verilator"]["blocking_warnings"] = [{
            "level": "warning",
            "code": "UNOPTFLAT",
            "file": "rtl/top.sv",
            "line": 9,
            "message": "combinational loop",
        }]
        verdict2 = est_timing.evaluate_pregate({"results": [result_from_warning]}, allow_high_risk=True)
        self.assertEqual(verdict2["action"], "block")
        self.assertTrue(any("UNOPTFLAT" in reason for reason in verdict2["reasons"]), verdict2["reasons"])

    def test_should_cache_report_rejects_abnormal_verilator_crash(self):
        crash_report = {
            "results": [{
                "module": "m",
                "status": "error",
                "verilator": {
                    "status": "fail",
                    "returncode": 1,
                    "elapsed_s": 0.0,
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
                "yosys": _yosys_result("pass", risk="LOW"),
            }],
        }
        self.assertFalse(est_timing.should_cache_report(crash_report))
        no_counts = json.loads(json.dumps(crash_report))
        del no_counts["results"][0]["verilator"]["code_counts"]
        self.assertFalse(est_timing.should_cache_report(no_counts))
        # Warnings emitted before an abnormal fail/crash must not make the report cacheable.
        warning_then_crash = json.loads(json.dumps(crash_report))
        warning_then_crash["results"][0]["verilator"]["code_counts"] = {"WIDTHTRUNC": 2}
        self.assertFalse(est_timing.should_cache_report(warning_then_crash))
        normal_fail = {"results": [{
            "module": "m",
            "status": "fail",
            "verilator": _verilator_result("fail", errors=1, blocking=0),
            "yosys": _yosys_result("pass", risk="LOW"),
        }]}
        self.assertTrue(est_timing.should_cache_report(normal_fail))

    def test_run_est_pregate_skips_cache_when_key_changes_during_estimate(self):
        sub = _make_subsystem(self.root)
        mod = _make_module(sub)
        build_root = sub / "build/demo_ip"
        report = {
            "schema_version": est_timing.EST_SCHEMA_VERSION,
            "results": [{
                "module": "demo_ip",
                "status": "ok",
                "verilator": _verilator_result("pass"),
                "yosys": _yosys_result("pass", risk="LOW"),
            }],
        }

        def mutate_rtl_during_estimate(*_args, **_kwargs):
            rtl = mod / "rtl/demo_ip.sv"
            rtl.write_text(rtl.read_text(encoding="utf-8") + "// changed mid-run\n", encoding="utf-8")
            return report

        out = io.StringIO()
        with mock.patch.object(est_timing, "discover_tools", return_value=self.tools), \
             mock.patch.object(est_timing, "estimate_target", side_effect=mutate_rtl_during_estimate), \
             redirect_stdout(out):
            rc = runner.run_est_pregate(mod, build_root=build_root)
        self.assertEqual(rc, 0, out.getvalue())
        self.assertFalse((build_root / "est_timing_cache.json").exists())
        self.assertFalse(build_root.exists())

    def test_run_est_pregate_skips_post_key_when_build_root_or_cache_key_missing(self):
        mod = _make_module(self.root, "solo_ip")
        report = {
            "schema_version": est_timing.EST_SCHEMA_VERSION,
            "results": [{
                "module": "solo_ip",
                "status": "ok",
                "verilator": _verilator_result("pass"),
                "yosys": _yosys_result("pass", risk="LOW"),
            }],
        }

        out = io.StringIO()
        with mock.patch.object(est_timing, "discover_tools", return_value=self.tools), \
             mock.patch.object(est_timing, "estimate_target", return_value=report), \
             mock.patch.object(
                 est_timing, "compute_est_cache_key", wraps=est_timing.compute_est_cache_key
             ) as key_mock, \
             redirect_stdout(out):
            rc = runner.run_est_pregate(mod, build_root=None)
        self.assertEqual(rc, 0, out.getvalue())
        self.assertEqual(key_mock.call_count, 1)

        out2 = io.StringIO()
        build_root = self.root / "build" / "solo_ip"
        with mock.patch.object(est_timing, "discover_tools", return_value=self.tools), \
             mock.patch.object(est_timing, "estimate_target", return_value=report), \
             mock.patch.object(
                 est_timing, "compute_est_cache_key", return_value=(None, {"reason": "mock"})
             ) as key_mock2, \
             redirect_stdout(out2):
            rc2 = runner.run_est_pregate(mod, build_root=build_root)
        self.assertEqual(rc2, 0, out2.getvalue())
        self.assertEqual(key_mock2.call_count, 1)
        self.assertFalse(build_root.exists())

    def test_missing_or_corrupt_manifest_warns_and_skips_pregate(self):
        sub = _make_subsystem(self.root)
        corrupt_mod = _make_module(sub)
        (corrupt_mod / ".fpga-workbench.json").write_text("{ broken json", encoding="utf-8")

        rc, out = self._run(["run", "sim", corrupt_mod])
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.discover_calls, 0)
        self.assertEqual((self.verilator_calls, self.yosys_calls), (0, 0))
        self.assertEqual(len(self.launches), 1)
        self.assertIn(
            "[EST-TIMING][WARN] 未找到有效 .fpga-workbench.json（缺失或 JSON 损坏），跳过前置快筛。",
            out,
        )
        self.assertFalse((sub / "build").exists())

        corrupt_synth = _make_module(sub, "corrupt_synth_ip")
        (corrupt_synth / ".fpga-workbench.json").write_text("not a dict list", encoding="utf-8")
        rc2, out2 = self._run(["run", "synth", corrupt_synth, "--vivado", "fake-vivado"])
        self.assertEqual(rc2, 0, out2)
        self.assertEqual(self.discover_calls, 0)
        self.assertEqual((self.verilator_calls, self.yosys_calls), (0, 0))
        self.assertEqual(len(self.launches), 2)
        self.assertIn("未找到有效 .fpga-workbench.json", out2)
        self.assertTrue((sub / "build/corrupt_synth_ip/synth").is_dir())
        self.assertFalse((sub / "build/corrupt_synth_ip/est_timing_cache.json").exists())

        missing_mod = sub / "missing_manifest_ip"
        (missing_mod / "verif").mkdir(parents=True)
        (missing_mod / "verif/run_all.ps1").write_text("# mock sim entry\n", encoding="utf-8")
        rc3, out3 = self._run(["run", "sim", missing_mod])
        self.assertEqual(rc3, 0, out3)
        self.assertEqual(self.discover_calls, 0)
        self.assertEqual(len(self.launches), 3)
        self.assertIn("未找到有效 .fpga-workbench.json", out3)

        missing_synth = sub / "missing_synth_ip"
        (missing_synth / "synth").mkdir(parents=True)
        (missing_synth / "synth/run_synth.tcl").write_text("# mock synth tcl\n", encoding="utf-8")
        rc4, out4 = self._run(["run", "synth", missing_synth, "--vivado", "fake-vivado"])
        self.assertEqual(rc4, 0, out4)
        self.assertEqual(self.discover_calls, 0)
        self.assertEqual(len(self.launches), 4)
        self.assertIn("未找到有效 .fpga-workbench.json", out4)
        self.assertTrue((sub / "build/missing_synth_ip/synth").is_dir())

    def test_standalone_module_sim_runs_in_memory_pregate_without_cache(self):
        mod = _make_module(self.root, "solo_ip")
        self.assertFalse((self.root / ".fpga-workbench.json").exists())
        self.verilator_result = _verilator_result("fail", blocking=1)

        rc, out = self._run(["run", "sim", mod])
        self.assertEqual(rc, 1, out)
        self.assertEqual((self.verilator_calls, self.yosys_calls), (1, 1))
        self.assertEqual(self.launches, [])
        self.assertIn("不在子系统", out)
        self.assertIn("--allow-high-risk", out)
        self.assertIn("--skip-est", out)
        self.assertFalse((self.root / "build").exists())
        self.assertFalse((mod / "build").exists())

        rc_allow, out_allow = self._run(["run", "sim", mod, "--allow-high-risk"])
        self.assertEqual(rc_allow, 1, out_allow)
        self.assertEqual(self.launches, [])

        self.verilator_result = _verilator_result("pass")
        rc_ok, out_ok = self._run(["run", "sim", mod])
        self.assertEqual(rc_ok, 0, out_ok)
        self.assertEqual(len(self.launches), 1)
        self.assertFalse((self.root / "build").exists())
        self.assertFalse((mod / "build").exists())

    def test_verilator_six_hard_codes_block_even_with_allow_high_risk(self):
        for code in sorted(est_timing.BLOCKING_VERILATOR_CODES):
            with self.subTest(code=code):
                parsed = est_timing.parse_verilator_output(
                    f"%Warning-{code}: C:/demo/rtl/top.sv:12:5: mock {code}"
                )
                self.assertEqual(len(parsed["blocking_warnings"]), 1, code)
                report = {
                    "results": [{
                        "module": "top",
                        "status": "fail",
                        "verilator": {
                            "status": "fail",
                            "returncode": 0,
                            "elapsed_s": 0.1,
                            "error_count": 0,
                            "blocking_warning_count": len(parsed["blocking_warnings"]),
                            "review_warning_count": 0,
                            "advisory_warning_count": 0,
                            "code_counts": parsed["code_counts"],
                            "errors": [],
                            "blocking_warnings": parsed["blocking_warnings"],
                            "review_warnings": [],
                            "advisory_warnings": [],
                        },
                        "yosys": _yosys_result("pass", risk="LOW"),
                    }],
                }
                verdict = est_timing.evaluate_pregate(report)
                self.assertEqual(verdict["action"], "block", code)
                self.assertTrue(any(code in reason for reason in verdict["reasons"]), (code, verdict["reasons"]))
                verdict_allow = est_timing.evaluate_pregate(report, allow_high_risk=True)
                self.assertEqual(verdict_allow["action"], "block", code)

    def test_yosys_high_blocks_and_allow_high_risk_applies_live_on_cache_hit(self):
        sub = _make_subsystem(self.root)
        mod = _make_module(sub)
        cache_path = sub / "build/demo_ip/est_timing_cache.json"
        self.yosys_result = _yosys_result("pass", risk="HIGH")

        # run synth hard-blocks on Yosys HIGH risk and caches report
        rc, out = self._run(["run", "synth", mod])
        self.assertEqual(rc, 1, out)
        self.assertEqual((self.verilator_calls, self.yosys_calls), (1, 1))
        self.assertEqual(self.launches, [])
        self.assertTrue(cache_path.is_file())
        self.assertIn("--allow-high-risk", out)
        self.assertIn("--skip-est", out)

        rc2, out2 = self._run(["run", "synth", mod])
        self.assertEqual(rc2, 1, out2)
        self.assertEqual((self.verilator_calls, self.yosys_calls), (1, 1))
        self.assertIn("(cached)", out2)
        self.assertEqual(self.launches, [])

        rc3, out3 = self._run(["run", "synth", mod, "--allow-high-risk"])
        self.assertEqual(rc3, 0, out3)
        self.assertEqual((self.verilator_calls, self.yosys_calls), (1, 1))
        self.assertIn("(cached)", out3)
        self.assertEqual(len(self.launches), 1)

        # run sim warns (does not block) on Yosys HIGH risk so functional bring-up is not stalled,
        # while still hard-blocking Verilator errors/blocking warnings
        rc_sim, out_sim = self._run(["run", "sim", mod])
        self.assertEqual(rc_sim, 0, out_sim)
        self.assertIn("WARN", out_sim)
        self.assertIn("sim 阶段仅告警放行", out_sim)
        self.assertEqual(len(self.launches), 2)

    def test_priority_unavailable_plus_yosys_high_still_blocks(self):
        report = {"results": [{
            "module": "m",
            "status": "error",
            "verilator": {"status": "unavailable", "elapsed_s": 0.0, "error": "missing verilator"},
            "yosys": _yosys_result("pass", risk="HIGH"),
        }]}
        verdict = est_timing.evaluate_pregate(report)
        self.assertEqual(verdict["action"], "block")
        self.assertTrue(any("HIGH" in reason for reason in verdict["reasons"]))
        self.assertTrue(any("unavailable" in reason for reason in verdict["reasons"]))

        verdict_allow = est_timing.evaluate_pregate(report, allow_high_risk=True)
        self.assertEqual(verdict_allow["action"], "warn")

        report_hard = {"results": [{
            "module": "m",
            "status": "ok",
            "verilator": _verilator_result("fail", blocking=1),
            "yosys": _yosys_result("pass", risk="HIGH"),
        }]}
        self.assertEqual(est_timing.evaluate_pregate(report_hard, allow_high_risk=True)["action"], "block")

    def test_warn_allow_cases_and_any_hard_error_is_ignored(self):
        cases = [
            ("modmissing", {"any_hard_error": True, "results": [{
                "module": "m",
                "status": "fail",
                "verilator": _verilator_result("fail", errors=1, blocking=0),
                "yosys": _yosys_result("pass", risk="LOW"),
            }]}),
            ("unresolved", {"any_hard_error": True, "results": [{
                "module": "m",
                "status": "unresolved",
                "errors": ["目标不存在"],
            }]}),
            ("too_large", {"any_hard_error": False, "results": [{
                "module": "m",
                "status": "too_large",
                "verilator": _verilator_result("pass"),
                "yosys": _yosys_result("too_large"),
            }]}),
            ("timeout", {"results": [{
                "module": "m",
                "status": "error",
                "verilator": _verilator_result("timeout"),
                "yosys": _yosys_result("pass", risk="LOW"),
            }]}),
            ("unavailable", {"results": [{
                "module": "m",
                "status": "error",
                "verilator": _verilator_result("pass"),
                "yosys": {"status": "unavailable", "elapsed_s": 0.0, "error": "missing yosys"},
            }]}),
            ("yosys_fail", {"results": [{
                "module": "m",
                "status": "error",
                "verilator": _verilator_result("pass"),
                "yosys": _yosys_result("fail"),
            }]}),
        ]
        for name, report in cases:
            with self.subTest(case=name):
                verdict = est_timing.evaluate_pregate(report)
                self.assertEqual(verdict["action"], "warn", (name, verdict))
                self.assertTrue(verdict["reasons"], name)

        self.assertTrue(est_timing.should_cache_report(cases[0][1]))
        self.assertFalse(est_timing.should_cache_report(cases[2][1]))
        self.assertFalse(est_timing.should_cache_report(cases[3][1]))
        self.assertFalse(est_timing.should_cache_report(cases[4][1]))
        self.assertFalse(est_timing.should_cache_report({"results": [{
            "module": "pkg", "status": "skipped", "reason": "纯 package 模块",
        }]}))
        self.assertFalse(est_timing.should_cache_report({"results": []}))
        self.assertTrue(est_timing.should_cache_report({"results": [{
            "module": "m",
            "status": "ok",
            "verilator": _verilator_result("pass"),
            "yosys": _yosys_result("pass", risk="LOW"),
        }]}))

        clean_with_flag = {"any_hard_error": True, "results": [{
            "module": "m",
            "status": "ok",
            "verilator": _verilator_result("pass"),
            "yosys": _yosys_result("pass", risk="LOW"),
        }]}
        self.assertEqual(est_timing.evaluate_pregate(clean_with_flag)["action"], "pass")

        sub = _make_subsystem(self.root)
        mod = _make_module(sub)
        self.verilator_result = _verilator_result("fail", errors=1, blocking=0)
        rc, out = self._run(["run", "sim", mod])
        self.assertEqual(rc, 0, out)
        self.assertIn("WARN", out)
        self.assertEqual(len(self.launches), 1)
        self.assertTrue((sub / "build/demo_ip/est_timing_cache.json").is_file())

    def test_skip_flags_env_and_non_module_targets_never_create_build_or_call_tools(self):
        sub = _make_subsystem(self.root)
        mod = _make_module(sub)

        rc, out = self._run(["run", "sim", mod, "--skip-est"])
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.discover_calls, 0)
        self.assertEqual((self.verilator_calls, self.yosys_calls), (0, 0))
        self.assertEqual(len(self.launches), 1)
        self.assertFalse((sub / "build").exists())

        for index, (env_name, value) in enumerate(
            (("FPGA_WB_SKIP_EST", "1"), ("FPGA_WB_SKIP_EST", "TRUE"), ("FSK_WB_SKIP_EST", "Yes"), ("FSK_WB_SKIP_EST", "on")),
            start=1,
        ):
            with mock.patch.dict(os.environ, {env_name: value}):
                rc_env, out_env = self._run(["run", "sim", mod])
                self.assertEqual(rc_env, 0, out_env)
            self.assertEqual(self.discover_calls, 0)
            self.assertEqual(len(self.launches), 1 + index)
        self.assertFalse((sub / "build").exists())

        self.tools = {
            "oss_cad_root": None,
            "yosys_bin": None,
            "yosys_env_paths": [],
            "verilator_bin": None,
            "verilator_root": None,
            "verilator_env_paths": [],
        }
        rc_missing, out_missing = self._run(["run", "sim", mod])
        self.assertEqual(rc_missing, 0, out_missing)
        self.assertEqual(self.discover_calls, 1)
        self.assertEqual((self.verilator_calls, self.yosys_calls), (0, 0))
        self.assertEqual(len(self.launches), 6)
        self.assertFalse((sub / "build").exists())
        self.tools = _fake_tools(self.root)

        board = sub / "demo_top_prj"
        (board / "verif").mkdir(parents=True, exist_ok=True)
        (board / ".fpga-workbench.json").write_text(
            json.dumps({"kind": "board_prj", "name": "demo_top_prj"}),
            encoding="utf-8",
        )
        (board / "verif/run_all.ps1").write_text("# mock board sim\n", encoding="utf-8")
        before_calls = self.discover_calls
        rc_board, out_board = self._run(["run", "sim", board])
        self.assertEqual(rc_board, 0, out_board)
        self.assertEqual(self.discover_calls, before_calls)
        self.assertEqual(len(self.launches), 7)
        self.assertFalse((sub / "build").exists())

        pkg = _make_module(sub, "demo_pkg", manifest_extra={"is_package": True})
        before_calls = self.discover_calls
        rc_pkg, out_pkg = self._run(["run", "sim", pkg])
        self.assertEqual(rc_pkg, 0, out_pkg)
        self.assertEqual(self.discover_calls, before_calls)
        self.assertEqual(len(self.launches), 8)
        self.assertFalse((sub / "build").exists())

        before_calls = self.discover_calls
        rc_synth, out_synth = self._run(["run", "synth", mod, "--vivado", "fake-vivado", "--skip-est"])
        self.assertEqual(rc_synth, 0, out_synth)
        self.assertEqual(self.discover_calls, before_calls)
        self.assertEqual((self.verilator_calls, self.yosys_calls), (0, 0))
        self.assertTrue((sub / "build/demo_ip/synth").is_dir())
        self.assertFalse((sub / "build/demo_ip/est_timing_cache.json").exists())

        with mock.patch.dict(os.environ, {"FPGA_WB_SKIP_EST": "true"}):
            rc_synth_env, out_synth_env = self._run(["run", "synth", mod, "--vivado", "fake-vivado"])
        self.assertEqual(rc_synth_env, 0, out_synth_env)
        self.assertEqual(self.discover_calls, before_calls)
        self.assertFalse((sub / "build/demo_ip/est_timing_cache.json").exists())


if __name__ == "__main__":
    unittest.main()
