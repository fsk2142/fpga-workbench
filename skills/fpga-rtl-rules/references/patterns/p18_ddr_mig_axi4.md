# P18 DDR4 MIG 与 AXI4 集成：校准门控、非对齐窄突发 WSTRB 与多 Outstanding 边界

> profiles: MEM_FIFO, BUS_PROTO | 触发：DDR4 MIG 用户接口集成、校准前请求封锁、非对齐/窄突发字节车道移位与多 Outstanding 响应重排

## 1. 适用与前置条件

| 机制 | 确定性硬件语义 | 典型错法与事故机理 |
| --- | --- | --- |
| **校准完成门控** | MIG `init_calib_complete` 同 `ui_clk` 域可直接寄存门控；跨时钟域必须先经 2 级 `(* ASYNC_REG = "TRUE" *)` 同步（V27/M19b） | 校准未完成即发 `awvalid/arvalid`，导致总线挂死、读写全错甚至 MIG 状态机异常 |
| **上游反压封锁** | 校准完成前同步封锁全部 `awvalid`/`arvalid` 与上游 `s_ready`，禁止提前握手吞包 | 只封锁主通道不封锁 `s_ready`，上游提前丢包或残留有效拍 |
| **非对齐起始地址** | `awaddr[2:0]` 作为 64-bit 总线 3-bit 字节车道偏移，用 3 级常量移位桶形网络替代宽动态移位（M17b） | 直接 `wdata << {addr[2:0], 3'b000}` 触发 64-bit 动态移位告警并浪费 LUT |
| **窄突发 WSTRB** | 上游已完成跨 64-bit 边界拆分；仅首拍按车道偏移移位并乘 active-high 前导/收尾允许掩码，后续对齐拍不重复移位 | WSTRB 未随首拍移位、后续拍重复移位或掩码极性混用，越界写坏相邻 DDR 单元 |
| **独立读写在途门控** | AXI4 读写通道完全独立，分别维护 `aw_os_cnt` 与 `ar_os_cnt`，按各自 `AW_OS_MAX`/`AR_OS_MAX` 满额运行无互锁；读通道须对整突发每一拍 `RRESP` 逐拍粘滞合并（严禁只查 `RLAST` 拍） | 读写混用一个 `os_cnt` 互相阻塞且硬扣 `-2` 跑不满带宽；只查末拍 `RRESP` 漏报中途 `SLVERR` |
| **跨 ID 读回重排** | 严禁用 `i_r_id` 组合索引 `slot_valid` 驱动 `m_axi_rready`（防 `rvalid=0` 时 X 态污染与高频长组合回环）；多拍突发（`ARLEN>0`）须按 `rid` 建 FIFO 或预留整突发信用，由**寄存的全局/信用空闲标志**驱动 `m_axi_rready` | 组合 `rready = !slot_valid[i_r_id]` 导致 X 态传播、300+ MHz 跨互连违例，且单拍槽位在突发读下直接失效 |

- 协议前提：本卡面向 MIG 用户接口 AXI4 从机侧的上游主控逻辑，禁止修改 MIG 内部协议接法；默认单 `ui_clk` 域，上游已按 64-bit 边界拆分突发。
- 复位策略：校准门控、车道偏移锁存、Outstanding 计数与重排有效位全部同步低有效复位；`calib_gate` 复位为 0 保证上电零请求。
- 不适用：AXI4-Lite 单拍 CSR 访问或小于 8 字节总线宽度的简单外设。

## 2. 最小骨架（片段）

> 注意：以下为可综合模块体核心片段，不可直接落盘；须先执行 `fpga_wb.py new --kind module --subsystem <subsys> --name <mod> --clock i_clk=<T_ns> --template axis` 生成标准十节骨架，迁入时按 `V9` 严格隔离带复位控制寄存器与无复位数据载荷。

