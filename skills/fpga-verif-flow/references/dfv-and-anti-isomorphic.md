# DFV 验证规划、防“同构自证”三层 Scoreboard 与 QuestaSim 2024.1 排障手册

按需阅读：为新模块规划验证、补齐边界覆盖、排查覆盖率空洞或失败波形诊断时使用本手册。日常回归入口与文件布局仍以 `fpga-verif-flow/SKILL.md` 为准；完整覆盖率汇总使用 `fpga_wb.py doc update-verif <module> --cov-report ... --profile <画像> --strict-cov`。

## 1. 面向设计的验证规划（DFV）

### 1.1 时间常数全参数化

- 凡包含毫秒级定时器的模块（如 P17 去抖计数 `STABLE_CYCLES`、握手看门狗 `WDOG_LIMIT`、路由查找超时 `LOOKUP_TIMEOUT`），必须把计数值暴露为顶层 parameter，并在 `spec/spec.md` 第 4 节登记 R65 参数守卫。
- 综合默认取物理真实周期；仿真顶层重载为 4–32 拍，使长超时、恢复与错误分支在微秒级仿真窗口内 100% 可达。
- 禁止在 RTL 内部硬编码长计数后靠 `force`/层次路径绕过；参数化计数同时改善综合时序与仿真可加速性。

### 1.2 零侵入黑盒可观测

- Testbench 严禁通过跨层层次路径（如 `dut.u_core.cnt_q`、`dut.u_fifo.mem`）窥探内部信号作为功能正确性判据；流水级重构不应导致 TB 大面积失效。
- 所有关键运行状态通过正规端口或 P17/P13 只读 CSR 暴露：W1C 粘滞故障位、FIFO 水位峰值、握手停顿看门狗、FSM 状态只读字段。
- 仿真观测点与上板可观测寄存器同源；若某一内部信号无法从端口/CSR 观察，先补可观测接口或调整架构，再编写对应检查。

### 1.3 双 TB 刚性分层

| 文件 | 职责 | 交付要求 |
| --- | --- | --- |
| `verif/tb_<module>.sv` | 主功能 0-LSB 精确比对、极值边界、异常帧与运行中途热复位 | 失败明确报错并以非零退出码结束 |
| `verif/tb_<module>_cov.sv` | 场景遍历、受控 `covergroup` 命中与 UCDB 代码/断言覆盖率达标 | 功能覆盖与 UCDB 结构覆盖分别报告 |
| `verif/<module>_tb_common.svh` | 共用任务、总线采样、事务重组 Monitor 与断言辅助 | 由两个 TB 以 `` `include `` 共用，不复制粘贴 |

- 专用场景与长期探针放 `verif/cases/`；专用仿真模型与原语桩放 `verif/models/`；向量生成与比对脚本放 `verif/scripts/`；手工静态金标放 `verif/vectors/`。
- 可复用 SVA/BFM 从本技能 `assets/sva/`、`assets/bfm/` 复制到模块 `verif/models/` 后按 `` `include `` 引用，不要将技能目录路径写进模块脚本。

## 2. 防“同构自证”双轨独立金标与三层 Scoreboard

当同一个实现思维参照刚写完的 RTL 编写 Scoreboard 时，DUT 与 TB 会共享同一套错误心智模型（例如同样把网络大端当小端、同样少算 1 拍边界），形成“全绿假通过”的同构自证闭环。必须通过**规格驱动双轨隔离 + 三层 Scoreboard 解耦 + 变异抽检验真**切断闭环。

### 2.1 双轨物理隔离

