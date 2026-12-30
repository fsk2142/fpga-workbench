"""Single-source rigid skeleton schema for subsystem, module, and board_prj."""



GITKEEP = ".gitkeep"
GIT_META_FILES = (".gitignore", ".gitattributes")

# Subsystem
SUBSYSTEM_REQUIRED_FILES = (".fpga-workbench.json", "README.md", "HANDOFF.md", "DEV_LOG.md")
SUBSYSTEM_REQUIRED_DIRS = ("ref", "scripts")
SUBSYSTEM_RUNTIME_DIRS = ("build",)

# Module
MODULE_REQUIRED_FILES = (".fpga-workbench.json",)
MODULE_REQUIRED_DIRS = ("rtl", "spec", "verif", "synth")
MODULE_REQUIRED_SUBDIRS = (
    "verif/cases",
    "verif/models",
    "verif/scripts",
    "verif/vectors",
    "synth/reports",
)
MODULE_OPTIONAL_RTL_SUBDIRS = ("arch",)
MODULE_REQUIRED_SPEC_FILES = ("spec.md", "pitfalls.md", "lint.md")
MODULE_RUNTIME_DIRS = ()

# Board project
BOARD_REQUIRED_FILES = (".fpga-workbench.json", "README.md")
BOARD_REQUIRED_DIRS = ("rtl", "xdc", "prj", "verif", "doc", "ref", "bit")
BOARD_REQUIRED_SUBDIRS = (
    "verif/cases",
    "verif/models",
    "verif/host",
    "doc/reports",
)
BOARD_REQUIRED_PRJ_FILES = ("rtl_sources.tcl", "create_project.tcl", "build_bit.tcl", "run_vivado.ps1")
BOARD_REQUIRED_VERIF_FILES = ("run.do", "run_all.ps1", "verif.md")
BOARD_REQUIRED_DOC_FILES = ("impl.md", "board_bringup.md", "pitfalls.md")
BOARD_RUNTIME_DIRS = ()


def module_required_verif_files(name: str) -> tuple[str, ...]:
    return (
        f"tb_{name}.sv",
        f"tb_{name}_cov.sv",
        "run.do",
        "run_all.ps1",
        "verif.md",
    )


def module_allowed_verif_files(name: str) -> set[str]:
    return set(module_required_verif_files(name)) | {f"{name}_tb_common.svh"}


def module_required_synth_files(name: str, manifest: dict | None) -> tuple[str, ...]:
    files = ["run_synth.tcl", "run_synth.ps1", "synth.md"]
    is_pkg = bool((manifest or {}).get("is_package"))
    if not is_pkg:
        files.append(f"{name}.xdc")
    clocks = (manifest or {}).get("clocks")
    if isinstance(clocks, dict) and len(clocks) > 1:
        files.append("report_cdc.tcl")
    return tuple(files)


def dev_log_template(name: str, today: str) -> str:
    """Single-source Markdown template for subsystem root DEV_LOG.md."""
    return (
        f"# {name} — 开发决策与攻关日志（DEV_LOG）\n\n"
        f"- **子系统**：`{name}` ｜ **最后更新**：{today}\n"
        "- **维护约定**：记录架构/实现权衡（`ADR`）、关键问题排错复盘（`ISS`）与暂缓折中项（`TD`）；"
        "单模块持续生效的简明防雷条款同步摘要至对应模块 `spec/pitfalls.md`。\n\n"
        "## 速查索引\n\n"
        "| 编号 | 日期 | 类型 | 涉及模块 | 主题摘要 | 状态 |\n"
        "| --- | --- | --- | --- | --- | --- |\n"
        "<!-- DEV_LOG_INDEX_END -->\n\n"
        "---\n\n"
        "## 一、方案与架构决策记录（ADR）\n\n"
        "> 回答：**为什么选 A？收益与代价是什么？为什么不选 B/C？**\n\n"
        "<!-- DEV_LOG_ADR_END -->\n\n"
        "---\n\n"
        "## 二、问题排查与踩坑复盘（ISS）\n\n"
        "> 回答：**出了什么问题？根因是什么？怎么修的？如何防复发？**\n\n"
        "<!-- DEV_LOG_ISS_END -->\n\n"
        "---\n\n"
        "## 三、待后续优化 / 已知折中项（Open Trade-offs）\n\n"
        "| 编号 | 涉及模块 | 当前折中方案 | 后续优化触发条件 | 关联记录 |\n"
        "| --- | --- | --- | --- | --- |\n"
        "<!-- DEV_LOG_TD_END -->\n"
    )
