# P13 AXI4-Lite CSR 寄存器堆、W1C 硬件优先、Shadow 提交与原子快照

> profiles: BUS_PROTO, CTRL_FSM | 触发：AXI4-Lite 寄存器堆、W1C 硬件优先冲突、W1P 脉冲、Shadow 提交与 64-bit 原子快照

## 1. 适用与前置条件

| 机制 | 确定性硬件语义 | 典型错法与事故机理 |
| --- | --- | --- |
| **W1C 硬件优先** | `irq_stat <= (irq_stat & ~w1c_clr_mask) \| i_hw_evt_set`，同拍冲突硬件置位严格胜出 | 软件清零覆盖同拍硬件事件，中断永久丢失 |
| **W1P 单拍自清** | 写 1 仅拉高 1 拍内部触发脉冲，次拍自动回 0，读回恒 0 | 忘记次拍清零演变为电平锁存，硬件被重复触发 |
| **Shadow 原子提交** | 控制域写 `shadow_cfg`，写 CTRL 置 `shadow_dirty`，帧首 `i_frame_sof` 单拍切换 `active_cfg` | 运行中途覆盖多寄存器参数，同一帧出现半新半旧配置 |
| **64-bit 原子快照** | 读低字同拍将高字锁入 `cnt64_hi_snap`，随后读高字返回快照 | 分两次直读活计数器，在 32 位进位沿读出撕裂值 |
| **未映射地址响应** | 参数 `UNMAPPED_SLVERR=1` 返回 `SLVERR`，`=0` 返回 `OKAY` 且读回 `0`（DECERR 仅归互连默认从机） | 漏回 `BVALID/RVALID` 导致总线永久挂死，或从机越权返回 DECERR |
| **饱和统计计数** | 到达全 1 上限即锁定不再回绕（`cnt64 != '1`） | 位数溢出回绕归零，长期运行累积故障被掩盖 |

- 协议前提：AMBA AXI4-Lite 从机高频场景（≥200 MHz）推荐用 1-bit `aw_seen`/`w_seen` 分别锁存 AW 与 W（避免 `awready/wready` 组合依赖 `awvalid && wvalid` 拉长跨互连路径；低频简单从机允许同拍合收）；`BVALID/RVALID` 严禁组合依赖 `BREADY/RREADY`。地址译码统一采用局部字偏移 `s_axil_awaddr[LOCAL_AW-1:2]`，避免挂接 SmartConnect/Interconnect 后因高位基址或低 2 位非零失配。
- 跨异步域提交：本卡仅覆盖同域 Shadow 切换；跨时钟域原子提交直接衔接 P10 的 4 相握手/XPM CDC，禁止裸跨域采样多比特配置；全部控制/状态寄存器同步低有效复位。

## 2. 最小骨架（片段）

> 注意：以下为可综合模块体核心片段，不可直接落盘；须先执行 `fpga_wb.py new --kind module --subsystem <subsys> --name <mod> --clock i_clk=<T_ns> --template register` 生成标准十节骨架，迁入时按 `V9` 严格隔离带复位控制寄存器与无复位数据载荷。

