# P09 RGMII / LVDS / SPI 源同步 IDDR/ODDR/IDELAY 与双沿 XDC

> profiles: SYS_INT | 触发：RGMII / LVDS / SPI 源同步 IDDR/ODDR/IDELAY 与双沿 XDC

## 1. 适用与前置条件

| 项 | 约束 |
| --- | --- |
| 原语隔离 | 物理层封装置于 `rtl/arch/xilinx7/` 或 `rtl/arch/ultrascale_plus/`，向核心暴露单沿同步总线 |
| 7-Series | `IDELAYE2`（32 抽头）+ `IDELAYCTRL` + `IDDR`（`DDR_CLK_EDGE("SAME_EDGE_PIPELINED")`） |
| UltraScale+ | `IDELAYE3`（512 抽头，`DELAY_FORMAT("TIME")`）+ `IDDRE1`/`ISERDESE3`（`IS_CB_INVERTED(1'b1)`） |
| US+ 动态调 Tap | `DELAY_FORMAT="TIME"` 下动态调 Tap **必须先拉低 `EN_VTC` 并等待 ≥10 拍时钟**，再发 `LOAD`/`CE` 脉冲，最后拉高 `EN_VTC`；否则与电压温度补偿冲突 |
| 多 Lane 对齐 | LVDS 相机接收须先单 Lane 眼图扫描找“连续无错窗”左右边界取中点（无窗/全窗报错），再 Bitslip 锁字边界，最后用浅 FIFO/对齐窗口做多 Lane Deskew |
| 发送侧 | `ODDR`/`ODDRE1` 生成转发时钟与双沿数据，必要时用 `CLOCK_DELAY_GROUP` 锁偏斜 |
| 低速同步 SDR | SPI 等非 DDR 引脚旁放纯打拍寄存器并标 `(* IOB = "TRUE" *)`；**`IDDR`/`IDDRE1` 已占 ILOGIC/IOB，其后继 Fabric 寄存器禁止再标 `IOB = "TRUE"`** |
| 不适用 | 纯异步复位引脚或无需双沿采样的低速并行总线 |

- 触发信号：`report_timing` 出现跨沿伪路径漏约束或 Hold 爆表、`check_timing` 报 `partial_input_delay`、`IDDR` 后误挂 `IOB` 属性、或 US+ 调 Tap 出现随机抖动。
- 关键不变量：接收/发送延迟必须成对书写 `-max`/`-min` 与 `-clock_fall -add_delay`，中心对齐 XDC 必须与真实时钟相移及 `-setup`/`-hold` 跨沿假路径严格配对（对齐 `xdc-and-qor-playbook.md` 第 2 节）。
- 复位序列：UltraScale+ `IDELAYE3` 复位释放期间保持 `EN_VTC=1`，待 `IDELAYCTRL.RDY == 1` 后按“关 `EN_VTC` → 等 ≥10 拍 → 写 Tap → 开 `EN_VTC`”三段式执行动态校准。

## 2. 最小骨架（片段）

> 注意：以下为可综合模块体核心片段，不可直接落盘；须先执行 `fpga_wb.py new --kind module --subsystem <subsys> --name <mod> --clock i_clk=<T_ns> --template register` 生成标准十节骨架，迁入时按 `V9` 严格隔离带复位控制寄存器与无复位数据载荷。

