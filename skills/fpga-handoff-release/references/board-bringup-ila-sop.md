# 板级 Bring-up 与无污染在线调试 SOP

> 适用：板级参考工程 `*_top_prj/` 首次上电、功能 Bring-up、根因定位与发布前调试资产拆除。配套门禁：`fpga_wb.py doc update-impl <board_prj> --release` 与 `fpga_wb.py doctor <subsystem> --strict`。

## 1. 阶段 1：上电静态与时钟复位核查

| 顺序 | 检查项 | 判据与操作 |
| --- | --- | --- |
| 1.1 | 电源与配置引脚 | 核对原理图与 XDC 中 `CFGBVS`/`CONFIG_VOLTAGE` 与 bank 实际供电一致；上电前测各电源轨对地阻值无短路 |
| 1.2 | 烧录与配置完成 | 用 Vivado Hardware Manager 下载 `bit/<top>.bit`，确认 DONE 指示正常且无 CRC/配置错误 |
| 1.3 | 主晶振与 MMCM/PLL | 用示波器确认主晶振起振与频偏；读取时钟管理 IP 的 `locked` 状态并核对 `doc/impl.md` 中的时钟约束 |
| 1.4 | 复位释放序列 | 确认外部复位由 P11 复位定序器同步释放，各域 `i_rst_n` 在时钟稳定且 `locked` 之后释放、无毛刺 |
| 1.5 | 静态引脚电平 | 核对 `IOBUF` 上电高阻（`T=1'b1`）与串行外设空闲电平（UART TX 高、I2C SCL/SDA 高、SPI CS 高） |
| 1.6 | 时钟质量与跨域关系 | 用示波器或片上探针确认主时钟频率、抖动与占空比，核对 `set_clock_groups`/`set_false_path` 与设计时钟拓扑一致 |
| 1.7 | 引脚方向与上下拉 | 对照原理图核对双向总线上下拉电阻、输入方向与 `IOBUF` 三态隔离点，确认无总线争用 |
| 1.8 | LVDS 端接唯一性 | 高速 LVDS 接收接口须对照原理图与 XDC 核实片内端接（`DIFF_TERM_ADV = "TERM_100"`）与板级外置 100 Ω 贴片电阻**严格二选一**，严禁双重端接（摆幅减半导致眼图闭合）或漏端接（反射振铃） |

- 未通过阶段 1 不得进入阶段 2；先排除电源、时钟与复位三类硬故障，再开展功能定位。
- 阶段 1 全部检查项通过后填写 `doc/board_bringup.md` 第 1 节硬件连接与烧录步骤。
- 上电前逐项记录实测值，异常项直接写入 `doc/pitfalls.md` 防复发。

## 2. 阶段 2：零重编常驻 CSR 诊断（优先于插 ILA）

| 优先级 | 诊断动作 | 定位目标 |
| --- | --- | --- |
| 2.1 | 先读 P13/P17 的 `VERSION`/构建标识 | 确认比特流与源码基线一致，避免烧错工程 |
| 2.2 | 查 `W1C` Sticky 故障位（P17 可观测性） | 定位溢出、看门狗超时、协议错等历史故障 |
| 2.3 | 查握手看门狗超时与 FIFO 水位峰值 | 定位反压停顿、背压堆积与偶发丢包 |
| 2.4 | 读 FSM 只读状态字段 | 判断卡死状态与异常转移，优先避免插入 ILA |
| 2.5 | 对照 `doc/impl.md` 与 `doc/board_bringup.md` 基线 | 确认当前比特流对应基线与已知限制 |

- 结论：约 80% 的卡死/丢包问题可在不重编比特流下通过常驻 CSR 诊断定位。
- 若 CSR 读回全 0/全 F 或总线无响应，先回查地址映射、时钟复位与 P13 未映射地址响应配置，再考虑阶段 3。
- 每次复现前后保存 Sticky 位与水位峰值，便于区分“首次触发”与“持续卡死”；清零 Sticky 前须先解除卡死条件。
- W1C 位清零顺序：先记录原始值，再写 1 清除，随后读回确认；若瞬间再次置位，说明故障条件仍持续存在。
- 水位峰值与看门狗超时同时置位时优先排查反压源，再排查上游发包速率与背压释放逻辑。

## 3. 阶段 3：无污染动态挂载 ILA / VIO（绝不污染可综合 RTL）

