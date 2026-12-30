# -*- coding: utf-8 -*-
"""用途：不开 Vivado 的秒级预综合快速分析（fpga_wb.py est-timing）。

面向叶子与中等规模 RTL 模块的仿真前架构快筛（典型耗时 3–12 秒）：
1. Verilator --lint-only（~0.05–1.5s，仿真视角不自动注入 SYNTHESIS 宏）：
   - 硬阻断（退出码 1）：%Error 及 6 项高危硬件错（LATCH/UNOPTFLAT/MULTIDRIVEN/COMBDLY/BLKSEQ/INFINITELOOP）；
   - 提示复核（退出码 0）：WIDTHTRUNC/WIDTH/CASEINCOMPLETE/ALWCOMBORDER/PROCASSINIT/SYNCASYNCNET/SELRANGE 等；
   - 折叠降噪：UNUSEDSIGNAL/WIDTHEXPAND/UNSIGNED/UNUSEDPARAM 等仅统计计数，不刷屏。
2. Yosys read_slang + synth_xilinx + 单周期 Reg-to-Reg ltp（~3–12s）：
   - 自动读取 .fpga-workbench.json 依赖闭包与器件/时钟，自动通过 expose+delete 隔离 AMD XPM/MMCM/PLL 黑盒；
   - 输出真实 LUT/CARRY 映射后的单周期等效逻辑级数、关键路径起止寄存器、资源粗估与三档风险评级（LOW/MEDIUM/HIGH）；
   - 大型组装顶层默认 30s 超时优雅标记为 TOO_LARGE（不报错），提示拆子模块跑、用 --fast-coarse 或直接走 Vivado OOC。

注意：本工具不含 Vivado 真实布线延迟与 XDC 时序例外，仅作仿真前快速摸底；
最终时序签核仍以 Vivado OOC/实现报告（fpga_wb.py run synth）为准。
"""

from __future__ import annotations

import argparse
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time


SKILL = Path(__file__).resolve().parents[1]
SEMANTIC_DIR = SKILL / "tools/semantic_lint"
AMD_STUBS_DIR = SEMANTIC_DIR / "stubs/amd"

if str(SEMANTIC_DIR) not in sys.path:
    sys.path.insert(0, str(SEMANTIC_DIR))

import manifest_closure  # noqa: E402
from workbench_hygiene import load_manifest  # noqa: E402


DEFAULT_OSS_CAD_DIRS = (
    Path(r"C:\DevSoft\OssCadSuite"),
    Path("/opt/oss-cad-suite"),
)
DEFAULT_MSYS2_MINGW_DIR = Path(r"C:\DevSoft\Msys64\mingw64")

# Hard-blocking Verilator hardware-disaster codes (exit 1)
BLOCKING_VERILATOR_CODES = frozenset({
    "LATCH",
    "UNOPTFLAT",
    "MULTIDRIVEN",
    "COMBDLY",
    "BLKSEQ",
    "INFINITELOOP",
})

# Non-blocking review warnings (shown in summary, exit 0)
REVIEW_VERILATOR_CODES = frozenset({
    "WIDTHTRUNC",
    "WIDTH",
    "CASEINCOMPLETE",
    "ALWCOMBORDER",
    "PROCASSINIT",
    "SYNCASYNCNET",
    "SELRANGE",
    "BLKLOOPINIT",
    "PINNOTFOUND",
})

# Pre-route per-hop rough delay model (ns), empirically calibrated against 24 real AMD modules
# across Artix-7 (xc7) and Kintex UltraScale+ (xcup) Vivado OOC reports.
# Strictly an early-warning estimator; Vivado OOC/impl remains the sole sign-off authority.
FAMILY_DELAY_MODEL = {
    "xcup": {
        "label": "UltraScale+ (xcup)",
        "t_cq_setup": 0.45,
        "lut": 0.28,
        "carry8": 0.13,
        "carry4": 0.07,
        "lutram": 0.40,
        "muxf": 0.18,
        "other": 0.25,
        "fold_carry4_to_carry8": True,
    },
    "xcu": {
        "label": "UltraScale (xcu)",
        "t_cq_setup": 0.60,
        "lut": 0.34,
        "carry8": 0.15,
        "carry4": 0.08,
        "lutram": 0.48,
        "muxf": 0.22,
        "other": 0.30,
        "fold_carry4_to_carry8": True,
    },
    "xc7": {
        "label": "7-Series (xc7)",
        "t_cq_setup": 1.50,
        "lut": 0.38,
        "carry8": 0.24,
        "carry4": 0.15,
        "lutram": 0.55,
        "muxf": 0.24,
        "other": 0.34,
        "fold_carry4_to_carry8": False,
    },
}

RISK_RATIO_LOW_MAX = 0.95
RISK_RATIO_MEDIUM_MAX = 1.35
CACHE_SCHEMA_VERSION = 1
EST_SCHEMA_VERSION = 2
EST_CACHE_FILENAME = "est_timing_cache.json"
UNCACHEABLE_TOOL_STATUSES = frozenset({"unavailable", "timeout", "too_large"})
VERILATOR_KNOWN_STATUSES = frozenset({"pass", "warn", "fail", "unavailable", "timeout"})
YOSYS_KNOWN_STATUSES = frozenset({"pass", "fail", "unavailable", "timeout", "too_large"})
_MISSING_MODULE_MESSAGE_MARKERS = (
    "cannot find file containing module",
    "module not found",
    "unknown module",
)
_SKIP_HEADER_DIRS = frozenset({
    "verif",
    "synth",
    "build",
    "doc",
    "ref",
    "bit",
    ".git",
    "node_modules",
    "__pycache__",
    "arch",
})

_VERILATOR_DIAG_RE = re.compile(
    r"^%(Error|Warning)(?:-([A-Z0-9_]+))?:\s*(?:((?:[A-Za-z]:)?[^:\r\n]+?):(\d+)(?::(\d+))?:\s*)?(.*)$"
)
_VERILATOR_EXIT_SUMMARY_RE = re.compile(r"^Exiting due to \d+ (?:error|warning)\(s\)$")
_LTP_HEADER_RE = re.compile(r"Longest topological path in\s+(\S+)\s+\(length=(\d+)\):")
_LTP_NODE_RE = re.compile(r"^\s+(\d+):\s+(.+?)(?:\s+\(via\s+(.+)\))?\s*$")
_STAT_CELL_RE = re.compile(r"^\s+(\d+)\s+([A-Z][A-Z0-9_]+)\s*$")
_STAT_LCS_RE = re.compile(r"Estimated number of LCs:\s*(\d+)")
_MODULE_DECL_RE = re.compile(r"\bmodule\s+(?:automatic\s+|static\s+)?([A-Za-z_]\w*)\b")
_SV_COMMENT_RE = re.compile(r'"(?:\\.|[^"\\])*"|//[^\n]*|/\*[\s\S]*?(?:\*/|\Z)')
_VERSAL_PREFIXES = (
    "xcvc", "xcvm", "xcvp", "xcvh", "xcve", "xcvr", "xcvs",
    "xqvc", "xqvm", "xqvp", "xqvh", "xqve", "xqvr", "xqvs",
)
_US_PREFIXES = ("xcku", "xcvu", "xczu", "xcau", "xqku", "xqvu", "xqzu", "xqau")
_US_PLAIN_RE = re.compile(r"^(?:xc|xq)(?:ku|vu)\d+(?!p)", re.IGNORECASE)


def classify_xilinx_family(part: str | None) -> tuple[str, str | None]:
    """Map an AMD/Xilinx part string to Yosys synth_xilinx -family (xc7/xcu/xcup)."""
    text = str(part or "").strip().lower()
    if not text:
        return "xcup", "未声明器件型号，默认按 UltraScale+ (xcup) 估算"
    base = text.split("-")[0]
    if base.startswith(_VERSAL_PREFIXES):
        return "xcup", f"Versal 器件 {part} 暂以 Yosys xcup 架构近似映射"
    if base.startswith(_US_PREFIXES):
        if _US_PLAIN_RE.match(base) and "p" not in base:
            return "xcu", None
        return "xcup", None
    if base.startswith(("xc7", "xq7", "xa7")):
        return "xc7", None
    return "xc7", f"未识别器件 {part}，回退按 7-Series (xc7) 估算"


