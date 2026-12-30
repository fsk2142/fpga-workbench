# P20 长流水线无反压解耦：信用流控 + 自由流动流水线 + 出口弹性 FIFO

> profiles: DATAPATH, MEM_FIFO | 触发：10–30 级高速算法/图像流水线反压解耦、消除全局 pipe_en 高扇出并保持 II=1

## 1. 适用与前置条件

| 项 | 约束 |
| --- | --- |
| 核心反模式 | 直接把下游 `m_axis_tready` 拉成全局 `pipe_en` 扇出到 10–30 级宽位宽寄存器（200+ MHz 下扇出与控制集崩时序）；每级插 Full Skid 面积翻倍 |
| 正向范式 | 核心算法流水线**无反压、无 CE、纯自由流动**（仅 `valid` 随路打拍）；出口接弹性 FWFT FIFO；入口按剩余信用提前停发 |
| FIFO 深度公式 | `FIFO_DEPTH >= 2^ceil(log2(PIPE_LAT + RDY_PIPE + 4))`，保证在途全部拍在下游突然停顿时 100% 安全落袋不溢出 |
| 信用守恒不变量 | 初始 `credit_cnt = FIFO_DEPTH`；入口握手减 1、出口 FIFO 弹出加 1、同拍不变；`credit_cnt > 0` 即保证出口 FIFO 必然有空位接收 `PIPE_LAT` 拍后到达的数据 |
| 功耗与复位 | 核心流水数据级无复位且不接反压 CE；仅随路 `valid` 链与信用计数器同步低有效复位 |
| 不适用 | 1–3 级短流水（直接用 P02 Skid Buffer 即可）或反压极其稀疏的低频控制通路 |

- 触发信号：多级 DSP/图像处理流水线因全局 `pipe_en` 扇出 > 200 导致 WNS < 0，或控制集超标。
- 关键不变量：任何时刻 `in_flight_beats + fifo_used + credit_cnt == FIFO_DEPTH`；入口只在 `credit_cnt != 0` 时拉高 `s_axis_tready`，因此核心流水出口写入弹性 FIFO 永远不会满溢（无需向核心流水反压）。
- 吞吐目标：稳态全速 `II = 1` 零气泡，背压停顿/恢复零丢拍、零重复。

## 2. 最小骨架（片段）

> 注意：以下为可综合模块体核心片段，不可直接落盘；须先执行 `fpga_wb.py new --kind module --subsystem <subsys> --name <mod> --clock i_clk=<T_ns> --template axis` 生成标准十节骨架，迁入时按 `V9` 严格隔离带复位控制寄存器与无复位数据载荷。