```systemverilog
// ==================== P18-A：MIG init_calib_complete 门控（跨域 2FF ASYNC_REG 后寄存） ====================
(* ASYNC_REG = "TRUE" *) logic calib_meta, calib_sync;
logic calib_gate;
// CDC: 校准完成信号若来自非 ui_clk 域先 2 级同步并禁止被综合复制与组合前级（V27/M19b/M19c）
always_ff @( posedge i_clk ) begin
    if ( !i_rst_n ) begin calib_meta <= 1'b0; calib_sync <= 1'b0; calib_gate <= 1'b0; end
    else            begin calib_meta <= i_calib_complete; calib_sync <= calib_meta; calib_gate <= calib_sync; end
end
assign m_axi_awvalid = i_awvalid_src && calib_gate;
assign m_axi_arvalid = i_arvalid_src && calib_gate;
assign o_s_ready     = i_rst_n && i_s_ready_src && calib_gate;
// ==================== P18-B：非对齐起始地址与窄突发字节车道移位（64-bit / STRB_W=8） ====================
localparam int unsigned STRB_W = 8, LANE_W = 3;
logic [LANE_W-1:0] lane_off;
logic is_first_beat;
logic [63:0] wdata_s0, wdata_s1, wdata_shifted;
logic [STRB_W-1:0] wstrb_s0, wstrb_s1, wstrb_shifted;
// PIPE: 起始地址低 3 位锁存为字节车道偏移，首拍标志在首个 W 握手后清零
always_ff @( posedge i_clk ) begin
    if ( !i_rst_n ) begin lane_off <= '0; is_first_beat <= 1'b0; end
    else begin
        if ( i_req_load ) begin lane_off <= i_awaddr[2:0]; is_first_beat <= 1'b1; end
        else if ( i_w_fire && is_first_beat ) begin is_first_beat <= 1'b0; end
    end
end
// 3 级常量移位桶形网络：首拍按 lane_off 移位，后续对齐拍不重复移位（规避 M17b）
assign wdata_s0      = ( is_first_beat && lane_off[2] ) ? (i_wdata_aligned << 32) : i_wdata_aligned;
assign wdata_s1      = ( is_first_beat && lane_off[1] ) ? (wdata_s0 << 16)        : wdata_s0;
assign wdata_shifted = ( is_first_beat && lane_off[0] ) ? (wdata_s1 << 8)         : wdata_s1;
assign m_axi_wdata   = wdata_shifted;
// WSTRB 仅首拍随车道移位；i_wstrb_lead_en/i_wstrb_tail_en 为 active-high 8-bit 字节允许掩码（中间拍恒为 8'hFF，首/末拍仅屏蔽无效字节）
assign wstrb_s0      = ( is_first_beat && lane_off[2] ) ? {i_wstrb_aligned[3:0], 4'b0000} : i_wstrb_aligned;
assign wstrb_s1      = ( is_first_beat && lane_off[1] ) ? {wstrb_s0[5:0], 2'b00}         : wstrb_s0;
assign wstrb_shifted = ( is_first_beat && lane_off[0] ) ? {wstrb_s1[6:0], 1'b0}         : wstrb_s1;
assign m_axi_wstrb   = wstrb_shifted & i_wstrb_lead_en & i_wstrb_tail_en;
// ==================== P18-C：读写独立 Outstanding 门控、逐拍 RRESP 粘滞与寄存 rready 读重排 ====================
localparam int unsigned CNT_W = 4;
localparam int unsigned AW_OS_MAX_I = 8;
localparam int unsigned AR_OS_MAX_I = 8;
localparam logic [CNT_W-1:0] AW_OS_MAX = CNT_W'(AW_OS_MAX_I);
localparam logic [CNT_W-1:0] AR_OS_MAX = CNT_W'(AR_OS_MAX_I);
logic [CNT_W-1:0] aw_os_cnt;
logic [CNT_W-1:0] ar_os_cnt;
logic             rresp_err_sticky;
// CTRL: 写通道与读通道在途计数彻底解耦，满额运行无读写互锁；逐拍粘滞合并 RRESP 非 OKAY 响应
always_ff @( posedge i_clk ) begin
    if ( !i_rst_n ) begin
        aw_os_cnt        <= '0;
        ar_os_cnt        <= '0;
        rresp_err_sticky <= 1'b0;
    end else begin
        if ( i_aw_fire && (!i_b_fire) ) begin
            aw_os_cnt <= aw_os_cnt + CNT_W'(1'b1);
        end else if ( (!i_aw_fire) && i_b_fire ) begin
            aw_os_cnt <= aw_os_cnt - CNT_W'(1'b1);
        end
        if ( i_ar_fire && (!i_r_last_fire) ) begin
            ar_os_cnt <= ar_os_cnt + CNT_W'(1'b1);
        end else if ( (!i_ar_fire) && i_r_last_fire ) begin
            ar_os_cnt <= ar_os_cnt - CNT_W'(1'b1);
        end
        if ( i_r_fire && (i_rresp_mig != 2'b00) ) begin
            rresp_err_sticky <= 1'b1;
        end else if ( i_err_clr ) begin
            rresp_err_sticky <= 1'b0;
        end
    end
end
assign o_aw_allow = (aw_os_cnt < AW_OS_MAX) && calib_gate;
assign o_ar_allow = (ar_os_cnt < AR_OS_MAX) && calib_gate;
// 跨 ID 读回重排（单拍槽位仅适用于 ARLEN==0；DDR4 多拍突发须按 rid 例化每 ID 独立 FIFO 或整突发信用池）
// 关键：m_axi_rready 仅由寄存/非 rid 索引的保守空槽标志驱动，彻底根除 i_r_id 为 X 时的污染与高频组合回环
localparam int unsigned RID_W = 2;
localparam int unsigned SLOT_NUM = (1 << RID_W);
logic [SLOT_NUM-1:0] slot_valid;
logic [63:0]         rdata_slot [0:SLOT_NUM-1];
logic                rready_all_free;
// CTRL: 当发往 MIG 的在途 rid 均预留对应空闲槽位（且禁止重复发射占用中 rid）时，寄存的 rready 可无组合回环常开
always_ff @( posedge i_clk ) begin
    if ( !i_rst_n ) begin
        slot_valid      <= '0;
        rready_all_free <= 1'b0;
    end else begin
        if ( o_rsp_valid && i_rsp_ready ) begin
            slot_valid[i_consume_rid] <= 1'b0;
        end
        if ( i_r_fire ) begin
            slot_valid[i_r_id] <= 1'b1;
        end
        rready_all_free <= calib_gate && (~(&slot_valid));
    end
end
assign m_axi_rready = rready_all_free;
// DATA: 响应落位：仅在 MIG R 拍握手时将数据写入对应 rid 槽位（无复位数据块）
always_ff @( posedge i_clk ) begin
    if ( i_r_fire ) begin
        rdata_slot[i_r_id] <= i_rdata_mig;
    end
end
// 消费端：槽位有效时输出对应 rid 的缓存数据
assign o_rsp_valid = i_rst_n && slot_valid[i_consume_rid] && calib_gate;
assign o_rsp_data  = rdata_slot[i_consume_rid];
```