def extract_min_clock_ns(manifest: dict | None) -> tuple[float | None, str | None]:
    """Return the shortest numeric clock period (ns) and its clock name from manifest.clocks."""
    if not isinstance(manifest, dict):
        return None, None
    clocks = manifest.get("clocks")
    if not isinstance(clocks, dict):
        return None, None
    best_ns = None
    best_name = None
    for clk_name, raw in clocks.items():
        try:
            val = float(raw)
        except (TypeError, ValueError):
            continue
        if val > 0 and (best_ns is None or val < best_ns):
            best_ns = val
            best_name = str(clk_name)
    return best_ns, best_name


def _declared_modules(files: list[Path]) -> list[str]:
    """Return unique module names declared across RTL source files."""
    found: list[str] = []
    seen: set[str] = set()
    for path in files:
        try:
            raw = path.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            continue
        cleaned = _SV_COMMENT_RE.sub(lambda m: " " if not m.group(0).startswith('"') else '""', raw)
        for name in _MODULE_DECL_RE.findall(cleaned):
            if name not in seen:
                seen.add(name)
                found.append(name)
    return found


def discover_tools(oss_cad_dir: Path | None = None) -> dict:
    """Locate yosys and verilator_bin without requiring global PATH pollution."""
    candidates: list[Path] = []
    if oss_cad_dir is not None:
        candidates.append(oss_cad_dir)
    for env_key in ("FPGA_WB_OSS_CAD_DIR", "FSK_WB_OSS_CAD_DIR", "YOSYSHQ_ROOT"):
        raw = os.environ.get(env_key, "").strip()
        if raw:
            candidates.append(Path(raw))
    candidates.extend(DEFAULT_OSS_CAD_DIRS)

    oss_root = None
    for cand in candidates:
        if (cand / "bin" / "yosys.exe").is_file() or (cand / "bin" / "yosys").is_file():
            oss_root = cand.resolve()
            break

    yosys_bin = None
    yosys_env_paths: list[str] = []
    if oss_root is not None:
        for name in ("yosys.exe", "yosys"):
            p = oss_root / "bin" / name
            if p.is_file():
                yosys_bin = p
                break
        yosys_env_paths = [str(oss_root / "bin"), str(oss_root / "lib")]
    else:
        found = shutil.which("yosys")
        if found:
            yosys_bin = Path(found).resolve()

    verilator_bin = None
    verilator_root = None
    verilator_env_paths: list[str] = []
    if oss_root is not None:
        for name in ("verilator_bin.exe", "verilator_bin"):
            p = oss_root / "bin" / name
            if p.is_file():
                verilator_bin = p
                vr = oss_root / "share" / "verilator"
                if vr.is_dir():
                    verilator_root = vr
                verilator_env_paths = [str(oss_root / "bin"), str(oss_root / "lib")]
                break

    if verilator_bin is None:
        msys_v = DEFAULT_MSYS2_MINGW_DIR / "bin" / "verilator_bin.exe"
        if msys_v.is_file():
            verilator_bin = msys_v
            vr = DEFAULT_MSYS2_MINGW_DIR / "share" / "verilator"
            if vr.is_dir():
                verilator_root = vr
            verilator_env_paths = [str(DEFAULT_MSYS2_MINGW_DIR / "bin")]

    if verilator_bin is None:
        for exe in ("verilator_bin", "verilator"):
            found = shutil.which(exe)
            if found:
                verilator_bin = Path(found).resolve()
                break

    return {
        "oss_cad_root": oss_root,
        "yosys_bin": yosys_bin,
        "yosys_env_paths": yosys_env_paths,
        "verilator_bin": verilator_bin,
        "verilator_root": verilator_root,
        "verilator_env_paths": verilator_env_paths,
    }


def _build_env(extra_paths: list[str], extra_vars: dict[str, str] | None = None) -> dict[str, str]:
    env = os.environ.copy()
    if extra_paths:
        existing = env.get("PATH", "")
        env["PATH"] = os.pathsep.join([*extra_paths, existing]) if existing else os.pathsep.join(extra_paths)
    if extra_vars:
        env.update(extra_vars)
    return env


def _amd_stub_files(use_amd_stubs: bool) -> list[Path]:
    if not use_amd_stubs or not AMD_STUBS_DIR.is_dir():
        return []
    return sorted(AMD_STUBS_DIR.glob("*.sv"), key=lambda p: p.name.lower())


def _is_stub_path(raw_path: str | None) -> bool:
    if not raw_path:
        return False
    norm = raw_path.replace("\\", "/").lower()
    return "/stubs/amd/" in norm


def parse_verilator_output(text: str) -> dict:
    """Parse Verilator --lint-only output into blocking / review / advisory tiers."""
    errors = []
    blocking_warnings = []
    review_warnings = []
    advisory_warnings = []
    code_counts: dict[str, int] = {}

    for raw in (text or "").splitlines():
        line = raw.strip()
        m = _VERILATOR_DIAG_RE.match(line)
        if not m:
            continue
        level, code, fpath, lineno, _col, msg = m.groups()
        if _is_stub_path(fpath):
            continue
        code = code or level.upper()
        message = msg.strip()
        if code in ("ERROR", "WARNING") and _VERILATOR_EXIT_SUMMARY_RE.match(message):
            continue
        item = {
            "level": level.lower(),
            "code": code,
            "file": Path(fpath).as_posix() if fpath else "-",
            "line": int(lineno) if lineno else 0,
            "message": message,
        }
        code_counts[code] = code_counts.get(code, 0) + 1
        if level == "Error":
            errors.append(item)
        elif code in BLOCKING_VERILATOR_CODES:
            blocking_warnings.append(item)
        elif code in REVIEW_VERILATOR_CODES:
            review_warnings.append(item)
        else:
            advisory_warnings.append(item)

    return {
        "errors": errors,
        "blocking_warnings": blocking_warnings,
        "review_warnings": review_warnings,
        "advisory_warnings": advisory_warnings,
        "code_counts": code_counts,
    }


def _verilator_defines(defines: list[str]) -> list[str]:
    """Strip bare SYNTHESIS macro for Verilator (simulator does not skip translate_off comments)."""
    out = []
    for macro in defines:
        key = macro.split("=", 1)[0].strip()
        if key == "SYNTHESIS":
            continue
        out.append(macro)
    return out


def run_verilator_lint(
    closure: manifest_closure.Closure,
    top: str,
    tools: dict,
    *,
    strict: bool = False,
    timeout: int = 30,
) -> dict:
    vbin = tools.get("verilator_bin")
    if vbin is None:
        return {
            "status": "unavailable",
            "elapsed_s": 0.0,
            "error": "未找到 verilator_bin（请安装 OSS CAD Suite 至 C:\\DevSoft\\OssCadSuite 或 MSYS2 verilator）",
        }

    stubs = _amd_stub_files(closure.use_amd_stubs)
    cmd = [
        str(vbin),
        "--lint-only",
        "-Wall",
        "-Wno-fatal",
    ]
    if not strict:
        cmd.extend([
            "-Wno-DECLFILENAME",
            "-Wno-UNUSEDPARAM",
            "-Wno-IMPORTSTAR",
            "-Wno-PINCONNECTEMPTY",
            "-Wno-TIMESCALEMOD",
            "-Wno-MODDUP",
        ])
    cmd.extend(["--top-module", top])
    for inc in closure.incdirs:
        cmd.append(f"-I{inc.as_posix()}")
    for macro in _verilator_defines(closure.defines):
        cmd.append(f"-D{macro}")
    for override in closure.param_overrides:
        cmd.append(f"-G{override}")
    for stub in stubs:
        cmd.append(stub.as_posix())
    for src in closure.sources:
        cmd.append(src.as_posix())

    extra_vars = {}
    if tools.get("verilator_root") is not None:
        extra_vars["VERILATOR_ROOT"] = str(tools["verilator_root"])
    env = _build_env(tools.get("verilator_env_paths", []), extra_vars)

    t0 = time.perf_counter()
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {
            "status": "timeout",
            "elapsed_s": round(time.perf_counter() - t0, 3),
            "error": f"Verilator lint 超时（>{timeout}s）",
        }

    elapsed = round(time.perf_counter() - t0, 3)
    combined = "\n".join(part for part in (proc.stdout, proc.stderr) if part)
    parsed = parse_verilator_output(combined)
    if proc.returncode != 0 or parsed["errors"] or parsed["blocking_warnings"]:
        status = "fail"
    elif parsed["review_warnings"]:
        status = "warn"
    else:
        status = "pass"
    all_errors_missing_module = bool(parsed["errors"]) and all(
        _is_missing_module_error(err) for err in parsed["errors"]
    )
    return {
        "status": status,
        "returncode": proc.returncode,
        "elapsed_s": elapsed,
        "error_count": len(parsed["errors"]),
        "blocking_warning_count": len(parsed["blocking_warnings"]),
        "review_warning_count": len(parsed["review_warnings"]),
        "advisory_warning_count": len(parsed["advisory_warnings"]),
        "code_counts": parsed["code_counts"],
        "all_errors_missing_module": all_errors_missing_module,
        "errors": parsed["errors"][:15],
        "blocking_warnings": parsed["blocking_warnings"][:15],
        "review_warnings": parsed["review_warnings"][:10],
        "advisory_warnings": parsed["advisory_warnings"][:10],
    }


