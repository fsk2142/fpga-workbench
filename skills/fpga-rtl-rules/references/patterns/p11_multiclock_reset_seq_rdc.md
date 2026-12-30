# P11 系统级多时钟复位顺序编排与 RDC 隔离

> profiles: CDC_RDC, SYS_INT | 触发：多时钟复位顺序编排、域间隔离门控或 RDC 防亚稳态

## 1. 适用与前置条件

| 项 | 约束 |
| --- | --- |
| 域内复位 | 每个时钟域独立使用 `xpm_cdc_async_rst` 或 2 级 `ASYNC_REG` 同步释放器，禁止组合门控异步复位 |
| 复位顺序 | 统一流式闭环：**停上游/加隔离 → 排空管道 → 先下游后上游进复位 → 等 `locked` 且延展 16–32 拍避开上电 GSR → 先基础设施/下游释放就绪 → 撤隔离并放行上游** |
| 停钟域例外 | 相机随路像素钟、PHY RX 钟、SerDes `txusrclk2`/`rxusrclk2` 等可能停振/后启的域**不可用纯同步复位**，须用 `xpm_cdc_async_rst`（异步断言、同步释放），且严禁挂业务主控面或 AXI-Lite |
| 高扇出复位树 | 大中模块入口给同步复位打 1–2 拍局部中继寄存器并标 `(* shreg_extract = "no" *)`（Reset Pipeline Tree），保持整条通路释放拍数对齐 |
| 隔离门控 | `iso_en` 必须同步到通道所属目标域寄存为 `iso_en_core` 后再门控 `tvalid/tready` 与 Toggle 边沿采样，严禁慢时钟域裸连跨域组合门控 |
| 复位撤销 | 释放 CDC 同步链后延迟不少于 4 拍慢时钟周期（上电 GSR 阶段 `locked` 后延展 16–32 拍），再撤销隔离与放行上游 |
| 不适用 | 单时钟域且无跨域握手的简单模块 |

- 触发信号：软复位期间对端计数被伪触发、跨域握手在复位中传输半帧、组合译码毛刺误触发异步复位，或高扇出同步复位成为全芯片最差 Setup 违例。
- 关键不变量：送入 `xpm_cdc_async_rst.src_arst` 的信号必须是单比特纯寄存器或顶层输入端口，严禁接状态机组合译码（`M21`）；隔离信号必须与被门控通道同域。
- 复位序列必须由状态机显式编排，禁止用多个独立计数器拼凑隐式顺序。

## 2. 最小骨架（片段）

> 注意：以下为可综合模块体核心片段，不可直接落盘；须先执行 `fpga_wb.py new --kind module --subsystem <subsys> --name <mod> --clock i_clk=<T_ns> --template register` 生成标准十节骨架，迁入时按 `V9` 严格隔离带复位控制寄存器与无复位数据载荷。

