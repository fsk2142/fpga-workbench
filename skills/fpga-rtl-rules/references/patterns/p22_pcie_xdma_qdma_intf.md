# 模式卡 P22：UltraScale+ PCIe4 / XDMA / QDMA 高速主机接口避坑

> profiles: BUS_PROTO, SYS_INT | 触发：UltraScale+ PCIe4（PG213）、XDMA（PG195）或 QDMA（PG302）主机高速 DMA/Bridge 接口

## 1. 三类硬核 IP 选型决策（PG195 v4.2 / PG213 v1.3 / PG302 v5.1）

| IP 方案 | 典型定位 | 接口形态 | 关键选型红线 |
| --- | --- | --- | --- |
| **XDMA（PG195 v4.2）** | 通用高速采集卡 / 加速卡（≤ 4 路 H2C/C2H） | AXI4-MM 或 AXI4-Stream + AXI-Lite Bypass + `usr_irq_req/ack` | C2H Stream 描述符长度必须为 **64B 整数倍**（`tkeep` 仅尾拍允许稀疏，靠 `tlast` 截断）；Legacy 中断须走双 Ack 握手 |
| **QDMA（PG302 v5.1）** | 多队列高并发流式/网卡/存储（最高 2048 队列） | AXI4-MM + AXI4-Stream + Descriptor/Completion Ring + TM Credit | v5.0+ 的 32B AXI-MM 描述符长度已缩为 **16-bit**（单描述符上限 64 KB）且已移除 `usr_flr_clr`，旧设计迁移必查 |
| **裸 PCIE4（PG213 v1.3）** | 极低延迟 / 自定义 TLP 引擎 | RQ / RC / CQ / CC 四组 AXI4-Stream（64–512 bit） | 必须自理 4KB 边界、MPS/MRRS 拆包、Completion Credit 与 512-bit RC Straddle 拆包 |

## 2. XDMA C2H 寄存门控与 Legacy 双 Ack 中断安全骨架

```systemverilog
// 落盘前先执行 fpga_wb.py new --kind module --subsystem <subsys> --name <mod> --clock i_axi_aclk=<T_ns> --template axis 生成标准十节骨架，再迁入本核心片段
// 参数说明：DATA_W 为 XDMA C2H 位宽（64/128/256/512），KEEP_W = DATA_W / 8；250 MHz 边界出口采用寄存切片（也可直连 P02 Skid Buffer）
localparam int unsigned KEEP_W = DATA_W / 8;
typedef enum logic [1:0] {
    IRQ_IDLE      = 2'd0,
    IRQ_WAIT_ACK1 = 2'd1,
    IRQ_WAIT_ACK2 = 2'd2
} irq_state_t;

irq_state_t        irq_state;
logic              irq_req_out;
logic              irq_pend;
logic              lnk_up_r;
logic              out_vld;
logic [DATA_W-1:0] out_tdata;
logic [KEEP_W-1:0] out_tkeep;
logic              out_tlast;
logic              out_load;
logic              s_accept;
logic              s_drain;

// 输出有效后必须维持稳定直至握手完成（禁掉链中途强拉低 tvalid）；链路断开时放行排空上游残包防上游死等
// 若上游在掉链期仍持续发包且不支持帧边界门控，须增设 1-bit drop_until_last 等到 i_s_tlast 拍后再放行首帧防无头半帧
assign out_load      = (!out_vld) || i_c2h_tready;
assign s_accept      = lnk_up_r && out_load;
assign s_drain       = !lnk_up_r;
assign o_s_tready    = i_axi_aresetn && (s_accept || s_drain);
assign o_c2h_tvalid  = out_vld;
assign o_c2h_tdata   = out_tdata;
assign o_c2h_tkeep   = out_tkeep;
assign o_c2h_tlast   = out_tlast;
assign o_usr_irq_req = irq_req_out;
assign o_irq_busy    = (irq_state != IRQ_IDLE);

// CTRL: 同域链路状态打拍、寄存级 C2H 有效位与 Legacy 双 Ack / MSI-X 中断状态机（异步断言同步释放域共享）
always_ff @( posedge i_axi_aclk or negedge i_axi_aresetn ) begin
    if ( !i_axi_aresetn ) begin
        lnk_up_r    <= 1'b0;
        out_vld     <= 1'b0;
        irq_state   <= IRQ_IDLE;
        irq_req_out <= 1'b0;
        irq_pend    <= 1'b0;
    end else begin
        lnk_up_r <= i_user_lnk_up;
        if ( out_load ) begin
            out_vld <= i_s_tvalid && lnk_up_r;
        end
        if ( !lnk_up_r ) begin
            // 链路断开立即清零挂起与状态，避免重连后误发掉线前陈旧中断
            irq_pend    <= 1'b0;
            irq_req_out <= 1'b0;
            irq_state   <= IRQ_IDLE;
        end else begin
            case (irq_state)
                IRQ_IDLE : begin
                    if ( irq_pend ) begin
                        // 派发当拍用新脉冲覆盖挂起位，避免同拍新中断被清零语句吞掉
                        irq_pend    <= i_evt_irq_pulse;
                        irq_req_out <= 1'b1;
                        irq_state   <= IRQ_WAIT_ACK1;
                    end else if ( i_evt_irq_pulse ) begin
                        irq_req_out <= 1'b1;
                        irq_state   <= IRQ_WAIT_ACK1;
                    end
                end
                IRQ_WAIT_ACK1 : begin
                    if ( i_evt_irq_pulse ) begin
                        irq_pend <= 1'b1;
                    end
                    if ( i_usr_irq_ack ) begin
                        irq_req_out <= 1'b0;
                        irq_state   <= i_msix_en ? IRQ_IDLE : IRQ_WAIT_ACK2;
                    end
                end
                IRQ_WAIT_ACK2 : begin
                    if ( i_evt_irq_pulse ) begin
                        irq_pend <= 1'b1;
                    end
                    // Legacy 模式必须等到第 2 次 ack（Deassert 消息发出）后方可回到 IDLE
                    if ( i_usr_irq_ack ) begin
                        irq_state <= IRQ_IDLE;
                    end
                end
                default : begin
                    irq_pend    <= 1'b0;
                    irq_req_out <= 1'b0;
                    irq_state   <= IRQ_IDLE;
                end
            endcase
        end
    end
end

// DATA: 无复位输出载荷寄存器（仅在有效装载拍更新，满足 Hold-When-Idle 与 V9）
always_ff @( posedge i_axi_aclk ) begin
    if ( i_s_tvalid && s_accept ) begin
        out_tdata <= i_s_tdata;
        out_tkeep <= i_s_tkeep;
        out_tlast <= i_s_tlast;
    end
end
```