def _classify_ltp_hop(via: str, signal: str) -> str:
    """Classify one hop along Yosys ltp output into lut / carry4 / carry8 / lutram / muxf / other."""
    v = (via or "").lower()
    s = (signal or "").lower()
    if "carry8" in v:
        return "carry8"
    if "carry4" in v or "carry" in v:
        return "carry4"
    if "muxf" in v:
        return "muxf"
    if "ram32" in v or "ram64" in v or "ram128" in v or "_mem." in v or "mem.0." in v or "mem.1." in v:
        return "lutram"
    if "lut" in v or "abc" in v or "reintegrate" in v or "dffopt" in v:
        return "lut"
    if "mem" in s and not v:
        return "lutram"
    return "other"


def _clean_yosys_sig(sig: str) -> str:
    s = sig.strip()
    if s.startswith("\\"):
        s = s[1:]
    return re.sub(r"\s+", "", s)


def parse_yosys_output(text: str, family: str, clock_period_ns: float | None, *, coarse: bool = False) -> dict:
    """Extract stat primitive counts, Reg-to-Reg LTP path, calibrated logic levels & risk."""
    cells: dict[str, int] = {}
    est_lcs = None
    in_top_stat = False
    for line in (text or "").splitlines():
        if line.strip().startswith("=== ") and line.strip().endswith(" ==="):
            in_top_stat = True
            continue
        if in_top_stat:
            m_lcs = _STAT_LCS_RE.search(line)
            if m_lcs:
                est_lcs = int(m_lcs.group(1))
                continue
            m_cell = _STAT_CELL_RE.match(line)
            if m_cell:
                cnt, name = int(m_cell.group(1)), m_cell.group(2)
                cells[name] = cnt
                continue
            if line.strip().startswith("End of script") or "Executing DELETE" in line or "Executing LTP" in line:
                in_top_stat = False

    raw_length = 0
    ltp_module = None
    ltp_nodes: list[dict] = []
    in_ltp = False
    for line in (text or "").splitlines():
        m_hdr = _LTP_HEADER_RE.search(line)
        if m_hdr:
            ltp_module = m_hdr.group(1)
            raw_length = int(m_hdr.group(2))
            ltp_nodes = []
            in_ltp = True
            continue
        if in_ltp:
            m_node = _LTP_NODE_RE.match(line)
            if m_node:
                idx = int(m_node.group(1))
                sig = _clean_yosys_sig(m_node.group(2))
                via = (m_node.group(3) or "").strip()
                hop_kind = "start" if idx == 0 else _classify_ltp_hop(via, sig)
                ltp_nodes.append({"idx": idx, "signal": sig, "via": via, "kind": hop_kind})
            elif line.strip() == "":
                if ltp_nodes:
                    in_ltp = False

    model = FAMILY_DELAY_MODEL.get(family, FAMILY_DELAY_MODEL["xcup"])
    hop_counts = {"lut": 0, "carry4": 0, "carry8": 0, "lutram": 0, "muxf": 0, "other": 0}
    carry4_runs: list[int] = []
    cur_c4_run = 0
    for node in ltp_nodes:
        kind = node["kind"]
        if kind == "start":
            continue
        hop_counts[kind] = hop_counts.get(kind, 0) + 1
        if kind == "carry4":
            cur_c4_run += 1
        else:
            if cur_c4_run > 0:
                carry4_runs.append(cur_c4_run)
                cur_c4_run = 0
    if cur_c4_run > 0:
        carry4_runs.append(cur_c4_run)

    folded_carry8 = sum(math.ceil(run / 2) for run in carry4_runs) if model["fold_carry4_to_carry8"] else 0
    if model["fold_carry4_to_carry8"]:
        equiv_carry_levels = hop_counts["carry8"] + folded_carry8
        est_delay_ns = (
            model["t_cq_setup"]
            + hop_counts["lut"] * model["lut"]
            + equiv_carry_levels * model["carry8"]
            + hop_counts["lutram"] * model["lutram"]
            + hop_counts["muxf"] * model["muxf"]
            + hop_counts["other"] * model["other"]
        ) if raw_length > 0 else 0.0
    else:
        equiv_carry_levels = hop_counts["carry4"] + hop_counts["carry8"]
        est_delay_ns = (
            model["t_cq_setup"]
            + hop_counts["lut"] * model["lut"]
            + hop_counts["carry4"] * model["carry4"]
            + hop_counts["carry8"] * model["carry8"]
            + hop_counts["lutram"] * model["lutram"]
            + hop_counts["muxf"] * model["muxf"]
            + hop_counts["other"] * model["other"]
        ) if raw_length > 0 else 0.0

    equiv_levels = (
        hop_counts["lut"]
        + equiv_carry_levels
        + hop_counts["lutram"]
        + hop_counts["muxf"]
        + hop_counts["other"]
    )
    est_delay_ns = round(est_delay_ns, 2)
    est_fmax_mhz = round(1000.0 / est_delay_ns, 1) if est_delay_ns > 0 else None

    if coarse:
        if raw_length >= 24:
            risk = "HIGH"
            risk_reason = f"粗网表组合深度达 {raw_length} 级（偏深），建议拆子模块复测或提前插流水线"
        elif raw_length >= 16:
            risk = "MEDIUM"
            risk_reason = f"粗网表组合深度 {raw_length} 级（中等），建议进 Vivado OOC 时重点核对关键路径"
        else:
            risk = "LOW"
            risk_reason = f"粗网表组合深度 {raw_length} 级（结构较浅）"
    elif raw_length == 0:
        risk = "LOW"
        risk_reason = "无组合路径或纯直连/空壳"
    elif clock_period_ns is not None and clock_period_ns > 0:
        ratio = est_delay_ns / clock_period_ns
        target_mhz = round(1000.0 / clock_period_ns, 1)
        if ratio > RISK_RATIO_MEDIUM_MAX:
            risk = "HIGH"
            risk_reason = (
                f"预估路径延迟 {est_delay_ns:.2f} ns 达目标周期 {clock_period_ns:.3f} ns ({target_mhz} MHz) 的 "
                f"{ratio*100:.0f}%（>{int(RISK_RATIO_MEDIUM_MAX*100)}%），强烈建议仿真前先插流水线/重构"
            )
        elif ratio > RISK_RATIO_LOW_MAX:
            risk = "MEDIUM"
            risk_reason = (
                f"预估路径延迟 {est_delay_ns:.2f} ns 占目标周期 {clock_period_ns:.3f} ns ({target_mhz} MHz) 的 "
                f"{ratio*100:.0f}%，允许进仿真，但进 Vivado OOC 时须重点盯防该关键路径"
            )
        else:
            risk = "LOW"
            risk_reason = f"预估路径延迟 {est_delay_ns:.2f} ns，相对目标周期 {clock_period_ns:.3f} ns ({target_mhz} MHz) 裕量充足"
    else:
        if equiv_levels >= 18:
            risk = "HIGH"
            risk_reason = f"等效逻辑级数 {equiv_levels} 级（偏深，未声明时钟周期，高频下风险较高）"
        elif equiv_levels >= 13:
            risk = "MEDIUM"
            risk_reason = f"等效逻辑级数 {equiv_levels} 级（中等深度，建议结合目标频率确认）"
        else:
            risk = "LOW"
            risk_reason = f"等效逻辑级数 {equiv_levels} 级（结构较浅）"

    lut_total = sum(v for k, v in cells.items() if re.match(r"^LUT[1-6]$", k))
    ff_total = sum(v for k, v in cells.items() if k.startswith("FD"))
    srl_total = sum(v for k, v in cells.items() if k.startswith("SRL"))
    carry_total = sum(v for k, v in cells.items() if k.startswith("CARRY"))
    muxf_total = sum(v for k, v in cells.items() if k.startswith("MUXF"))
    lutram_total = sum(v for k, v in cells.items() if re.match(r"^RAM(?:32|64|128|256)", k))
    bram_total = sum(v for k, v in cells.items() if k.startswith("RAMB"))
    uram_total = sum(v for k, v in cells.items() if k.startswith("URAM"))
    dsp_total = sum(v for k, v in cells.items() if k.startswith("DSP48"))

    startpoint = ltp_nodes[0]["signal"] if ltp_nodes else "-"
    endpoint = ltp_nodes[-1]["signal"] if ltp_nodes else "-"
    named_intermediates = [
        n["signal"] for n in ltp_nodes[1:-1]
        if n["signal"] and not n["signal"].startswith(("$", "_"))
    ]

    return {
        "mode": "fast-coarse" if coarse else "synth-xilinx",
        "ltp_module": ltp_module,
        "raw_ltp_levels": raw_length,
        "equiv_logic_levels": equiv_levels,
        "hop_breakdown": {
            **hop_counts,
            "folded_carry8": folded_carry8,
        },
        "est_delay_ns": None if coarse else est_delay_ns,
        "est_fmax_mhz": None if coarse else est_fmax_mhz,
        "risk": risk,
        "risk_reason": risk_reason,
        "startpoint": startpoint,
        "endpoint": endpoint,
        "named_waypoints": named_intermediates[:6],
        "resources": {
            "est_luts": est_lcs if est_lcs is not None else lut_total,
            "lut_primitives": lut_total,
            "ffs": ff_total,
            "srls": srl_total,
            "carries": carry_total,
            "muxfs": muxf_total,
            "lutram_prims": lutram_total,
            "brams": bram_total,
            "urams": uram_total,
            "dsps": dsp_total,
        },
    }