| 约束 | 要求 |
| --- | --- |
| **观测信号** | 优先在 RTL 声明处加 `(* mark_debug = "true" *)`，或在**综合后（post-synth、`opt_design` 之前）**用 Tcl 执行 `set_property MARK_DEBUG true [get_nets <net>]`；严禁等到实现后（post-route）才标（多数内部网已被优化删改） |
| **硬核防雷红线** | `mark_debug` 隐式等效 `DONT_TOUCH`：**严禁直接标在 BRAM 首级读出（`ram_q0`）、DSP 中间乘积级（`mult_s2`）或跨 SLR 寄存链上**（会打碎 `DOA_REG`/`MREG`/Laguna 吸收导致时序雪崩）；观测硬核路径必须旁路引出独立观测副本再挂 `mark_debug` |
| **调试脚本** | 使用独立调试 Tcl 脚本调用 `create_debug_core u_ila_0 ila` 与 `connect_debug_port` 挂载，严禁在业务 RTL 源码中直接例化 ILA IP |
| **VIO 隔离** | 确需交互驱动时，VIO IP 严格隔离在 `rtl/board/` 的 `` `ifdef SYNTHESIS `` 保护块内，并同步更新 `verif/verif.md` 第 5 节 DUT 边界 |
| **命名规范** | 调试信号统一使用 `vio_`/`ila_` 前缀（遵守 `V12`），禁止在普通上游业务模块中使用该前缀 |
| **资产归档** | 调试 Tcl、触发条件与导出波形在抓数后统一归档或移除，仓库根目录禁止散落临时波形/日志 |

独立调试 Tcl 示例（在**综合后网表、`opt_design` 之前**执行，不修改可综合 RTL；多比特总线连接前必须先配 `PORT_WIDTH`，挂载完毕后调用 `implement_debug_core` 再跑实现）：

```tcl
# 在综合后网表（opt_design 之前）挂载 ILA，不修改任何可综合 RTL
set_property MARK_DEBUG true [get_nets {u_core/u_fsm/fsm_state[*] u_core/u_fifo/wlevel[*]}]
create_debug_core u_ila_0 ila
set_property C_DATA_DEPTH 1024 [get_debug_cores u_ila_0]
set_property C_INPUT_PIPE_STAGES 1 [get_debug_cores u_ila_0]
connect_debug_port u_ila_0/clk [get_nets i_clk]
set probe0_nets [get_nets {u_core/u_fsm/fsm_state[*]}]
set_property PORT_WIDTH [llength $probe0_nets] [get_debug_ports u_ila_0/probe0]
connect_debug_port u_ila_0/probe0 $probe0_nets
create_debug_port u_ila_0 probe
set probe1_nets [get_nets {u_core/u_fifo/wlevel[*]}]
set_property PORT_WIDTH [llength $probe1_nets] [get_debug_ports u_ila_0/probe1]
connect_debug_port u_ila_0/probe1 $probe1_nets
implement_debug_core
```

- 配合 Vivado Hardware Manager（宿主已接入 `hw-ila-debug` / `hw-vio-debug` 技能时按其流程）设置触发条件、启动抓数并导出 CSV/VCD 波形做根因定位。
- 触发条件建议：低概率故障用状态机异常或握手超时事件，数据错误用错误标志叠加地址/通道组合；避免全程条件触发淹没存储深度。
- 抓数前先确认 `mark_debug` 信号未跨 CDC 或高扇出关键路径，以免改变布局布线后掩盖时序问题。
- 波形导出后立即标注关键时间点（复位释放、校准完成、异常触发沿），并与 `doc/board_bringup.md` 记录的问题现象对齐。
- 若 ILA 抓数显示与 CSR 状态矛盾，优先核对调试网表是否与当前 `bit/<top>.ltx` 同批次生成，防止探针映射错位。

## 4. 阶段 4：抓数后一键拆除与发布签核

1. 移除 RTL 中的 `mark_debug` 属性与独立调试 Tcl 脚本；若曾临时加入 VIO IP，一并移除 `rtl/board/` 内的 `` `ifdef SYNTHESIS `` 调试块。
2. 重跑板级实现与比特流生成：`pwsh -NoProfile -File prj/run_vivado.ps1 -Step bit`（在板级工程根目录执行）。
3. 执行 `fpga_wb.py doc update-impl <board_prj> --release`，核验 `doc/reports/debug_audit_impl.rpt` 中 `DEBUG_CORES=0`、`MARK_DEBUG_NETS=0`、`VIO_ILA_CELLS=0`。
4. 更新文档并签核：
   - 实板测试证据（测试项、结论、关键实测指标、日期、对应比特流）写入 `doc/board_bringup.md` 第 2 节实板基线表；
   - 踩坑与防复发措施写入 `doc/pitfalls.md`，修订历史写入 `README.md` 第 3 节；
   - 运行 `fpga_wb.py doctor <subsystem> --strict` 与 `fpga_wb.py status <subsystem> --check`，确认无卫生违规且证据最新。

| 拆除核对项 | 通过判据 |
| --- | --- |
| 业务 RTL | 无 `mark_debug` 属性、无 `vio_`/`ila_` 信号、无 ILA/VIO IP 例化 |
| 板级 `rtl/board/` | 无遗留 VIO 调试块，`verif/verif.md` 第 5 节 DUT 边界同步更新 |
| 发布审计报告 | `doc/reports/debug_audit_impl.rpt` 三项计数全部为 0 |
| 文档与门禁 | `doc/board_bringup.md` 第 2 节与 `doc/pitfalls.md` 已更新，`doctor --strict` 通过 |

```text
发布前零污染硬指标：DEBUG_CORES=0  MARK_DEBUG_NETS=0  VIO_ILA_CELLS=0
```

## 5. 阶段 5：双镜像防变砖远程升级（QuickBoot / XAPP1081 范式）

支持现场远程升级（SPI/QSPI Flash）的板级产品工程，必须采用 **Golden + Update 双镜像 + Switch Word 原子切换** 架构防断电变砖：

1. **五步原子升级序列**：① 先擦除 Critical Switch Word 扇区（使上电强制回落 Golden 镜像）→ ② 擦除并烧写 Update 镜像区 → ③ 整区回读校验 CRC-32 与镜像头签名 → ④ 校验全通过后再最后一步回写 Switch Word 指向 Update 地址 → ⑤ 触发 `ICAPE3` IPROG 热重配或重启，并用 `USR_ACCESS` 寄存器（构建时注入时间戳/版本）核实当前运行的是 Update 还是回退的 Golden。
2. **硬件引脚与在线烧写约束**：配置 Flash 的硬件复位脚建议联动 FPGA `INIT_B`（防热重配期间 Flash 残留 4-Byte/Quad 状态导致引导失败）；用户逻辑在线读写配置 Flash 必须经 `STARTUPE3` 原语的 `USRCCLKO` 驱动配置时钟，严禁直接复用普通 I/O 引脚。