## 3. 必踩硬坑防线（时钟停振、Tandem 冷启动、DDR 校准与 Stream 规则）

1. **GT 衍生用户时钟停振风险（PG195 / PG213）**：`axi_aclk` / `user_clk` 来自 GT `TXOUTCLK`，在 `axi_aresetn`（低有效）或 `user_reset`（PG213 高有效）断言期间**不保证持续振荡**；严禁将其当作整片常驻控制面主时钟，跨入本地晶振域须走 `xpm_fifo_async` / `xpm_cdc_*`，且可能停钟域本地复位用异步断言/同步释放。
2. **Tandem 100 ms 冷启动分阶段复位（PG213 第 4 章）**：大芯片冷启动须用 Tandem Configuration——Stage 1 仅加载 PCIe 硬核保证上电 100 ms 内完成主机枚举，用户业务逻辑必须等待 Stage 2 加载完结信号（`mcap_design_switch` / `startup_eos`）后再释放复位。
3. **XDMA AXI4-MM 挂 DDR 防总线挂死**：在 DDR MIG `init_calib_complete` 拉高之前，主机一旦下发 AXI4-MM DMA 读写会直接锁死互联总线；必须把 `init_calib_complete` 经 AXI-Lite Bypass CSR 上抛给上位机轮询确认后再启动 DMA。
4. **XDMA Stream 稀疏 `tkeep`、无头半帧防护与多路防饿死**：XDMA C2H/H2C Stream 仅允许 **`tlast` 尾拍**出现非全 1 的 `tkeep`（中间拍必全 1）；建链瞬间若上游处于帧中途且不支持帧边界门控，须以 1-bit `drop_until_last` 丢弃至 `i_s_tlast` 后再放行首个完整新帧；多路 C2H 共享发包引擎时严禁单路长期不发 `tlast` 拖死其他通道（须配帧长/看门狗强制截断）。
5. **物理与协议硬约束**：所有 PCIe 读写严禁跨 **4 KB 地址边界**（见 P08）；UltraScale+ Tandem 与 `PERSTN` 需规避 **Bank 65** 配置引脚冲突；512-bit RC Straddle 接口单拍可含两笔 TLP，须解析 `m_axis_rc_tuser` 的 `is_sop`/`is_eop` 而非只看 `tlast`；时序冲刺采纳 UG906 `RQS_AMD_CLOCK-1` 优化 `BUFG_GT` Clock Root。

## 4. 验证与板级 Bring-up 必测项

1. **仿真边界**：主功能 TB 覆盖 `user_lnk_up` 0→1 爬升、首拍反压期掉链不违背 AXIS `tvalid` 稳定性、Legacy 模式同拍派发+新脉冲不吞中断、掉链清陈旧 `irq_pend` 以及 `i_msix_en=1` 单 Ack 吞吐。
2. **XDMA/QDMA 联调防坑**：确认 C2H 描述符长度为 64B 整数倍且仅尾拍 `tkeep` 稀疏；QDMA 核对 32B 描述符 16-bit 长度不溢出；启动 DMA 前上位机先轮询 DDR `init_calib_complete` 与 Tandem Stage 2 就绪标志。
3. **综合门禁**：PCIe 封装桥逻辑经 `fpga_wb.py gate` 与 `doctor --semantic` 确认无跨 `axi_aclk`/本地时钟域裸连（M18）及 `TIMING-24`/`TIMING-54` 违例。