- **轨 1（规格驱动独立金标，架构与规格阶段负责）**：在任何 RTL 落盘之前，仅依据 `spec/spec.md` 与第 6 节微架构设计卡，以独立高级语言（优先 Python，存于 `verif/scripts/gen_vectors.py` 或 `verif/models/ref_<module>.py`，输出静态金标至 `verif/vectors/`）实现事务级或定点参考算法（明确区分 **Bit-Exact 0-LSB** 与 **Bounded-ULP**，后者须同步统计均值偏置与饱和率）。注意负数右移/除法取整方向对齐：SystemVerilog 算术右移 `>>>` 与 Python `//` 均为**向负无穷取整**（`-1 >>> 1 == -1`），而 C/C++ `/` 为**向零取整**（`-1 / 2 == 0`），定点算法金标与 RTL 必须在规格中明确对齐，避免负数区大面积差 1 LSB。
- **轨 2（RTL 实现与激励平台，RTL 实现阶段负责）**：依据规格实现 `rtl/<module>.sv` 与直接消费 `verif/vectors/` 的 `verif/tb_<module>.sv`；严禁在 TB 中复抄 DUT 内部位级公式来“自己算期望”。
- 两轨之间只通过规格文档与静态向量交互：轨 1 不读取 RTL 源码，轨 2 不反向修改金标算法来迁就 DUT。

### 2.2 三层 Scoreboard 解耦