def _yosys_quote(token: str) -> str:
    if any(ch in token for ch in (" ", "\t", ";", '"')):
        escaped = token.replace("\\", "/").replace('"', '\\"')
        return f'"{escaped}"'
    return token


def build_yosys_script(
    closure: manifest_closure.Closure,
    top: str,
    family: str,
    *,
    fast_coarse: bool = False,
    threads: int = 4,
) -> str:
    stubs = _amd_stub_files(closure.use_amd_stubs)
    read_parts = [
        "read_slang",
        "--std 1800-2023",
        "--empty-blackboxes",
        "--ignore-assertions",
        f"-j {threads}",
        f"--top {_yosys_quote(top)}",
    ]
    for inc in closure.incdirs:
        read_parts.append(f"-I {_yosys_quote(inc.as_posix())}")
    for macro in closure.defines:
        read_parts.append(f"-D {_yosys_quote(macro)}")
    for override in closure.param_overrides:
        read_parts.append(f"-G {_yosys_quote(override)}")
    for stub in stubs:
        read_parts.append(_yosys_quote(stub.as_posix()))
    for src in closure.sources:
        read_parts.append(_yosys_quote(src.as_posix()))

    synth_flags = [f"-family {family}", "-noiopad", f"-top {_yosys_quote(top)}"]
    if family == "xcup":
        synth_flags.append("-uram")
    if fast_coarse:
        synth_flags.append("-run begin:coarse")

    # Expose AMD XPM and parameterized UNISIM blackbox pins as temporary cutpoint ports before synth_xilinx:
    # preserves upstream/downstream logic while avoiding Yosys abc9_ops parametric-blackbox errors.
    bb_sel = (
        r"t:\xpm_* t:MMCME* t:PLLE* t:BUFG* t:IBUF* t:OBUF* t:IOBUF* "
        r"t:IDDR* t:ODDR* t:IDELAY* t:ODELAY* t:ISERDES* t:OSERDES* t:DSP48* "
        r"t:DSP58 t:RX_BITSLICE t:TX_BITSLICE t:BITSLICE_CONTROL t:GTYE4_* "
        r"t:GTHE4_* t:GTXE2_* t:IBUFDS_GTE* t:STARTUPE* t:ICAPE* t:USR_ACCESSE2"
    )
    del_seq = (
        r"delete t:$dff t:$dffe t:$sdff t:$sdffe t:$adff t:$adffe t:$dffsr t:$dffsre t:$mem* t:DSP*"
        if fast_coarse
        else r"delete t:FD* t:SRL* t:RAMB* t:URAM* t:DSP* t:IDDR* t:ODDR*"
    )

    lines = [
        " ".join(read_parts),
        f"expose -input {bb_sel} %co",
        f"expose {bb_sel} %ci",
        f"delete {bb_sel}",
        f"synth_xilinx {' '.join(synth_flags)}",
        "stat",
        del_seq,
        "ltp",
    ]
    return "\n".join(lines) + "\n"