```systemverilog
// 接收侧双沿采样：IDDR 已占用 ILOGIC/IOB，后级 Fabric 寄存严禁再标 IOB="TRUE" 且须与 i_rgmii_rxc 同钟域
logic [7:0] rxd_rise_s1;
logic [3:0] rxd_ddr_rise;
logic [3:0] rxd_ddr_fall;
// PIPE: 单沿同步捕获寄存器：与 IDDR 同处 i_rgmii_rxc 时钟域，跨核心域另经异步 FIFO 桥接
always_ff @(posedge i_rgmii_rxc) begin
    if (!i_rxc_rst_n) begin
        rxd_rise_s1 <= 8'd0;
    end else begin
        rxd_rise_s1 <= {rxd_ddr_fall, rxd_ddr_rise};
    end
end
// IDDR 按位例化：SAME_EDGE_PIPELINED 消除半拍分离，Q1/Q2 分别接上下半拍
generate
    for (genvar g_i = 0; g_i < 4; g_i++) begin : g_rxd_iddr
        IDDR #(
            .DDR_CLK_EDGE("SAME_EDGE_PIPELINED"),
            .INIT_Q1(1'b0),
            .INIT_Q2(1'b0),
            .SRTYPE("ASYNC")
        ) u_rxd_ddr (
            .Q1(rxd_ddr_rise[g_i]),
            .Q2(rxd_ddr_fall[g_i]),
            .C (i_rgmii_rxc),
            .CE(1'b1),
            .D (i_rgmii_rxd[g_i]),
            .R (1'b0),
            .S (1'b0)
        );
    end
endgenerate
// 发送侧转发时钟 ODDR：同沿输出，D1/D2 固定电平生成 90 度相移转发时钟
ODDR #(
    .DDR_CLK_EDGE("SAME_EDGE"),
    .INIT(1'b0),
    .SRTYPE("ASYNC")
) u_txc_oddr (
    .Q (o_rgmii_txc),
    .C (i_clk_90),
    .CE(1'b1),
    .D1(1'b1),
    .D2(1'b0),
    .R (1'b0),
    .S (1'b0)
);
assign o_rxd_sync = rxd_rise_s1;
```

```xdc
# === RX 源同步 DDR：RGMII 125 MHz 中心对齐（T=8ns, 半周期 4ns, 捕获钟滞后 90 度即 waveform {2 6}）===
# 发射虚拟钟按数据窗口起点 {0 4} 定义，PHY 中心对齐偏斜 +/-0.5 ns，成对切除 -setup 跨沿与 -hold 同沿
create_clock -name rgmii_rx_virt -period 8.000 -waveform {0.000 4.000}
create_clock -name rgmii_rx_clk  -period 8.000 -waveform {2.000 6.000} [get_ports i_rgmii_rxc]
# 成对书写 -max/-min 与 -clock_fall -add_delay，避免 partial_input_delay
set_input_delay -clock rgmii_rx_virt -max  0.500 [get_ports {i_rgmii_rxd[*] i_rgmii_rx_ctl}]
set_input_delay -clock rgmii_rx_virt -min -0.500 [get_ports {i_rgmii_rxd[*] i_rgmii_rx_ctl}]
set_input_delay -clock rgmii_rx_virt -clock_fall -max  0.500 -add_delay [get_ports {i_rgmii_rxd[*] i_rgmii_rx_ctl}]
set_input_delay -clock rgmii_rx_virt -clock_fall -min -0.500 -add_delay [get_ports {i_rgmii_rxd[*] i_rgmii_rx_ctl}]
# 中心对齐（90 度相移）成对切除伪路径：仅保留 R->R 与 F->F 的 2 ns 建立 / 2 ns 保持窗
set_false_path -rise_from [get_clocks rgmii_rx_virt] -fall_to [get_clocks rgmii_rx_clk] -setup
set_false_path -fall_from [get_clocks rgmii_rx_virt] -rise_to [get_clocks rgmii_rx_clk] -setup
set_false_path -rise_from [get_clocks rgmii_rx_virt] -rise_to [get_clocks rgmii_rx_clk] -hold
set_false_path -fall_from [get_clocks rgmii_rx_virt] -fall_to [get_clocks rgmii_rx_clk] -hold
# === TX 源同步 DDR：0 度数据时钟与 90 度转发时钟，配 CLOCK_DELAY_GROUP 与跨沿假路径 ===
create_generated_clock -name rgmii_tx_clk_out -source [get_pins u_txc_oddr/C] -divide_by 1 [get_ports o_rgmii_txc]
set_property CLOCK_DELAY_GROUP rgmii_tx_grp [get_nets {tx_clk_0 tx_clk_90}]
set_output_delay -clock rgmii_tx_clk_out -max  1.000 [get_ports {o_rgmii_txd[*] o_rgmii_tx_ctl}]
set_output_delay -clock rgmii_tx_clk_out -min -1.000 [get_ports {o_rgmii_txd[*] o_rgmii_tx_ctl}]
set_output_delay -clock rgmii_tx_clk_out -clock_fall -max  1.000 -add_delay [get_ports {o_rgmii_txd[*] o_rgmii_tx_ctl}]
set_output_delay -clock rgmii_tx_clk_out -clock_fall -min -1.000 -add_delay [get_ports {o_rgmii_txd[*] o_rgmii_tx_ctl}]
set_false_path -rise_from [get_clocks tx_clk_0] -fall_to [get_clocks rgmii_tx_clk_out] -setup
set_false_path -fall_from [get_clocks tx_clk_0] -rise_to [get_clocks rgmii_tx_clk_out] -setup
set_false_path -rise_from [get_clocks tx_clk_0] -rise_to [get_clocks rgmii_tx_clk_out] -hold
set_false_path -fall_from [get_clocks tx_clk_0] -fall_to [get_clocks rgmii_tx_clk_out] -hold
```

