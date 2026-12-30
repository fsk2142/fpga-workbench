"""Zero-leak unified runner for QuestaSim and Vivado under <subsystem>/build/."""

import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys

import workbench_est_timing as est_timing
from workbench_est_timing import (
    EST_CACHE_FILENAME,
    load_cached_report,
    read_est_cache,
    write_est_cache,
)
from workbench_hygiene import load_manifest

__all__ = (
    "EST_CACHE_FILENAME",
    "load_cached_report",
    "read_est_cache",
    "write_est_cache",
)


DEFAULT_VIVADO_CANDIDATES = (
    Path(r"C:\AMDDesignTools\2025.2\Vivado\bin\vivado.bat"),
    Path(r"C:\Xilinx\Vivado\2025.2\bin\vivado.bat"),
)
SKIP_EST_ENV = "FPGA_WB_SKIP_EST"
LEGACY_SKIP_EST_ENV = "FSK_WB_SKIP_EST"
_TRUTHY_VALUES = frozenset({"1", "true", "yes", "on"})


def skip_est_from_env() -> bool:
    raw = os.environ.get(SKIP_EST_ENV)
    if raw is None:
        raw = os.environ.get(LEGACY_SKIP_EST_ENV, "")
    return raw.strip().lower() in _TRUTHY_VALUES


def est_disabled(args) -> bool:
    return bool(getattr(args, "skip_est", False)) or skip_est_from_env()


def _print_est_verdict(verdict: dict, *, cached: bool) -> None:
    action = str(verdict.get("action") or "pass")
    tag = " (cached)" if cached else ""
    print(f"[EST-TIMING] 前置快筛: {action.upper()}{tag}")
    for line in verdict.get("summary_lines") or []:
        print(line)
    reasons = verdict.get("reasons") or []
    if action == "block":
        print("[EST-TIMING] 前置快筛拦截，已中止后续仿真/综合：")
        for reason in reasons:
            print(f"  - {reason}")
        print(
            "  逃生提示: --allow-high-risk 仅放行 Yosys HIGH 风险（不可放行 Verilator 6 项硬阻断）；"
            "--skip-est 或 FPGA_WB_SKIP_EST=1 可显式跳过前置快筛。"
        )
    elif action == "warn":
        for reason in reasons:
            print(f"[EST-TIMING][WARN] {reason}")
        print("[EST-TIMING] 告警已放行；可用 --skip-est 或 FPGA_WB_SKIP_EST=1 跳过前置快筛。")


def run_est_pregate(
    target: Path,
    *,
    build_root: Path | None,
    part: str | None = None,
    allow_high_risk: bool = False,
    soft_high_risk: bool = False,
) -> int:
    """Run Verilator + Yosys pre-gate with content-hash cache; return 0 to continue, 1 to block."""
    tools = est_timing.discover_tools()
    if not tools.get("yosys_bin") and not tools.get("verilator_bin"):
        print("[EST-TIMING] 未检测到 OSS CAD Suite（yosys/verilator），自动跳过前置快筛。")
        return 0

    cache_key, _meta = est_timing.compute_est_cache_key(target, part=part, tools=tools)
    cached_report = load_cached_report(build_root, cache_key)
    if cached_report is not None:
        report = cached_report
        from_cache = True
    else:
        report = est_timing.estimate_target(target, part=part, tools=tools)
        from_cache = False
        if build_root is not None and cache_key:
            post_key, _post_meta = est_timing.compute_est_cache_key(target, part=part, tools=tools)
            if post_key == cache_key and est_timing.should_cache_report(report):
                write_est_cache(build_root, cache_key, report)

    verdict = est_timing.evaluate_pregate(
        report,
        allow_high_risk=allow_high_risk,
        soft_high_risk=soft_high_risk,
    )
    _print_est_verdict(verdict, cached=from_cache)
    return 1 if verdict.get("action") == "block" else 0


def resolve_build_root(target: Path) -> Path:
    parent = target.parent
    pm = load_manifest(parent)
    if pm and pm.get("kind") == "subsystem":
        return parent / "build" / target.name
    raise ValueError(f"{target} 不在子系统 (kind=subsystem) 目录下，禁止在模块内创建 build/；请先建立子系统或移入子系统。")


def find_vivado(explicit: Path | None) -> str:
    if explicit:
        return str(explicit)
    env_vivado = os.environ.get("XILINX_VIVADO")
    if env_vivado:
        for rel in ("bin/vivado.bat", "bin/vivado"):
            cand = Path(env_vivado) / rel
            if cand.is_file():
                return str(cand)
    for cmd in ("vivado.bat", "vivado"):
        found = shutil.which(cmd)
        if found:
            return found
    for pattern in (r"C:\AMDDesignTools\*\Vivado\bin\vivado.bat", r"C:\Xilinx\Vivado\*\bin\vivado.bat"):
        matches = sorted(Path(pattern[:3]).glob(pattern[3:]), reverse=True)
        for cand in matches:
            if cand.is_file():
                return str(cand)
    raise FileNotFoundError("未找到 Vivado 可执行文件，请通过 --vivado 或 XILINX_VIVADO 指定。")


def find_pwsh() -> str:
    for cmd in ("pwsh", "powershell"):
        found = shutil.which(cmd)
        if found:
            return found
    raise FileNotFoundError("未找到 pwsh 或 powershell。")


