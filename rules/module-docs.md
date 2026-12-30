---
trigger: glob
globs: "**/spec/*.md, **/synth/*.md, **/verif/*.md, **/doc/*.md, **/DEV_LOG.md, **/README.md, **/HANDOFF.md"
---

# 模块与板级文档分工

所有状态类文档实行**原地覆盖写**，只记录当前最新有效结论，禁止堆砌按日期命名的过程流水账。

## 子系统根目录（3 份核心文档）

| 文件 | 记录内容 | 约束 |
| --- | --- | --- |
| `README.md` | 子系统总览、模块与板级工程清单、常用命令 | 原地覆盖 |
| `HANDOFF.md` | 定版交接基线、五项统一契约与验收清单 | 原地覆盖 |
| `DEV_LOG.md` | 开发全过程架构选型决策（`ADR`：为何选 A、收益与代价、为何不选 B/C）、关键排错与踩坑复盘（`ISS`：现象/根因/修法/防复发）与待优化折中项（`TD`），通过 `fpga_wb.py doc add-adr` / `add-issue` / `add-td` 自动递增编号并刷新速查索引 | 长期沉淀、不设 120 行上限；单模块仍生效的简明防雷条目同步摘要到模块 `spec/pitfalls.md` |

## 独立 IP 模块（5 份标准文档）

| 文件 | 记录内容 | 约束 |
| --- | --- | --- |
| `spec/spec.md` | 固定 8 节（功能与范围 / 功能框架图与子模块 / 时钟与复位 / 参数与 R65 守卫 / 顶层接口 / 协议状态机与时序 / 设计边界 / 精简修订历史） | 原地覆盖，必含框图，修订历史只留关键版本（≤12 条） |
| `spec/pitfalls.md` | 仍有效的硬件/仿真坑点、反直觉约束及未关闭限制（`fpga_wb.py doc add-pitfall`） | ≤ 120 行，失效即删 |
| `spec/lint.md` | 1 张总表汇总 RTL 格式 / 仿真 / 覆盖 / 综合 / CDC 状态与 RTL SHA256（`fpga_wb.py doc sync-lint <module> --check`）；总结论严格三态：`PASS`（无严重无待确认）、`PARTIAL`（有待确认或未运行）、`FAIL`（有严重） | ≤ 25 行，不抄写报告细节 |
| `verif/verif.md` | 复现命令、双 TB 结果、功能与结构覆盖率汇总、关键场景与验证边界（`fpga_wb.py doc update-verif`） | 原地覆盖，30~60 行 |
| `synth/synth.md` | 目标器件、复现命令、资源、综合后时序（含 WPWS）、日志门禁计数、CDC 结论和阶段限制（`fpga_wb.py doc update-synth`） | 原地覆盖，30~50 行 |

## 板级参考工程（`doc/` 3 份 + `README.md` + `verif/verif.md`）

| 文件 | 记录内容 |
| --- | --- |
| `README.md` | 板级架构、系统框图、构建与仿真命令、第 3 节精简修订历史 |
| `doc/impl.md` | 板级综合/实现资源、post-route 时序（含 WPWS）、DRC 计数与报告链接（`fpga_wb.py doc update-impl`） |
| `doc/board_bringup.md` | 硬件连接与烧录步骤、上板测试脚本与实测基线表、接口与配置注意事项（原地覆盖写） |
| `doc/pitfalls.md` | 板级/Vivado/JTAG 踩坑备忘 |

保持既有协议和证据可追溯。未运行的步骤按“未运行”记录，严禁编造或复用过期数据。