- UltraScale+ 高速 LVDS 相机接收实践要点：
  1. **动态调 Tap 铁律**：`IDELAYE3(DELAY_FORMAT="TIME")` 在 `IDELAYCTRL.RDY == 1` 后，状态机必须先令 `EN_VTC <= 1'b0` 并计数等待 `>= 10` 拍，再拉高 1 拍 `LOAD`/`CE` 更新 `CNTVALUEIN`，等待 `>= 1` 拍后再恢复 `EN_VTC <= 1'b1`。
  2. **眼图中心扫描**：扫描全部有效 Tap，记录最长“连续无训练字错”区间 `[tap_l, tap_r]` 并锁定中点 `(tap_l + tap_r) >> 1`；若无有效窗或全窗有效则置位 CSR 异常标志降级告警，禁止取首个命中点。
  3. **Bitslip 与多 Lane Deskew**：单 Lane 锁住训练字只对齐串并字边界；多 Lane 之间因 PCB 长度差仍可能相差 1–2 字周期，必须用浅 FIFO 或多通道对齐窗口等全部 Lane 命中帧头/训练同步字后再统一释放读使能。
  4. **高速串行 LVDS 随路时钟与多片汇合（SBAA205）**：线速率 `> 500 Mbps` 时必须使用随路 Bit Clock 采样以抵消共模/相关时钟抖动；多片高速传感器/ADC 须各自用本片随路 Bit Clock 独立解串并做 Deskew 交替码中点扫描 + Sync 码逐通道滑窗对齐，再统一在低速 1× 公共时钟域经浅异步 FIFO 汇合。
- 源同步约束完成后必须以 `report_timing -setup` 与 `report_timing -hold` 双检发射/捕获沿是否恰好为 2 ns 中心对齐窗。

## 3. 禁区与反例

```xdc
# 反例：只写单沿 -max，缺少 -min 与 -clock_fall -add_delay，check_timing 漏检跨沿路径
set_input_delay -clock rgmii_rx_virt -max 0.5 [get_ports {i_rgmii_rxd[*]}]
set_output_delay -clock rgmii_tx_clk_out -max 1.0 [get_ports {o_rgmii_txd[*]}]
```

- `V32a`：禁止用组合逻辑门控时钟，时钟使能只走触发器 CE。
- `V9`：同事务且同复位策略的寄存器可共享 `always_ff`，严禁在同一 `always_ff` 内混写有复位控制寄存器与无复位数据载荷。
- `R16`：边沿过程用 `<=`，组合赋值用 `=`，禁止混用。
- `V30a`/`V30d`：可综合 RTL 禁止使用 `initial` 与仿真延时语句。

## 4. 落地与验收

1. 执行 `fpga_wb.py new --kind module --subsystem <subsys> --name <mod> --clock i_clk=<T_ns> --template register` 生成十节骨架，将原语封装放入对应器件架构目录。
2. 运行 `fpga_wb.py tidy --apply`，再执行 `core` 与 `habits` 静态门禁。
3. OOC 综合后运行 `fpga_wb.py doctor --json`，确认 XDC 成对双沿约束与时钟组完整。
4. 仿真覆盖上电复位、随机背压与双沿采样相位，确认 IDDR 上下半拍对齐。