def run_yosys_est(
    closure: manifest_closure.Closure,
    top: str,
    family: str,
    clock_period_ns: float | None,
    tools: dict,
    *,
    fast_coarse: bool = False,
    timeout: int = 30,
) -> dict:
    ybin = tools.get("yosys_bin")
    if ybin is None:
        return {
            "status": "unavailable",
            "elapsed_s": 0.0,
            "error": "未找到 yosys（请安装 OSS CAD Suite 至 C:\\DevSoft\\OssCadSuite）",
        }

    script = build_yosys_script(closure, top, family, fast_coarse=fast_coarse)
    env = _build_env(tools.get("yosys_env_paths", []))
    t0 = time.perf_counter()
    try:
        proc = subprocess.run(
            [str(ybin), "-s", "-"],
            input=script,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        hint = (
            "建议对叶子子模块分别运行 est-timing，或直接走 Vivado OOC（fpga_wb.py run synth）"
            if fast_coarse
            else "建议对叶子子模块分别运行 est-timing、加 --fast-coarse 做粗网表估算，或直接走 Vivado OOC（fpga_wb.py run synth）"
        )
        return {
            "status": "too_large",
            "elapsed_s": round(time.perf_counter() - t0, 3),
            "note": f"模块规模较大，Yosys 快速综合超过 {timeout}s；{hint}",
        }

    elapsed = round(time.perf_counter() - t0, 3)
    combined = "\n".join(part for part in (proc.stdout, proc.stderr) if part)
    if proc.returncode != 0:
        err_lines = [
            ln.strip() for ln in combined.splitlines()
            if ln.strip() and ("ERROR:" in ln or "error:" in ln.lower())
        ]
        tail = err_lines[-8:] if err_lines else [ln.strip() for ln in combined.splitlines() if ln.strip()][-8:]
        return {
            "status": "fail",
            "returncode": proc.returncode,
            "elapsed_s": elapsed,
            "error": "\n".join(tail) or f"Yosys 退出码 {proc.returncode}",
        }

    parsed = parse_yosys_output(combined, family, clock_period_ns, coarse=fast_coarse)
    return {
        "status": "pass",
        "returncode": 0,
        "elapsed_s": elapsed,
        **parsed,
    }


def _infer_top(closure: manifest_closure.Closure, explicit_top: str | None) -> str | None:
    if explicit_top:
        return explicit_top
    if closure.top:
        return closure.top
    if closure.module_dir is not None and closure.manifest.get("kind") == "module":
        return closure.module_dir.name
    if len(closure.target_files) == 1:
        return closure.target_files[0].stem
    for src in reversed(closure.sources):
        if not src.stem.lower().endswith("_pkg"):
            return src.stem
    return None


def estimate_target(
    target: Path,
    *,
    top: str | None = None,
    part: str | None = None,
    family_override: str | None = None,
    clock_ns_override: float | None = None,
    run_verilator: bool = True,
    run_yosys: bool = True,
    fast_coarse: bool = False,
    verilator_strict: bool = False,
    oss_cad_dir: Path | None = None,
    timeout: int = 30,
    tools: dict | None = None,
) -> dict:
    tools = tools if tools is not None else discover_tools(oss_cad_dir)
    closures = manifest_closure.collect_closures([target])
    results = []
    any_hard_error = False
    any_unavailable = False
    any_high_risk = False

    for closure in closures:
        label = (closure.module_dir.name if closure.module_dir else closure.target.name)
        if closure.unresolved:
            any_hard_error = True
            results.append({
                "module": label,
                "status": "unresolved",
                "errors": closure.unresolved,
            })
            continue
        if closure.manifest.get("is_package"):
            results.append({
                "module": label,
                "status": "skipped",
                "reason": "纯 package 模块（is_package=true），无综合顶层",
            })
            continue
        if not closure.sources:
            any_hard_error = True
            results.append({
                "module": label,
                "status": "unresolved",
                "errors": ["未发现可分析的 RTL 源文件（.sv/.v）。"],
            })
            continue

        eff_top = _infer_top(closure, top if len(closures) == 1 else None)
        if not eff_top:
            any_hard_error = True
            results.append({
                "module": label,
                "status": "unresolved",
                "errors": ["无法推断顶层模块名，请通过 --top 或 .fpga-workbench.json 的 top 字段指定。"],
            })
            continue

        declared = _declared_modules(closure.sources)
        if declared and eff_top not in declared:
            any_hard_error = True
            avail = ", ".join(declared[:10])
            results.append({
                "module": label,
                "status": "unresolved",
                "available_modules": declared,
                "errors": [
                    f"源文件中未定义顶层模块 '{eff_top}'（当前目录实际包含模块：{avail}）；"
                    "若该目录为公共组件库，请用 --top <模块名> 指定具体组件。"
                ],
            })
            continue

        eff_part = part or closure.part
        if family_override:
            family, family_note = family_override, None
        else:
            family, family_note = classify_xilinx_family(eff_part)

        clocks_map = closure.manifest.get("clocks") if isinstance(closure.manifest, dict) else None
        clock_count = len(clocks_map) if isinstance(clocks_map, dict) else 0
        clk_ns, clk_name = extract_min_clock_ns(closure.manifest)
        if clock_ns_override is not None:
            clk_ns = clock_ns_override
            clk_name = "cli(--clock-ns)"

        item = {
            "module": label,
            "top": eff_top,
            "part": eff_part or "(unspecified)",
            "family": family,
            "family_note": family_note,
            "clock_ns": clk_ns,
            "clock_name": clk_name,
            "clock_count": clock_count,
            "target_mhz": round(1000.0 / clk_ns, 1) if clk_ns else None,
            "source_count": len(closure.sources),
            "sources": [p.as_posix() for p in closure.sources],
        }

        if run_verilator:
            vres = run_verilator_lint(closure, eff_top, tools, strict=verilator_strict, timeout=min(timeout, 30))
            item["verilator"] = vres
            if vres["status"] == "unavailable":
                any_unavailable = True
            elif vres["status"] in ("fail", "timeout"):
                any_hard_error = True

        if run_yosys:
            yres = run_yosys_est(closure, eff_top, family, clk_ns, tools, fast_coarse=fast_coarse, timeout=timeout)
            item["yosys"] = yres
            if yres["status"] == "unavailable":
                any_unavailable = True
            elif yres["status"] == "fail":
                any_hard_error = True
            elif yres.get("risk") == "HIGH":
                any_high_risk = True

        item["status"] = "ok"
        if any(
            isinstance(item.get(k), dict) and item[k].get("status") in ("fail", "timeout", "unavailable")
            for k in ("verilator", "yosys")
        ):
            item["status"] = "error"
        elif isinstance(item.get("yosys"), dict) and item["yosys"].get("status") == "too_large":
            item["status"] = "too_large"
        results.append(item)

    return {
        "schema_version": EST_SCHEMA_VERSION,
        "target": target.resolve().as_posix() if target.exists() else str(target),
        "tools": {
            "oss_cad_root": tools["oss_cad_root"].as_posix() if tools["oss_cad_root"] else None,
            "yosys": tools["yosys_bin"].as_posix() if tools["yosys_bin"] else None,
            "verilator": tools["verilator_bin"].as_posix() if tools["verilator_bin"] else None,
        },
        "any_hard_error": any_hard_error,
        "any_unavailable": any_unavailable,
        "any_high_risk": any_high_risk,
        "disclaimer": "预综合拓扑估算（不含 Vivado 真实布线与 XDC 例外），仅作仿真前快速摸底；最终时序签核仍以 fpga_wb.py run synth 为准。",
        "results": results,
    }


def _norm_cache_path(path: Path) -> str:
    try:
        return os.path.normcase(str(path.resolve()))
    except OSError:
        return os.path.normcase(str(path))


def _file_sha256(path: Path) -> str | None:
    try:
        digest = sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None


def _tool_binary_fingerprint(raw) -> dict | None:
    if not raw:
        return None
    path = Path(raw)
    entry = {"path": _norm_cache_path(path), "size": None, "mtime_ns": None}
    try:
        stat = path.stat()
        entry["size"] = stat.st_size
        entry["mtime_ns"] = stat.st_mtime_ns
    except OSError:
        pass
    return entry


def _is_skipped_header_dir(name: str) -> bool:
    low = name.lower()
    return low in _SKIP_HEADER_DIRS or "_bak_" in low or "_archive" in low


def _scan_header_files(directories: list[Path], explicit_incdirs: list[Path] | None = None) -> list[dict]:
    """Recursively hash .svh/.vh/.inc headers under each directory, skipping build/test/backup trees."""
    found: dict[str, Path] = {}
    seen_dirs: set[str] = set()
    explicit_roots = directories if explicit_incdirs is None else explicit_incdirs
    explicit_norms = {_norm_cache_path(Path(raw_dir)) for raw_dir in explicit_roots}
    for raw_dir in directories:
        directory = Path(raw_dir)
        try:
            if not directory.is_dir():
                continue
        except OSError:
            continue
        norm_dir = _norm_cache_path(directory)
        if norm_dir in seen_dirs:
            continue
        seen_dirs.add(norm_dir)
        for base, dirnames, filenames in os.walk(directory, topdown=True, onerror=lambda _exc: None):
            kept_dirs = []
            for name in sorted(dirnames):
                child = Path(base) / name
                if _is_skipped_header_dir(name):
                    child_norm = _norm_cache_path(child)
                    if not any(
                        exp_norm == child_norm or exp_norm.startswith(child_norm + os.sep)
                        for exp_norm in explicit_norms
                    ):
                        continue
                kept_dirs.append(name)
            dirnames[:] = kept_dirs
            for name in sorted(filenames):
                if Path(name).suffix.lower() not in manifest_closure.HEADER_SUFFIXES:
                    continue
                entry = Path(base) / name
                try:
                    if not entry.is_file():
                        continue
                except OSError:
                    continue
                found.setdefault(_norm_cache_path(entry), entry)
    return [{"path": key, "sha256": _file_sha256(found[key])} for key in sorted(found)]


def compute_est_cache_key(
    target: Path,
    *,
    part: str | None = None,
    fast_coarse: bool = False,
    verilator_strict: bool = False,
    timeout: int = 30,
    tools: dict | None = None,
) -> tuple[str | None, dict]:
    """Build a precise content-hash cache key covering closure, config and tool fingerprints."""
    try:
        closures = manifest_closure.collect_closures([Path(target)])
    except OSError as exc:
        return None, {"reason": f"解析依赖闭包失败: {exc}"}
    if len(closures) != 1:
        return None, {
            "closure_count": len(closures),
            "reason": f"目标解析得到 {len(closures)} 个闭包，无法生成单一缓存键",
        }
    closure = closures[0]
    if closure.unresolved:
        return None, {"reason": "闭包未解析（unresolved）", "unresolved": list(closure.unresolved)}
    if closure.manifest.get("is_package"):
        return None, {"reason": "纯 package 模块（is_package=true），无综合顶层"}
    top = _infer_top(closure, None)
    if not closure.sources or not top:
        return None, {"reason": "缺少可编译 RTL 源文件或无法推断顶层模块名"}

    used_tools = tools if tools is not None else discover_tools()
    eff_part = part or closure.part
    family, _ = classify_xilinx_family(eff_part)
    clock_ns, clock_name = extract_min_clock_ns(closure.manifest)
    script_hashes = {
        "workbench_est_timing.py": _file_sha256(Path(__file__).resolve()),
        "manifest_closure.py": _file_sha256(Path(manifest_closure.__file__).resolve()),
    }
    stub_entries = []
    if closure.use_amd_stubs:
        for stub in _amd_stub_files(True):
            stub_entries.append({"path": _norm_cache_path(stub), "sha256": _file_sha256(stub)})
    source_entries = [
        {"path": _norm_cache_path(src), "sha256": _file_sha256(src)}
        for src in closure.sources
    ]
    incdir_entries = [_norm_cache_path(incdir) for incdir in closure.incdirs]
    header_dirs = list(closure.incdirs) + [Path(src).parent for src in closure.sources]
    header_entries = _scan_header_files(header_dirs, closure.incdirs)
    payload = {
        "cache_schema_version": CACHE_SCHEMA_VERSION,
        "est_timing_schema_version": EST_SCHEMA_VERSION,
        "script_hashes": script_hashes,
        "amd_stubs": stub_entries,
        "sources": source_entries,
        "incdirs": incdir_entries,
        "headers": header_entries,
        "config": {
            "top": top,
            "part": eff_part,
            "family": family,
            "clock_ns": clock_ns,
            "clock_name": clock_name,
            "defines": list(closure.defines),
            "param_overrides": list(closure.param_overrides),
            "use_amd_stubs": bool(closure.use_amd_stubs),
            "fast_coarse": bool(fast_coarse),
            "verilator_strict": bool(verilator_strict),
            "timeout": int(timeout),
        },
        "tools": {
            "oss_cad_root": _norm_cache_path(Path(used_tools["oss_cad_root"])) if used_tools.get("oss_cad_root") else None,
            "yosys_bin": _tool_binary_fingerprint(used_tools.get("yosys_bin")),
            "verilator_bin": _tool_binary_fingerprint(used_tools.get("verilator_bin")),
            "verilator_root": (
                _norm_cache_path(Path(used_tools["verilator_root"])) if used_tools.get("verilator_root") else None
            ),
        },
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    cache_key = sha256(encoded).hexdigest()
    meta = {
        "top": top,
        "part": eff_part,
        "family": family,
        "clock_ns": clock_ns,
        "source_count": len(source_entries),
        "header_count": len(header_entries),
    }
    return cache_key, meta


def read_est_cache(cache_path: Path) -> dict:
    """Return parsed cache payload, or {} on any missing/corrupt/invalid cache (miss)."""
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def load_cached_report(build_root: Path | None, cache_key: str | None) -> dict | None:
    if build_root is None or not cache_key:
        return None
    payload = read_est_cache(build_root / EST_CACHE_FILENAME)
    if not payload:
        return None
    if payload.get("cache_schema_version") != CACHE_SCHEMA_VERSION:
        return None
    if payload.get("cache_key") != cache_key:
        return None
    report = payload.get("report")
    if not isinstance(report, dict):
        return None
    if report.get("schema_version") != EST_SCHEMA_VERSION:
        return None
    results = report.get("results")
    if not isinstance(results, list) or not results:
        return None
    return report


def write_est_cache(build_root: Path, cache_key: str, report: dict) -> None:
    payload = {
        "cache_schema_version": CACHE_SCHEMA_VERSION,
        "cache_key": cache_key,
        "report": report,
    }
    cache_path = build_root / EST_CACHE_FILENAME
    try:
        text = json.dumps(payload, ensure_ascii=False, indent=2)
        build_root.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(text, encoding="utf-8")
    except (OSError, TypeError, ValueError) as exc:
        print(f"[WARN] 写入 est-timing 缓存失败（不影响本次运行）: {cache_path}: {exc}", file=sys.stderr)


def _blocking_codes_from_verilator(verilator: dict) -> list[str]:
    if not isinstance(verilator, dict):
        return []
    codes: list[str] = []
    blocking_warnings = verilator.get("blocking_warnings")
    if isinstance(blocking_warnings, (list, tuple)):
        for diag in blocking_warnings:
            if isinstance(diag, dict):
                code = str(diag.get("code") or "").upper()
                if code in BLOCKING_VERILATOR_CODES and code not in codes:
                    codes.append(code)
    code_counts = verilator.get("code_counts")
    if isinstance(code_counts, dict):
        for code in code_counts:
            upper = str(code).upper()
            if upper in BLOCKING_VERILATOR_CODES and upper not in codes:
                codes.append(upper)
    return codes


def _blocking_diag_brief(verilator: dict, *, limit: int = 3) -> str:
    parts = []
    warning_list = verilator.get("blocking_warnings")
    if not isinstance(warning_list, (list, tuple)):
        return ""
    for diag in warning_list[:limit]:
        if isinstance(diag, dict):
            fname = Path(str(diag.get("file") or "-")).name
            parts.append(f"{diag.get('code', '?')} {fname}:{diag.get('line', 0)}")
    return "; ".join(parts)


def _safe_int(value, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _is_missing_module_error(error) -> bool:
    if not isinstance(error, dict):
        return False
    code = str(error.get("code") or "").strip().upper()
    if code == "MODMISSING":
        return True
    message = str(error.get("message") or "").lower()
    return any(marker in message for marker in _MISSING_MODULE_MESSAGE_MARKERS)


def _all_errors_missing_module(verilator: dict, errors: list, error_count: int) -> bool:
    """Allow the missing-module warn branch only with full evidence, never on truncated lists."""
    if "all_errors_missing_module" in verilator:
        return verilator.get("all_errors_missing_module") is True
    if error_count <= 0 or not errors or len(errors) < error_count:
        return False
    return all(_is_missing_module_error(err) for err in errors)


def evaluate_pregate(
    report: dict,
    *,
    allow_high_risk: bool = False,
    soft_high_risk: bool = False,
) -> dict:
    """Evaluate a pre-gate report by strict priority without trusting any_hard_error or exit codes."""
    if not isinstance(report, dict):
        reason = "预检报告格式非法（非 JSON 对象），无法判定，告警放行"
        return {
            "action": "warn",
            "reasons": [reason],
            "summary_lines": [f"[EST-TIMING][WARN] {reason}"],
        }
    results = report.get("results")
    if not isinstance(results, list) or not results:
        reason = "预检报告缺少非空 results 列表，无法判定，告警放行"
        return {
            "action": "warn",
            "reasons": [reason],
            "summary_lines": ["[EST-TIMING][WARN] 预检报告为空（无结果条目）。"],
        }

    hard_blocks: list[str] = []
    high_blocks: list[str] = []
    warnings: list[str] = []
    summary_lines: list[str] = []

    for raw_item in results:
        if not isinstance(raw_item, dict):
            warnings.append("预检报告包含非法结果条目（非对象），已忽略并告警放行")
            summary_lines.append("[EST-TIMING][WARN] 忽略非法结果条目（非对象）。")
            continue
        module = str(raw_item.get("module") or "-")
        status = raw_item.get("status")
        if status == "skipped":
            summary_lines.append(f"[EST-TIMING SKIP] {module}: {raw_item.get('reason', '')}")
            continue
        if status == "unresolved":
            errors = [str(err) for err in (raw_item.get("errors") or [])]
            detail = "；".join(errors) if errors else "目标闭包未解析"
            warnings.append(f"{module}: unresolved（{detail}），告警放行")
            summary_lines.append(f"[EST-TIMING UNRESOLVED] {module}: {detail}")
            continue

        verilator = raw_item.get("verilator") if isinstance(raw_item.get("verilator"), dict) else None
        yosys = raw_item.get("yosys") if isinstance(raw_item.get("yosys"), dict) else None
        tool_issues = []
        if verilator is None:
            tool_issues.append("缺少 verilator 工具字典")
        elif verilator.get("status") not in VERILATOR_KNOWN_STATUSES:
            tool_issues.append(f"verilator.status 缺失或非法（{verilator.get('status')!r}）")
        if yosys is None:
            tool_issues.append("缺少 yosys 工具字典")
        elif yosys.get("status") not in YOSYS_KNOWN_STATUSES:
            tool_issues.append(f"yosys.status 缺失或非法（{yosys.get('status')!r}）")
        if tool_issues:
            detail = "；".join(tool_issues)
            warnings.append(
                f"{module}: 预检结果工具字段不完整（{detail}；status={status or '-'}），无法判定，告警放行"
            )
            summary_lines.append(
                f"[EST-TIMING][WARN] {module}: 工具字段不完整（{detail}；status={status or '-'}）。"
            )
        parts = []

        if verilator is not None:
            vstatus = verilator.get("status")
            reported_blocking = _safe_int(verilator.get("blocking_warning_count"))
            codes = _blocking_codes_from_verilator(verilator)
            blocking = reported_blocking if reported_blocking > 0 else len(codes)
            error_count = _safe_int(verilator.get("error_count"))
            raw_errors = verilator.get("errors")
            errors = raw_errors if isinstance(raw_errors, list) else []
            if reported_blocking > 0 or codes:
                code_text = "/".join(codes) if codes else "LATCH/UNOPTFLAT/MULTIDRIVEN/COMBDLY/BLKSEQ/INFINITELOOP"
                brief = _blocking_diag_brief(verilator)
                suffix = f"（{brief}）" if brief else ""
                hard_blocks.append(
                    f"{module}: Verilator 命中 {blocking} 项硬件硬阻断（{code_text}）{suffix}；"
                    "此类错误不可用 --allow-high-risk 放行，必须修复 RTL。"
                )
            elif error_count > 0 or errors:
                if error_count > 0 and errors and _all_errors_missing_module(verilator, errors, error_count):
                    warnings.append(
                        f"{module}: Verilator 仅报缺模块类 %Error（error_count={error_count}；"
                        "常见于例化加密 IP 或缺少 verif/models 模块），告警放行"
                    )
                else:
                    brief = _blocking_diag_brief({"blocking_warnings": errors})
                    suffix = f"（{brief}）" if brief else ""
                    hard_blocks.append(
                        f"{module}: Verilator 报出 {max(error_count, len(errors))} 个真实 %Error"
                        f"（非缺模块类）{suffix}；此类错误不可用 --allow-high-risk 放行，必须修复 RTL。"
                    )
            elif vstatus in ("unavailable", "timeout", "too_large", "unresolved"):
                warnings.append(f"{module}: Verilator {vstatus}（{verilator.get('error', '')}），告警放行")
            elif vstatus == "fail":
                warnings.append(
                    f"{module}: Verilator status=fail 但无错误诊断（error_count=0，blocking_warning_count=0），"
                    "可能为异常退出，告警放行"
                )
            parts.append(
                f"Verilator={str(vstatus or '-').upper()} (err={verilator.get('error_count', 0)}, "
                f"blocking={blocking}, review={verilator.get('review_warning_count', 0)})"
            )

        if yosys is not None:
            ystatus = yosys.get("status")
            risk = yosys.get("risk")
            if ystatus == "pass" and risk == "HIGH":
                risk_reason = yosys.get("risk_reason") or "预估逻辑级数/路径延迟超出目标周期"
                if allow_high_risk:
                    warnings.append(
                        f"{module}: Yosys 预估时序风险 HIGH（已由 --allow-high-risk 显式放行）：{risk_reason}"
                    )
                elif soft_high_risk:
                    warnings.append(
                        f"{module}: Yosys 预估时序风险 HIGH（sim 阶段仅告警放行，进 run synth 前将硬拦截）：{risk_reason}"
                    )
                else:
                    high_blocks.append(
                        f"{module}: Yosys 预估时序风险 HIGH：{risk_reason}；"
                        "可加 --allow-high-risk 显式放行，或先插流水线/拆子模块复测"
                    )
            elif ystatus in ("unavailable", "timeout", "too_large", "unresolved", "fail"):
                detail = yosys.get("error") or yosys.get("note") or ""
                warnings.append(f"{module}: Yosys {ystatus}（{detail}），告警放行")
            if ystatus == "pass":
                delay = yosys.get("est_delay_ns")
                delay_text = f", delay={delay}ns" if delay is not None else ""
                parts.append(f"Yosys=RISK:{risk or '?'}{delay_text}")
            else:
                parts.append(f"Yosys={str(ystatus or '-').upper()}")

        if not parts:
            parts.append(f"status={status or '-'}")
        summary_lines.append(f"[EST-TIMING] {module}: " + " | ".join(parts))

    if hard_blocks:
        action = "block"
        reasons = hard_blocks + high_blocks + warnings
    elif high_blocks and not allow_high_risk and not soft_high_risk:
        action = "block"
        reasons = high_blocks + warnings
    elif high_blocks or warnings:
        action = "warn"
        reasons = high_blocks + warnings
    else:
        action = "pass"
        reasons = []
    return {"action": action, "reasons": reasons, "summary_lines": summary_lines}


def should_cache_report(report: dict) -> bool:
    """Cache only when at least one non-skipped result exists and no tool is unstable/crashed."""
    results = report.get("results") if isinstance(report, dict) else None
    if not isinstance(results, list) or not results:
        return False
    non_skipped = [item for item in results if isinstance(item, dict) and item.get("status") != "skipped"]
    if not non_skipped:
        return False
    for item in results:
        if not isinstance(item, dict):
            continue
        for tool_key in ("verilator", "yosys"):
            tool = item.get(tool_key)
            if not isinstance(tool, dict):
                continue
            if tool.get("status") in UNCACHEABLE_TOOL_STATUSES:
                return False
            if tool_key == "yosys" and tool.get("status") == "fail":
                return False
            if (
                tool_key == "verilator"
                and tool.get("status") == "fail"
                and _safe_int(tool.get("error_count")) == 0
                and _safe_int(tool.get("blocking_warning_count")) == 0
            ):
                return False
    return True


def _format_hops(hb: dict, family: str) -> str:
    parts = []
    if hb.get("lut"):
        parts.append(f"LUT={hb['lut']}")
    if hb.get("carry4"):
        if family in ("xcup", "xcu") and hb.get("folded_carry8"):
            parts.append(f"CARRY4={hb['carry4']}(≈CARRY8:{hb['folded_carry8']})")
        else:
            parts.append(f"CARRY4={hb['carry4']}")
    if hb.get("carry8"):
        parts.append(f"CARRY8={hb['carry8']}")
    if hb.get("lutram"):
        parts.append(f"LUTRAM={hb['lutram']}")
    if hb.get("muxf"):
        parts.append(f"MUXF={hb['muxf']}")
    if hb.get("other"):
        parts.append(f"OTHER={hb['other']}")
    return ", ".join(parts) if parts else "none"


def render_text(report: dict) -> str:
    lines = []
    if report.get("cached"):
        lines.append("[EST-TIMING] (cached) 命中内容哈希缓存，复用上次预检报告。")
    for item in report.get("results", []):
        mod = item.get("module", "-")
        status = item.get("status")
        if status == "skipped":
            lines.append(f"[EST-TIMING SKIP] {mod}: {item.get('reason', '')}")
            continue
        if status == "unresolved":
            lines.append(f"[EST-TIMING UNRESOLVED] {mod}")
            for err in item.get("errors", []):
                lines.append(f"  - {err}")
            continue

        if item.get("clock_ns"):
            clk_str = f"{item['clock_ns']} ns ({item['target_mhz']} MHz)"
            if (item.get("clock_count") or 0) > 1 and item.get("clock_name") and item.get("clock_name") != "cli(--clock-ns)":
                clk_str += f" [多时钟按最快 min(clocks)={item['clock_name']}]"
        else:
            clk_str = "未指定"
        header = (
            f"[EST-TIMING] {mod} (top={item['top']} | part={item['part']} -> {item['family']} "
            f"| target={clk_str} | files={item['source_count']})"
        )
        lines.append(header)
        if item.get("family_note"):
            lines.append(f"  Note: {item['family_note']}")

        v = item.get("verilator")
        if v:
            if v["status"] in ("unavailable", "timeout"):
                lines.append(f"  [Verilator] {v['status'].upper()} ({v['elapsed_s']}s): {v.get('error', '')}")
            else:
                codes = ", ".join(f"{k}={n}" for k, n in sorted(v.get("code_counts", {}).items())) or "clean"
                lines.append(
                    f"  [Verilator --lint-only] {v['status'].upper()} ({v['elapsed_s']}s) "
                    f"err={v['error_count']} blocking={v['blocking_warning_count']} "
                    f"review={v['review_warning_count']} advisory={v['advisory_warning_count']} [{codes}]"
                )
                for diag in (v.get("errors", [])[:5] + v.get("blocking_warnings", [])[:5]):
                    lines.append(f"    [BLOCK] {diag['code']} {Path(diag['file']).name}:{diag['line']}: {diag['message']}")
                for diag in v.get("review_warnings", [])[:5]:
                    lines.append(f"    [REVIEW] {diag['code']} {Path(diag['file']).name}:{diag['line']}: {diag['message']}")

        y = item.get("yosys")
        if y:
            if y["status"] == "too_large":
                lines.append(f"  [Yosys-slang] TOO_LARGE ({y['elapsed_s']}s): {y.get('note', '')}")
            elif y["status"] != "pass":
                lines.append(f"  [Yosys-slang] {y['status'].upper()} ({y['elapsed_s']}s): {y.get('error', '')}")
            elif y.get("mode") == "fast-coarse":
                lines.append(
                    f"  [Yosys-slang coarse] RISK={y['risk']} ({y['elapsed_s']}s) | 粗网表深度={y['raw_ltp_levels']}"
                )
                lines.append(f"    评估: {y['risk_reason']}")
                lines.append(f"    最长路径: {y['startpoint']}  -->  {y['endpoint']}")
            else:
                hops = _format_hops(y["hop_breakdown"], item["family"])
                fmax = f"~{y['est_fmax_mhz']} MHz" if y.get("est_fmax_mhz") else "N/A"
                lines.append(
                    f"  [Yosys-slang] RISK={y['risk']} ({y['elapsed_s']}s) | "
                    f"等效逻辑级数={y['equiv_logic_levels']} (原始LTP={y['raw_ltp_levels']}: {hops}) | "
                    f"粗估延迟={y['est_delay_ns']} ns (粗估Fmax {fmax})"
                )
                lines.append(f"    评估: {y['risk_reason']}")
                lines.append(f"    最长路径: {y['startpoint']}  -->  {y['endpoint']}")
                if y.get("named_waypoints"):
                    lines.append(f"    关键途经: {' -> '.join(y['named_waypoints'])}")
                r = y["resources"]
                extra_res = []
                if r["lutram_prims"]:
                    extra_res.append(f"LUTRAM={r['lutram_prims']}")
                if r["srls"]:
                    extra_res.append(f"SRL={r['srls']}")
                if r["brams"]:
                    extra_res.append(f"BRAM={r['brams']}")
                if r["urams"]:
                    extra_res.append(f"URAM={r['urams']}")
                if r["dsps"]:
                    extra_res.append(f"DSP={r['dsps']}")
                tail = (" | " + " ".join(extra_res)) if extra_res else ""
                lines.append(
                    f"    资源粗估: LUT≈{r['est_luts']} FF={r['ffs']} CARRY={r['carries']}{tail}"
                )

    lines.append(f"提示: {report.get('disclaimer', '')}")
    return "\n".join(lines)


def resolve_est_cache_build_root(target: Path) -> Path | None:
    """Return <subsys>/build/<mod> for a single module dir under a subsystem, else None."""
    try:
        resolved = Path(target).resolve(strict=True)
    except OSError:
        return None
    if not resolved.is_dir():
        return None
    manifest = load_manifest(resolved)
    if not isinstance(manifest, dict) or manifest.get("kind") != "module" or manifest.get("is_package"):
        return None
    parent_manifest = load_manifest(resolved.parent)
    if not isinstance(parent_manifest, dict) or parent_manifest.get("kind") != "subsystem":
        return None
    return resolved.parent / "build" / resolved.name


def main(argv=None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")

    parser = argparse.ArgumentParser(
        prog="fpga_wb.py est-timing",
        description="不开 Vivado 的秒级预综合快速分析（Verilator --lint-only + Yosys read_slang + synth_xilinx + 单周期 ltp）",
    )
    parser.add_argument("target", type=Path, nargs="?", default=Path.cwd(), help="模块目录、子系统目录或单个 RTL 文件")
    parser.add_argument("--top", help="显式指定顶层模块名（覆盖 manifest.top）")
    parser.add_argument("--part", help="显式指定 AMD/Xilinx 器件型号（覆盖 manifest.part）")
    parser.add_argument("--family", choices=("xc7", "xcu", "xcup"), help="显式指定 Yosys synth_xilinx 目标族")
    parser.add_argument("--clock-ns", type=float, help="显式指定目标时钟周期（ns，覆盖 manifest.clocks）")
    parser.add_argument("--no-verilator", action="store_true", help="跳过 Verilator --lint-only")
    parser.add_argument("--no-yosys", action="store_true", help="跳过 Yosys read_slang + synth_xilinx 逻辑级数估算")
    parser.add_argument("--fast-coarse", action="store_true", help="仅跑到 synth_xilinx coarse 阶段（适合超大模块数秒粗查）")
    parser.add_argument("--verilator-strict", action="store_true", help="开启 Verilator 原生 -Wall（不屏蔽包参数/文件名噪声）")
    parser.add_argument("--oss-cad-dir", type=Path, help="指定 OSS CAD Suite 根目录（默认自动探测 C:\\DevSoft\\OssCadSuite）")
    parser.add_argument("--timeout", type=int, default=30, help="Yosys 单模块超时时间（秒，默认 30，超时记为 TOO_LARGE）")
    parser.add_argument("--fail-on-high-risk", action="store_true", help="当预估时序风险为 HIGH 时返回退出码 1")
    parser.add_argument("--no-cache", action="store_true", help="强制跳过 est_timing_cache.json 缓存读写")
    parser.add_argument("--json", action="store_true", help="输出 UTF-8 JSON")
    args = parser.parse_args(argv)

    if args.no_verilator and args.no_yosys:
        parser.error("--no-verilator 与 --no-yosys 不能同时指定。")

    cache_disabled = (
        args.no_cache
        or args.no_verilator
        or args.no_yosys
        or args.fast_coarse
        or args.clock_ns is not None
        or args.top is not None
        or args.part is not None
        or args.family is not None
        or args.verilator_strict
    )
    tools = None
    cache_build_root = None
    cache_key = None
    cached_report = None
    from_cache = False
    if not cache_disabled:
        cache_build_root = resolve_est_cache_build_root(args.target)
        if cache_build_root is not None:
            tools = discover_tools(args.oss_cad_dir)
            cache_key, _cache_meta = compute_est_cache_key(
                args.target,
                part=args.part,
                timeout=args.timeout,
                tools=tools,
            )
            if cache_key:
                cached_report = load_cached_report(cache_build_root, cache_key)

    if cached_report is not None:
        report = cached_report
        from_cache = True
    else:
        report = estimate_target(
            args.target,
            top=args.top,
            part=args.part,
            family_override=args.family,
            clock_ns_override=args.clock_ns,
            run_verilator=not args.no_verilator,
            run_yosys=not args.no_yosys,
            fast_coarse=args.fast_coarse,
            verilator_strict=args.verilator_strict,
            oss_cad_dir=args.oss_cad_dir,
            timeout=args.timeout,
            tools=tools,
        )
        if not cache_disabled and cache_build_root is not None and cache_key:
            post_key, _post_meta = compute_est_cache_key(
                args.target,
                part=args.part,
                timeout=args.timeout,
                tools=tools,
            )
            if post_key == cache_key and should_cache_report(report):
                write_est_cache(cache_build_root, cache_key, report)

    output_report = dict(report)
    output_report["cached"] = from_cache
    if args.json:
        print(json.dumps(output_report, ensure_ascii=False, indent=2))
    else:
        print(render_text(output_report))

    if report["any_unavailable"]:
        return 2
    if report["any_hard_error"]:
        return 1
    if args.fail_on_high_risk and report["any_high_risk"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