```systemverilog
// 落盘前先执行 fpga_wb.py new --kind module --subsystem <subsys> --name <mod> --clock i_clk=<T_ns> --template register 生成标准十节骨架，再迁入本单驱动核心片段
// 参数说明：UNMAPPED_SLVERR=1 未映射地址返回 SLVERR，=0 返回 OKAY 且读回 0
// 地址译码仅匹配局部字偏移 [LOCAL_AW-1:2]，避免高位基址或低 2 位非零访问失配
localparam int unsigned WORD_AW = LOCAL_AW - 2;
localparam logic [WORD_AW-1:0] WORD_CTRL = WORD_AW'('h0), WORD_STAT = WORD_AW'('h1);
localparam logic [WORD_AW-1:0] WORD_CFG  = WORD_AW'('h2), WORD_CNT_LO = WORD_AW'('h4), WORD_CNT_HI = WORD_AW'('h5);
logic aw_seen, w_seen;
logic [WORD_AW-1:0] aw_word_lat, wr_word, rd_word;
logic [31:0] w_data_lat, wr_data;
logic [3:0]  w_strb_lat, wr_strb;
// AW/W 解耦收口：分别锁存先到通道，ready 不组合依赖对方 valid（低频简单从机可退化为同拍合收）
assign s_axil_awready = i_rst_n && (!aw_seen) && (!bvalid_out);
assign s_axil_wready  = i_rst_n && (!w_seen) && (!bvalid_out);
assign s_axil_arready = i_rst_n && (!rvalid_out);
assign aw_fire        = s_axil_awvalid && s_axil_awready;
assign w_fire         = s_axil_wvalid && s_axil_wready;
assign wr_fire        = (aw_seen || aw_fire) && (w_seen || w_fire) && (!bvalid_out);
assign rd_fire        = s_axil_arvalid && s_axil_arready;
assign wr_word        = aw_seen ? aw_word_lat : s_axil_awaddr[LOCAL_AW-1:2];
assign wr_data        = w_seen  ? w_data_lat  : s_axil_wdata;
assign wr_strb        = w_seen  ? w_strb_lat  : s_axil_wstrb;
assign rd_word        = s_axil_araddr[LOCAL_AW-1:2];
// CTRL: AW/W 先到标志、W1C 硬件优先、W1P 自清、Shadow 提交、64 位快照与响应通道（同复位策略共享）
always_ff @( posedge i_clk ) begin
    if ( !i_rst_n ) begin
        aw_seen <= 1'b0; w_seen <= 1'b0; irq_stat <= 32'h0; start_pulse <= 1'b0;
        shadow_cfg <= 32'h0; shadow_dirty <= 1'b0; active_cfg <= 32'h0;
        cnt64 <= 64'h0; cnt64_hi_snap <= 32'h0;
        bvalid_out <= 1'b0; bresp_out <= 2'b00; rvalid_out <= 1'b0; rresp_out <= 2'b00; rdata_out <= 32'h0;
    end else begin
        if ( wr_fire ) begin aw_seen <= 1'b0; w_seen <= 1'b0; end
        else begin
            if ( aw_fire ) begin aw_seen <= 1'b1; end
            if ( w_fire  ) begin w_seen  <= 1'b1; end
        end
        irq_stat    <= (irq_stat & (~w1c_clr_mask)) | i_hw_evt_set;
        start_pulse <= wr_fire && (wr_word == WORD_CTRL) && wr_strb[0] && wr_data[0];
        if ( wr_fire && (wr_word == WORD_CFG) ) begin
            shadow_cfg <= (shadow_cfg & (~wr_bit_mask)) | (wr_data & wr_bit_mask);
        end
        if ( wr_fire && (wr_word == WORD_CTRL) && wr_strb[0] && wr_data[1] ) begin shadow_dirty <= 1'b1; end
        else if ( i_frame_sof && shadow_dirty ) begin shadow_dirty <= 1'b0; end
        if ( i_frame_sof && shadow_dirty ) begin active_cfg <= shadow_cfg; end
        if ( i_evt_inc && (cnt64 != 64'hFFFF_FFFF_FFFF_FFFF) ) begin cnt64 <= cnt64 + 64'd1; end
        if ( rd_fire && (rd_word == WORD_CNT_LO) ) begin cnt64_hi_snap <= cnt64[63:32]; end
        if ( wr_fire ) begin
            bvalid_out <= 1'b1;
            bresp_out  <= ((!wr_addr_hit) && UNMAPPED_SLVERR) ? 2'b10 : 2'b00;
        end else if ( bvalid_out && s_axil_bready ) begin bvalid_out <= 1'b0; end
        if ( rd_fire ) begin
            rvalid_out <= 1'b1;
            rresp_out  <= ((!rd_addr_hit) && UNMAPPED_SLVERR) ? 2'b10 : 2'b00;
            case (rd_word)
                WORD_CTRL   : begin rdata_out <= {30'h0, shadow_dirty, 1'b0}; end
                WORD_STAT   : begin rdata_out <= irq_stat;                    end
                WORD_CFG    : begin rdata_out <= shadow_cfg;                  end
                WORD_CNT_LO : begin rdata_out <= cnt64[31:0];                 end
                WORD_CNT_HI : begin rdata_out <= cnt64_hi_snap;               end
                default     : begin rdata_out <= 32'h0;                       end
            endcase
        end else if ( rvalid_out && s_axil_rready ) begin rvalid_out <= 1'b0; end
    end
end
// DATA: 锁存先到的局部字偏移与写数据/字节选通（无复位数据块，满足 V9）
always_ff @( posedge i_clk ) begin
    if ( aw_fire ) begin aw_word_lat <= s_axil_awaddr[LOCAL_AW-1:2]; end
    if ( w_fire  ) begin w_data_lat <= s_axil_wdata; w_strb_lat <= s_axil_wstrb; end
end
// 命中译码与字节掩码：纯连续赋值单驱动，未映射偏移由响应逻辑统一处理（V9/M22）
assign wr_addr_hit  = (wr_word == WORD_CTRL) || (wr_word == WORD_STAT) || (wr_word == WORD_CFG);
assign rd_addr_hit  = (rd_word == WORD_CTRL) || (rd_word == WORD_STAT) || (rd_word == WORD_CFG)
                   || (rd_word == WORD_CNT_LO) || (rd_word == WORD_CNT_HI);
assign wr_bit_mask  = {{8{wr_strb[3]}}, {8{wr_strb[2]}}, {8{wr_strb[1]}}, {8{wr_strb[0]}}};
assign w1c_clr_mask = (wr_fire && (wr_word == WORD_STAT)) ? (wr_data & wr_bit_mask) : 32'h0;
```