def cmd_sim(args) -> int:
    target = args.target.resolve(strict=True)
    runner = target / "verif/run_all.ps1"
    if not runner.is_file():
        raise FileNotFoundError(f"未找到仿真入口: {runner}")
    pwsh = find_pwsh()
    if not est_disabled(args):
        manifest = load_manifest(target)
        if not manifest:
            print("[EST-TIMING][WARN] 未找到有效 .fpga-workbench.json（缺失或 JSON 损坏），跳过前置快筛。")
        elif manifest.get("kind") == "module" and manifest.get("is_package") is not True:
            try:
                build_root = resolve_build_root(target)
            except ValueError:
                build_root = None
            if build_root is None:
                print("[EST-TIMING] 目标不在子系统目录下，跳过 est-timing 缓存读写，仅执行内存预检。")
            pregate_rc = run_est_pregate(
                target,
                build_root=build_root,
                part=None,
                allow_high_risk=bool(getattr(args, "allow_high_risk", False)),
                soft_high_risk=True,
            )
            if pregate_rc != 0:
                return pregate_rc
    return subprocess.run([pwsh, "-NoProfile", "-File", str(runner)], cwd=target, check=False).returncode


def cmd_synth(args) -> int:
    module = args.module.resolve(strict=True)
    tcl = module / "synth/run_synth.tcl"
    if not tcl.is_file():
        raise FileNotFoundError(f"未找到综合脚本: {tcl}")
    vivado = find_vivado(args.vivado)
    build_root = resolve_build_root(module)
    manifest = load_manifest(module)
    if not est_disabled(args):
        if not manifest:
            print("[EST-TIMING][WARN] 未找到有效 .fpga-workbench.json（缺失或 JSON 损坏），跳过前置快筛。")
        elif manifest.get("kind") == "module" and manifest.get("is_package") is not True:
            pregate_rc = run_est_pregate(
                module,
                build_root=build_root,
                part=args.part,
                allow_high_risk=bool(getattr(args, "allow_high_risk", False)),
            )
            if pregate_rc != 0:
                return pregate_rc
    eff_part = args.part or (manifest.get("part") if isinstance(manifest, dict) else None)
    build_dir = build_root / "synth"
    build_dir.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env["XILINX_LOCAL_USER_DATA"] = "NO"
    cmd = [
        vivado, "-mode", "batch", "-notrace",
        "-log", str(build_dir / "run_synth.log"),
        "-journal", str(build_dir / "run_synth.jou"),
        "-source", str(tcl),
    ]
    if isinstance(eff_part, str) and eff_part:
        cmd.extend(["-tclargs", eff_part])
    return subprocess.run(cmd, cwd=build_dir, env=env, check=False).returncode


def cmd_board(args) -> int:
    board = args.board.resolve(strict=True)
    step_map = {
        "create": ("vivado", board / "prj/create_project.tcl", "run_create_project"),
        "bit": ("vivado", board / "prj/build_bit.tcl", "build_bit"),
        "synth": ("synth", board / "prj/run_board_synth.tcl", "run_board_synth"),
    }
    sub_name, tcl, log_stem = step_map[args.step]
    if not tcl.is_file():
        raise FileNotFoundError(f"未找到板级脚本: {tcl}")
    vivado = find_vivado(args.vivado)
    build_dir = resolve_build_root(board) / sub_name
    build_dir.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env["XILINX_LOCAL_USER_DATA"] = "NO"
    cmd = [
        vivado, "-mode", "batch", "-notrace",
        "-log", str(build_dir / f"{log_stem}.log"),
        "-journal", str(build_dir / f"{log_stem}.jou"),
        "-source", str(tcl),
    ]
    return subprocess.run(cmd, cwd=build_dir, env=env, check=False).returncode


def main(argv=None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="零泄漏统一运行 QuestaSim / Vivado（产物隔离至 <subsystem>/build/）")
    sub = parser.add_subparsers(dest="stage", required=True)

    p_sim = sub.add_parser("sim", help="运行模块或板级联合仿真")
    p_sim.add_argument("target", type=Path)
    p_sim.add_argument("--skip-est", action="store_true", help="跳过前置 est-timing（Verilator + Yosys）快筛")
    p_sim.add_argument(
        "--allow-high-risk",
        action="store_true",
        help="仅放行 Yosys HIGH 风险告警（不可放行 Verilator 6 项硬阻断）",
    )

    p_synth = sub.add_parser("synth", help="在 build/<mod>/synth/ 下零泄漏运行 OOC 综合")
    p_synth.add_argument("module", type=Path)
    p_synth.add_argument("--part", default=None)
    p_synth.add_argument("--vivado", type=Path, default=None)
    p_synth.add_argument("--skip-est", action="store_true", help="跳过前置 est-timing（Verilator + Yosys）快筛")
    p_synth.add_argument(
        "--allow-high-risk",
        action="store_true",
        help="仅放行 Yosys HIGH 风险告警（不可放行 Verilator 6 项硬阻断）",
    )

    p_board = sub.add_parser("board", help="在 build/<board>/ 下零泄漏运行板级 Vivado 流程")
    p_board.add_argument("board", type=Path)
    p_board.add_argument("--step", choices=("create", "bit", "synth"), required=True)
    p_board.add_argument("--vivado", type=Path, default=None)

    args = parser.parse_args(argv)
    try:
        if args.stage == "sim":
            return cmd_sim(args)
        if args.stage == "synth":
            return cmd_synth(args)
        return cmd_board(args)
    except (OSError, FileNotFoundError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