```systemverilog
// CFG: 信用流控与出口弹性 FIFO 深度参数（深度必须为 2 的幂且 >= PIPE_LAT + 4）
localparam int unsigned PIPE_LAT   = 12;
localparam int unsigned FIFO_DEPTH = 32;
localparam int unsigned CRED_W     = $clog2(FIFO_DEPTH + 1);
localparam int unsigned PTR_W      = $clog2(FIFO_DEPTH);
localparam logic [CRED_W-1:0] CRED_INIT = CRED_W'(FIFO_DEPTH);
logic [CRED_W-1:0] credit_cnt;
logic              s_fire;
logic              m_fire;
logic [PIPE_LAT-1:0] pipe_vld;
logic [DATA_W-1:0]   pipe_data [0:PIPE_LAT-1];
(* ram_style = "distributed" *) logic [DATA_W-1:0] efifo_mem [0:FIFO_DEPTH-1];
logic [PTR_W-1:0]    efifo_wptr;
logic [PTR_W-1:0]    efifo_rptr;
logic [CRED_W-1:0]   efifo_cnt;
logic                efifo_wr;
// 入口基于剩余信用门控反压（受 i_rst_n 门控满足 M25），严禁把下游 i_m_tready 直接扇出进核心流水
assign o_s_tready = i_rst_n && (credit_cnt != '0);
assign s_fire     = i_s_tvalid && o_s_tready;
assign efifo_wr   = pipe_vld[PIPE_LAT-1];
assign o_m_tvalid = (efifo_cnt != '0);
assign m_fire     = o_m_tvalid && i_m_tready;
// CTRL: 信用计数器与弹性 FIFO 指针（同复位策略集中更新，满足 V9）
always_ff @(posedge i_clk) begin
    if (!i_rst_n) begin
        credit_cnt <= CRED_INIT;
        pipe_vld   <= '0;
        efifo_wptr <= '0;
        efifo_rptr <= '0;
        efifo_cnt  <= '0;
    end else begin
        // 入口发出一拍消耗 1 信用，出口交出下游归还 1 信用
        if (s_fire && !m_fire) begin
            credit_cnt <= credit_cnt - CRED_W'(1'b1);
        end else if (!s_fire && m_fire) begin
            credit_cnt <= credit_cnt + CRED_W'(1'b1);
        end
        // 自由流动有效链：不接任何反压 CE，彻底消灭高扇出使能网
        pipe_vld <= {pipe_vld[PIPE_LAT-2:0], s_fire};
        if (efifo_wr) begin
            efifo_wptr <= efifo_wptr + PTR_W'(1'b1);
        end
        if (m_fire) begin
            efifo_rptr <= efifo_rptr + PTR_W'(1'b1);
        end
        if (efifo_wr && !m_fire) begin
            efifo_cnt <= efifo_cnt + CRED_W'(1'b1);
        end else if (!efifo_wr && m_fire) begin
            efifo_cnt <= efifo_cnt - CRED_W'(1'b1);
        end
    end
end
// DATA: 自由流动核心数据流水（无复位、无全局反压 CE，示例为纯打拍，实战替换为逐级算法运算）
always_ff @(posedge i_clk) begin
    pipe_data[0] <= i_s_tdata;
    for (int unsigned st = 1; st < PIPE_LAT; st++) begin
        pipe_data[st] <= pipe_data[st - 1];
    end
end
// MEM: 出口弹性 FIFO（深度 <= 64 用分布式 LUTRAM 或 XPM FWFT FIFO，严禁复位存储阵列防 M07）
always_ff @(posedge i_clk) begin
    if (efifo_wr) begin
        efifo_mem[efifo_wptr] <= pipe_data[PIPE_LAT-1];
    end
end
assign o_m_tdata = efifo_mem[efifo_rptr];
```

- 实战中当出口弹性 FIFO 深度 `>= 64` 或需要更高出口时序时，直接用 `xpm_fifo_sync`（`READ_MODE("fwft")`）或加 1 级输出寄存器替代分布式数组，避免异步读触发 `M26`。
- 若入口 `o_s_tready` 需寄存输出以冲刺 300+ MHz，改为提前 1 拍判断 `credit_cnt > 1` 寄存 `s_ready_out`，并把 `FIFO_DEPTH` 裕量加 1。

## 3. 禁区与反例

```systemverilog
// 反例：把下游 m_tready 直接作为 20 级宽数据流水的全局使能，造成高扇出与控制集崩盘
assign pipe_en = !out_vld || i_m_tready;
always_ff @(posedge i_clk) begin
    if (pipe_en) begin
        stage19_data <= stage18_data;
    end
end
```

- `V9`：控制位与信用计数统一带复位，核心算法流水与弹性存储阵列严禁复位。
- `M07`/`M26`：严禁复位存储阵列；大容量弹性 FIFO 使用同步读 BRAM/XPM FWFT FIFO。
- `M11`/`M25`：`o_m_tvalid` 仅由弹性 FIFO 计数驱动（绝不组合依赖 `i_m_tready`），`o_s_tready` 受 `i_rst_n` 门控。

## 4. 落地与验收

1. 执行 `fpga_wb.py new --kind module --subsystem <subsys> --name <mod> --clock i_clk=<T_ns> --template axis` 生成十节骨架，迁入本片段并替换核心算法流水级。
2. 运行 `fpga_wb.py gate --fix` 与 `fpga_wb.py est-timing` 检查逻辑级数与静态门禁。
3. 仿真覆盖全速、90% 随机背压、长时间下游停顿后恢复以及运行中途热复位，验证信用守恒且 0 丢拍/0 重复。
4. OOC 综合后复核 `high_fanout.rpt` 与 `control_sets.rpt`，确认核心流水无全局反压 CE 扇出。