- 宽总线数据移位采用 3 级常量移位桶形网络（`<< 32`/`<< 16`/`<< 8`），实测 0 `M17b`；若位宽升到 128-bit 请同步扩展为 4 级并保持移位量为常量。
- 单拍重排槽位仅适用于 `ARLEN = 0` 且发射端已按 `slot_valid[ar_id] == 0` 预留槽位的场景；常规 DDR4 多拍突发读（`ARLEN > 0`）须按 `rid` 分配独立 FIFO（或共享 BRAM 按 ID 链表/分块）并用整突发信用门控 `arvalid`，使 `m_axi_rready` 恒由寄存信用信号驱动，绝不组合依赖 `i_r_id`。

## 3. 禁区与反例

```systemverilog
// 反例：校准未完成即发请求，且 64-bit 数据用动态移位直接触发 M17b 与 WSTRB 错位
assign m_axi_awvalid = i_awvalid_src;
assign wdata_shifted = i_wdata_aligned << {i_awaddr[2:0], 3'b000};
assign m_axi_wstrb   = i_wstrb_aligned;
```

- `V9`：同事务且同复位策略的寄存器可共享 `always_ff`，严禁在同一 `always_ff` 内混写有复位控制寄存器与无复位数据载荷。
- `V27`/`M19b`/`M19c`：跨域 `init_calib_complete` 必须先经 2 级 `ASYNC_REG` 同步且禁止组合前级与综合复制。
- `M17a`/`M17b`/`M23a`：禁止 32 位 `int` 参与硬件下标与比较；64-bit 动态移位改用常量桶形网络。
- `V34`：常量用带基数定宽形式，`$clog2` 与位宽参数须保留边界守卫（V28/M28）。
- `M29a`/`M29b`：DDR 三态/双向引脚只能在顶层或 `rtl/arch/` 通过 `IOBUF` 隔离，内部模块禁止 `inout` 与 `1'bz`。

## 4. 落地与验收

1. 执行 `fpga_wb.py new --kind module --subsystem <subsys> --name <mod> --clock i_clk=<T_ns> --template axis` 生成十节骨架，迁入片段并按 `V9` 隔离带复位控制寄存器与无复位数据载荷。
2. 运行 `fpga_wb.py tidy --apply`，再执行 `core` 与 `habits` 静态门禁；语义检查确认 0 `serious` 且无 `M17b`/`M19b`/`M29a`/`M29b`。
3. 仿真覆盖校准未完成封锁、跨域同步、非对齐起始地址、窄突发末拍收尾、在途满额反压与跨 ID 乱序回包。
4. OOC 与板级实现后执行 `fpga_wb.py doc update-impl <board_prj>`，核对 DDR 时序与校准完成门控路径。