```systemverilog
// 复位定序状态：IDLE -> ISO -> RST_ASSERT -> WAIT_LOCK -> RST_RELEASE -> ISO_OFF
typedef enum logic [2:0] {
    RST_IDLE = 3'd0, RST_ISO = 3'd1, RST_ASSERT = 3'd2,
    RST_WAIT_LOCK = 3'd3, RST_RELEASE = 3'd4, RST_ISO_OFF = 3'd5
} rst_seq_t;
rst_seq_t rst_state, rst_next;
logic     iso_en_slow, core_rst_req, core_rst;
logic [4:0] release_cnt;
(* ASYNC_REG = "TRUE" *) logic iso_core_meta, iso_core_sync;
(* shreg_extract = "no" *) logic core_rst_n_tree0, core_rst_n_tree1;
// CTRL: 慢时钟域状态、延展计数、隔离标志与纯寄存复位请求（无组合毛刺驱动 src_arst，满足 M21）
always_ff @(posedge i_slow_clk) begin
    if (!i_slow_rst_n) begin
        rst_state    <= RST_IDLE;
        iso_en_slow  <= 1'b1;
        core_rst_req <= 1'b1;
        release_cnt  <= 5'd0;
    end else begin
        rst_state    <= rst_next;
        core_rst_req <= (rst_next == RST_ASSERT) || (rst_next == RST_WAIT_LOCK);
        if (rst_state == RST_ISO) begin iso_en_slow <= 1'b1; end
        else if (rst_state == RST_ISO_OFF) begin iso_en_slow <= 1'b0; end
        release_cnt <= (rst_state == RST_RELEASE) ? (release_cnt + 5'd1) : 5'd0;
    end
end
// FSM: 复位定序组合次态：停上游加隔离 -> 排空 -> 进复位 -> 等 locked 与 16 拍 GSR 延展 -> 撤隔离
always_comb begin
    rst_next = rst_state;
    case (rst_state)
        RST_IDLE      : begin if (i_soft_rst) begin rst_next = RST_ISO; end end
        RST_ISO       : begin if (i_chan_empty) begin rst_next = RST_ASSERT; end end
        RST_ASSERT    : begin rst_next = RST_WAIT_LOCK; end
        RST_WAIT_LOCK : begin if (i_mmcm_locked) begin rst_next = RST_RELEASE; end end
        RST_RELEASE   : begin if (release_cnt == 5'd16) begin rst_next = RST_ISO_OFF; end end
        RST_ISO_OFF   : begin if (!i_soft_rst) begin rst_next = RST_IDLE; end end
        default       : begin rst_next = RST_IDLE; end
    endcase
end
// 域内异步断言、同步释放复位桥：src_arst 仅接单比特纯寄存器 core_rst_req（无毛刺）
xpm_cdc_async_rst #(
    .DEST_SYNC_FF(2),
    .INIT_SYNC_FF(0),
    .RST_ACTIVE_HIGH(1)
) u_core_rst_bridge (
    .src_arst (core_rst_req),
    .dest_clk (i_core_clk),
    .dest_arst(core_rst)
);
// CTRL: 同步复位流水树（Reset Pipeline Tree）：抑制高扇出并禁 SRL 吸收，各分支对齐拍数
always_ff @(posedge i_core_clk) begin
    core_rst_n_tree0 <= !core_rst;
    core_rst_n_tree1 <= core_rst_n_tree0;
end
// CDC: 隔离信号先同步到核心域再由核心域寄存器门控通道握手，严禁慢域裸连跨域门控
always_ff @(posedge i_core_clk) begin
    if (!core_rst_n_tree1) begin
        iso_core_meta <= 1'b1;
        iso_core_sync <= 1'b1;
    end else begin
        iso_core_meta <= iso_en_slow;
        iso_core_sync <= iso_core_meta;
    end
end
assign m_axis_tvalid = iso_core_sync ? 1'b0 : m_valid_int;
assign s_axis_tready = iso_core_sync ? 1'b0 : s_ready_int;
```

- 进入复位时先停上游/置隔离并等待 `i_chan_empty`，再按先下游后上游顺序进复位；释放时等 `i_mmcm_locked` 并延展 16–32 拍避开上电 GSR，先释放基础设施与下游就绪，最后撤隔离放行上游。
- 相机随路像素钟、PHY RX 钟、GTH/GTY `txusrclk2`/`rxusrclk2` 等可能停振时钟域须使用异步断言/同步释放复位，并在边界经异步 FIFO 隔离回本地自由运行晶振域。

## 3. 禁区与反例

```systemverilog
// 反例：组合门控异步复位，且复位释放未同步到目的时钟域
assign arst_n = i_rst_n & ~i_soft_clr;
always_ff @(posedge i_core_clk or negedge arst_n) begin
    if (!arst_n) cnt <= '0;
    else cnt <= cnt + 1'b1;
end
```

- `V9`：同事务且同复位策略的寄存器可共享 `always_ff`，严禁在同一 `always_ff` 内混写有复位控制寄存器与无复位数据载荷。
- `V24`：复位分支独立且优先，业务条件不得与复位条件合并。
- `V27`：跨时钟域同步寄存器必须标注 `(* ASYNC_REG = "TRUE" *)` 且不得复制。
- `V32a`：禁止用组合逻辑门控时钟，复位释放走专用同步释放路径。

## 4. 落地与验收

1. 执行 `fpga_wb.py new --kind module --subsystem <subsys> --name <mod> --clock i_clk=<T_ns> --template register` 生成十节骨架，迁入本片段并按 `V9` 隔离复位与无复位寄存器块。
2. 运行 `fpga_wb.py tidy --apply`，再执行 `core` 与 `habits` 静态门禁。
3. 仿真注入运行中途软复位、单侧复位与慢时钟频偏，确认无伪造计数事件与半帧握手。
4. 综合后复核 CDC/RDC 报告，确认所有异步复位均来自同步释放器或输入端口直连。