| 层级 | 载体与挂载方式 | 核心检查职责与防空洞契约 | 典型避坑要点 |
| --- | --- | --- | --- |
| **L1：协议与电气健康层（拍级 SVA）** | 从 `assets/sva/` 复制 `wb_sva_axis.svh`、`wb_sva_axil.svh`、`wb_sva_axi4.svh`、`wb_sva_cdc.svh` 至 `verif/models/` 并 `` `include `` 内联例化 | 核验复位清零 `valid`、停顿期载荷稳定、AXI4 16 位无溢出 4KB 边界与在途 ID 保序、全周期控制端口与有效载荷非 X/Z（`!$isunknown`）；每条 `assert property (A \|-> B)` 强制配对 `cover property (A)` 证明前件非空洞 | 断言不能只覆盖正常路径；前件永不成立的空洞断言必须补激励或先删掉 |
| **L2：事务重组层（Monitor）** | 在 `verif/<module>_tb_common.svh` 内仅在合法握手沿（`tvalid && tready` 等）触发采样 | 自动剥离任意反压停顿与气泡，将拍级总线流重组为完整事务对象（帧字节数组、AXI4 Burst、2D 图像帧）推入期望/实测队列 | 按握手事件而非固定拍数等待，确保流水改拍不破坏校验器 |
| **L3：业务语义核对层（Checker）** | 比对 L2 队列与轨 1 独立金标向量 + 全边界压力矩阵 | 逐事务执行 0-LSB 数值与协议语义比对，检测丢包、多包、乱序及仿真结束时队列未清空残留；强制灌入 4 档反压与**恶意反压四件套**（单拍脉冲 `ready`、`valid` 先到后停顿、背靠背 `tlast` 后紧接长停顿、复位期 `ready=1`）、单拍包（`SOF && tlast`）、极值长度（`0` / `1` / `max` / `max+1`）与**脏数据热复位** | 极值测试严禁跳过“整页/最大长 + 1”等边界；仿真结束必须检查期望队列与实测队列同时清空 |

- 分层失败的定位口径：L1 失败先修协议/复位/稳定性契约；L2 失败排查握手采样或事务边界；L3 失败再对照独立金标与规格卡。三层不得互相吞并错误。
- **AXI4 防死锁必测六项（AMBA 死锁专题）**：凡涉及 AXI4-MM/互联/DMA 模块，L1/L3 须补充验证：① **B-Read 独立性**（不因未收 B 阻塞 AR，也不因未完 R 阻塞 B）；② **5 通道独立缓冲/Skid**（严禁跨通道共用缓冲或 Skid 造成 4 通道循环死锁）；③ **满 Outstanding + 下游 R/B 停顿**不锁死；④ **同 ID 保序 vs 跨 ID 乱序**及同址写后读顺序；⑤ **Narrow Transfer** 字节选通 `WSTRB` 与 `WLAST` 拍数严格对齐；⑥ 单口 DDR 场景下 DMA 描述符读与数据通路防优先级反转饿死。

## 3. 变异思维验证与关键变异点

验证充分性不能只看“编译仿真全绿”，必须以变异思维检验测试平台是否真正具备杀伤力：对 RTL 单点植入硬件语义变异体后重跑同一套测试与向量，若测试仍然通过则说明对应边界/契约漏测，应把存活变异体回喂补齐激励。

- **隔离执行**：使用 `fpga_wb.py mutate rtl/<module>.sv --sim-cmd "<仿真命令，含 {mutated_file} 与 {work_dir}>" [--work-dir ../build/<module>/verif/mutate] [--max-mutants 12] [--seed 42] [--timeout 60] [--min-kill-rate 0.85] [--strict-critical] --json` 执行抽检。工具仅在沙箱 `work_dir/mutated_rtl/<filename>` 固定槽位覆写 RTL 副本，原始 `rtl/<module>.sv` 保持只读且执行前后校验 SHA256 一致；`--sim-cmd` 以解析后的绝对 `work_dir` 为工作目录执行，相对 `--work-dir` 与报告字段统一输出 `.resolve()` 绝对路径。省略 `--work-dir` 且目标位于 `<subsystem>/<mod>/rtl/` 且模块/子系统 `.fpga-workbench.json` 分别满足 `kind=module`/`kind=subsystem` 时，自动落到 `<subsystem>/build/<mod>/verif/mutate`，否则拒绝推导并提示显式 `--work-dir`。`--dry-run` 对独立 RTL 不要求 `--work-dir`。运行前先对未变异原文做一次基线冒烟，基线失败立即以退出码 `2` 报错；随后每个变异体非 0 退出记 `KILLED`、超时记 `TIMEOUT`（回收整个进程树）、0 退出记 `SURVIVED`。可先用 `--dry-run` 仅审阅确定性的分层抽样变异体：关键算子最多占 `min(max_mutants, max(2, max_mutants // 2))` 槽，其余槽在非关键算子间轮询；`critical_total == 0` 时 `critical_kill_rate` 为 `null`，无候选点时 `--min-kill-rate` 仅提示不误判失败。
- **当前已实装五类变异算子**：`MUT_DROP_RST`（严格复位后缀匹配的 `if (reset...)` 替换为 `if (1'b0)`，不误伤 `rst_cnt`）；`MUT_DROP_STALL_GUARD`（覆盖 `&& ready`、`ready &&`、`|| ready` 与独立 `if (ready)` 四种反压门控写法）；`MUT_BOUNDARY_OP`（`if`/`assign`/三目/`for`/`while` 条件及过程块阻塞赋值 `=` 右侧表达式中的 `>`/`>=`/`<`/`<=`/`==`/`!=` 翻转，严格排除非阻塞赋值 `<=`）；`MUT_LOGIC_OP`（`&&`/`||` 互换）；`MUT_CONST_FLIP`（`1'b0`/`1'b1` 翻转，跳过 `case` 标签常量）。自动跳过 `` `ifndef SYNTHESIS `` / `translate_off` 与 `generate` 条件头，并区分编译失败（`COMPILE_ERROR`，不计入杀伤分子）与真实仿真杀伤（`KILLED`）。
- **扩展手工/定向验证检查点**：位宽/拼接/状态跳转/算术移位/使能极性等高阶变异不在当前 `fpga_wb.py mutate` 自动算子内，须在验证规划中作为扩展手工或定向验证检查点逐项补充（如手工构造位宽阈值 ±1、拼接顺序交换、状态跳转/默认分支篡改、复位极性翻转用例）。
- **硬门禁重点**：删除复位（复位分支整体删除或改无效）与删除反压门控（`ready`/停顿载荷冻结条件删除）两类关键变异点必须达到 **100% 杀伤**；核心模块整体目标杀伤率 **>= 85%**（理想 **>= 90%**）。
- **结果处置**：存活变异体必须补对应定向用例或断言（优先补 L3 业务语义与 L2 事务边界），不得通过放宽向量比对标度或增加 `WAIVE` 掩盖；变异记录仅作为验证质量证据，不替代正常回归与覆盖率门禁。

## 4. QuestaSim 2024.1 可诊断仿真约定

### 4.1 `modelsim.ini` 只读引用铁律

- 严禁修改或复制软件安装目录的 `modelsim.ini`（禁止 `vmap -c` / `file copy`）。
- 必须在 `../build/<module>/verif/<top>/modelsim.ini` 新建增量配置，以 `others = <QuestaSim>/modelsim.ini` 只读引用软件库；额外映射库仅新增于该增量文件。
- 全部 `vlog`/`vsim` 命令显式传 `-modelsimini`，避免落到默认安装配置。

### 4.2 语法与编码红线

- 验证源码严禁含 UTF-8 BOM（PowerShell 5.1 禁止用 `Set-Content -Encoding utf8` 生成验证源码）；统一 UTF-8 无 BOM、LF。
- 严禁在 DUT 采样同一 `posedge` 上用阻塞赋值 `=` 驱动输入（防 delta-cycle 竞争，改用 `negedge`、非阻塞 `<=` 或 clocking block）。
- 覆盖率代码禁止 `bins x = default`、自动 `cross` 与 SV 关键字作 bin 名（如 `small`/`medium`/`large`）；`covergroup` 必须带 `SOF`/握手有效观察窗。
- `run.do` 必须包含 `onerror {quit -f -code 1}`、SVA 断言失败计数清零校验（`assertion count -fails -r /` 非 0 退出）与 `examine test_passed == 1` 核查；每个 TB 须内置防挂死超时看门狗（超时直接 `$fatal(1, ...)`）；`run_all.ps1` 同步审计进程退出码与 transcript 零 `Error`。
- **X 态传播与脏数据热复位闭环**：因无复位纯数据流水在复位后为未知态 `X`，而 SV `if (cond)` 在 `cond === 1'bx` 时静默走 `else` 易掩盖缺陷；主功能 TB 必须在控制/握手输出挂接 `!$isunknown(...)` 断言，先灌非零随机脏数据再注入中途软复位，验证首拍脏数据不经 `valid` 外泄，关键控制模块按需启用 QuestaSim `-xprop` 核验。
- **多时钟频偏与非同相相位角**：异步双时钟 CDC 仿真严禁使用同频或整数倍同相时钟（会掩盖亚稳态/格雷码偏斜与握手竞态）；必须覆盖三类频偏角——快→慢、慢→快（互质/非整倍周期如 `10.0 ns` vs `7.31 ns`）及**近等频微漂移**（如 `5.000 ns` vs `5.037 ns`），叠加随机初始相位角与单侧热复位；手写同步器建议在仿真模型中注入 0/1 拍随机采样抖动以检验协议容忍度。
- **AMD XPM 与 `glbl.v` 100 ns GSR 铁律**：
  - 凡仿真含 AMD XPM 宏（`xpm_cdc_*`、`xpm_fifo_*`、`xpm_memory_*`）的模块，仿真参数必须开启 **`SIM_ASSERT_CHK = 1`**，激活官方内置协议/CDC 违例实时断言检查。
  - 仿真任何 Vivado UNISIM/XPM 原语时，必须联合编译 Vivado 安装目录下的 `glbl.v` 并在 `vsim` 命令行同时加载顶层（`vsim ... work.tb_<mod> work.glbl`），且激励序列须等待前 **100 ns** 全局 GSR 释放后再撤复位发包，否则前 100 ns 原语输出锁死。

### 4.3 UCDB 覆盖率采集与汇总

- 编译使用 `vlog -cover sbceft`（仅采集 DUT 作用域），多用例用 `vcover merge` 合并（Windows 禁用不支持的 `vcover parallelmerge -genlist`）。
- 汇总命令统一使用：
  `vcover report -summary -code sbceft -cvg -assert -directive -output "<out>" "<ucdb>"`。
- **QuestaSim 2024.1 不支持 `-totals`**（触发 `vcover-4003` 非法选项），且已弃用 `coverage report -file`（触发 `vsim-19053` 告警）；必须使用 `-summary` 与 `-output`。
- 覆盖率报告交由 `fpga_wb.py doc update-verif <module> --cov-report ... --profile <画像> --strict-cov` 判定，严禁手抄或编造覆盖率数字；确实不可达的防御分支须走 Git 管控的 `verif/cov_exclude.do` 显式排除并注明理由，严禁靠调低 `cov_waivers.json` 阈值凑数。

### 4.4 失败切片与结构化事件时间

- 随机回归固定 `-sv_seed` 并在首错时打印首错时刻、事务序号与期望/实测差异，禁止只打印“FAILED”。
- 失败排障使用 `fpga_wb.py wave-slice <sim.wlf|sim.vcd> --fail-time <T> --clk-period <P> [--signals <csv>] [--max-signals 12] [--max-tokens 400] [--work-dir ../build/<module>/verif] [-o slice.json]` 自动抽取失败前后局部窗口并输出结构化事件时间 JSON。省略 `--pre`/`--post` 且 `--clk-period > 0` 时默认取 `pre = 15 * P`、`post = 5 * P`；未给 `--clk-period` 时默认 `pre=150`、`post=50`；省略 `--fail-time` 时取波形最后一个时间戳。`--max-tokens` 最小预算为 60 tokens，`--pre`/`--post` 必须非负，窗口起点钳位到 0。
- `.wlf` 输入时工具按 `--questa-bin` → `QUESTA_HOME/win64` → `PATH` → `C:\questasim64_2024.1\win64` 自动探测 `wlfman.exe` 与 `wlf2vcd.exe`（`--questa-bin` 可为目录或可执行文件，传入单个 `.exe` 时只匹配同名工具，其它工具回退到其父目录查找）。省略 `--fail-time` 时优先调用 `wlfman info` 毫秒级获取末尾时间戳（避免整份大 WLF 转 VCD 爆盘）；在 `--work-dir` 固定槽位覆写 `window.wlf` / `window.vcd` 后调用 `wlfman filter` 与 `wlf2vcd`，并保留 `$dumpvars` 中 `window_start` 之前的稳态初值；未传 `--signals` 且未加 `--include-clk` 时默认过滤纯周期时钟信号，把 Token 预算留给故障/状态/握手/数据信号。省略 `--work-dir` 时，若输入 `.wlf` 位于 `build/` 路径内则使用 `<wlf_parent>/wave_slice_<pid>`，否则使用系统临时目录 `fpga_wb_wave_slice/run_<pid>`。
- 输出 JSON 含 `tool`、`source`、`timescale`、`fail_time`、`window`、`signals`、`initial_state`、`events`、`truncated`、`estimated_tokens`；WLF 以原始 `.wlf` 路径作为 `source` 参与 Token 预算裁剪，`estimated_tokens` 与实际输出严格一致。超出 `--max-tokens` 硬预算时先按硬件调试优先级（误差/超时 > 状态 > 握手 > 复位 > 其余 > 时钟）裁剪低优信号，再按距离 `fail_time` 从远到近裁剪事件并置 `truncated: true`，始终保证 JSON 完整合法。
- 按假设抽取局部窗口并把波形整理为结构化事件时间 JSON，可显著降低无效 Token 消耗并提高时序推理定位准确率；严禁把整段全周期 VCD 直接灌入诊断流程。
- 长回归日志按用例汇总首错与末尾摘要，保留失败切片文件路径，便于复核与回归对比。

## 5. Post-Synth Funcsim 与轻量 SymbiYosys 形式验证指引

### 5.1 综合后功能网表回归（Post-Synth Funcsim SOP）

对核心高频数据通路、复杂 CDC/XPM 封装或含多比特运算优化的关键模块，在 RTL 前仿全绿后、上板前建议补跑一次综合后功能网表回归，用于拦截综合器优化引入的仿综分歧（如被意外裁掉的逻辑、未初始化初值、组合环或 `unique case` 语义漂移）：

1. 在 Vivado OOC 综合后基于 `build/<mod>/synth/<mod>.dcp` 导出功能网表：
   `write_verilog -mode funcsim -force build/<mod>/verif/<mod>_funcsim.v`
2. 复用同一份黑盒 `verif/tb_<mod>.sv`（严禁改期望金标），联合编译 Vivado `unisims_ver`、`glbl.v` 与 `<mod>_funcsim.v`，等待前 100 ns GSR 释放后跑完主回归与恶意反压用例。
3. 网表仿真产物全部落入 `build/<mod>/verif/funcsim/`，不污染受控源码目录；结果摘要记入 `verif/verif.md` 第 4 节。

### 5.2 轻量 SymbiYosys（`sby`）形式验证（适合 50–150 行核心控制原语）

当本机已安装 OSS CAD Suite（如 `C:\DevSoft\OssCadSuite` 含 `sby` + `yosys` + `z3`/`bitwuzla`）时，针对状态空间小但边界极其致命的核心原语（**Skid Buffer 零丢包/零重复、仲裁器无饥饿、异步 FIFO 格雷码指针不溢出、4 相 CDC 握手不死锁**），用 20–40 行 `` `ifdef FORMAL `` 断言跑 `sby` 有界模型检验（BMC）或 k-归纳证明（Prove），几秒内可穷举任意背压序列：

```ini
[options]
mode bmc
depth 40

[engines]
smtbmc z3

[script]
read -formal -sv rtl/<mod>.sv
prep -top <mod>

[files]
rtl/<mod>.sv
```

- 适用边界：仅用于单模块窄状态控制原语（不拿来直接塞大位宽 DSP/DDR 子系统）；`sby` 临时工作目录统一指向 `../build/<mod>/verif/formal/`，严禁落盘到源码目录触发 D1 告警。
- 形式断言必须写在 `` `ifdef FORMAL ... `endif `` 内（可放在模块尾部或独立绑定文件），配合 `assume` 约束合法复位与协议输入，以 `assert` 证明不变量并用 `cover` 确认关键场景可达防空洞假设。

### 5.3 轻量化 SV 双 TB 与 IEEE 1800.2 UVM 的选用边界

- **默认一律采用轻量化 SV 双 TB**：普通单模块与常规子系统（≤ 3 套总线接口）坚持 `tb_<mod>.sv` + `tb_<mod>_cov.sv` + Python 独立金标 + SVA/BFM 资产；启动快、零重型类库样板税，AI 编写与排障效率最高。
- **仅在 SoC 级多主互联 / 复杂 RAL 场景切入 UVM 1800.2-2020**：当系统包含大量多主交叉互联、需跨团队复用 VIP 或需要 UVM RAL 自动跑 `uvm_reg_bit_bash_seq` / `uvm_reg_hw_reset_seq` 时再引入 UVM；优先复用 QuestaSim 2024.1 预编译 UVM 库，若自编 Accellera `uvm-core-2020.3.1`，注意其 `apply_config_settings` 默认仅搜 `` `uvm_field_* `` 的 LRM 偏差（严格兼容需 `+define+UVM_COMPONENT_CONFIG_MODE_DEFAULT=CONFIG_STRICT`），大规模寄存器模型查询可加 `+UVM_ENABLE_REG_LOOKUP_CACHE`。