- 写 STAT 的 `w1c_clr_mask` 采用字节选通，读 CTRL 返回 `shadow_dirty` 供软件确认提交状态。
- 跨异步域原子提交必须复用 P10 的握手路径；运行期热复位后需重新写 CTRL 提交配置。

## 3. 禁区与反例

```systemverilog
// 反例：软件 W1C 覆盖同拍硬件置位，且未映射地址漏回响应导致总线挂死
always_ff @( posedge i_clk ) begin
    if ( wr_fire ) irq_stat <= irq_stat & (~w1c_clr_mask);
end
```

- `V9`：同事务且同复位策略的寄存器可共享 `always_ff`，严禁在同一 `always_ff` 内混写有复位控制寄存器与无复位数据载荷。
- `M11`/`M22`/`M25`：`BVALID/RVALID` 严禁组合依赖 `BREADY/RREADY`；译码全覆盖不推断锁存器；组合 `AWREADY/WREADY/ARREADY` 受 `i_rst_n` 门控。
- `V34`：地址常量使用带基数形式如 `ADDR_W'('h00)`，禁止裸十进制位宽强转。

## 4. 落地与验收

1. 执行 `fpga_wb.py new --kind module --subsystem <subsys> --name <mod> --clock i_clk=<T_ns> --template register` 生成十节骨架，迁入片段并按 `V9` 隔离有复位控制寄存器与无复位数据载荷。
2. 运行 `fpga_wb.py tidy --apply`，再执行 `core` 与 `habits` 静态门禁。
3. 仿真覆盖 W1C 同拍冲突、W1P 单拍宽度、Shadow 帧首提交、64 位进位沿原子快照、未映射读写响应与反压停顿；OOC 综合后执行 `fpga_wb.py doc update-synth` 检查逻辑级数。
