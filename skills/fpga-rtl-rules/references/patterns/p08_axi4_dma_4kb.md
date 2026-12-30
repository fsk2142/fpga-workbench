# P08 AXI4 DMA 4KB 边界拆包与 Outstanding 响应追踪

> profiles: BUS_PROTO, CTRL_FSM | 触发：AXI4 Full DMA 突发 4KB 拆包或 Outstanding 追踪

## 1. 适用与前置条件

| 项 | 约束 |
| --- | --- |
| 协议 | AXI4 Full Master，单次突发严禁跨越 4KB 地址边界 |
| 突发上限 | `MAX_BURST_BEATS` 与总线宽度共同钳位，单突发字节数不超过 4096；起始地址须按 `BEAT_BYTES` 对齐，且非对齐尾包字节数须向上取整并保护 `xfer_bytes != 0` 防 `awlen` 下溢成 256 拍 |
| 在途控制 | `os_cnt` 满 `MAX_OS` 时停止发新 AW，全部 `bvalid` 回收后才可宣称空闲；读通道 `RRESP` 必须逐拍粘滞合并（严禁只查 `RLAST` 拍） |
| 写通道收尾 | AW 握手后即使软停机，也必须补足 `awlen + 1` 拍并拉高 `wlast`（可置 `wstrb = '0`）；AXI4 允许 W 先于 AW 到达，从机/桥接应以独立 AW FIFO + W FIFO 配对，主机侧 `w_burst_done` 须门控有效命令非空 |
| 不适用 | AXI4-Lite 单拍寄存器访问或固定长度单拍搬运 |

- 触发信号：仿真中出现跨 4KB 边界 SLVERR、尾包 `< BEAT_BYTES` 时 `awlen` 下溢为 `8'hFF`、W 先于 AW 导致 `cmd_cnt` 下溢、或软停机后 W 通道提前结束导致协议挂死。
- 关键不变量：`calc_awlen` 由纯位运算与向上取整保护得出，不经过 32 位乘法器；AW/W/B 三通道以 CMD FIFO 解耦。
- 错误处理：`bvalid && bready` 回收时粘滞锁存非 OKAY 响应并递减 `os_cnt`；读 DMA 对每次突发的每一拍 `rvalid && rready` 逐拍粘滞记录非 OKAY 的 `rresp`。

## 2. 最小骨架（片段）

> 注意：以下为可综合模块体核心片段，不可直接落盘；须先执行 `fpga_wb.py new --kind module --subsystem <subsys> --name <mod> --clock i_clk=<T_ns> --template axis` 生成标准十节骨架，迁入时按 `V9` 严格隔离带复位控制寄存器与无复位数据载荷。

```systemverilog
// 4KB 拆包常量：每拍字节数与单突发字节上限，全部定宽防截断
localparam int unsigned BEAT_BYTES = DATA_W / 8;
localparam int unsigned BYTE_SHIFT = (BEAT_BYTES <= 1) ? 0 : $clog2(BEAT_BYTES);
localparam int unsigned MAX_BURST_BEATS_CLAMP =
    (MAX_BURST_BEATS > 256) ? 256 : MAX_BURST_BEATS;
localparam int unsigned MAX_BYTES_INT =
    ((MAX_BURST_BEATS_CLAMP * BEAT_BYTES) > 4096) ? 4096 : (MAX_BURST_BEATS_CLAMP * BEAT_BYTES);
localparam logic [12:0] EFF_MAX_BYTES = MAX_BYTES_INT[12:0];
localparam logic [12:0] BOUND_4K      = 13'd4096;
localparam logic [12:0] BEAT_ROUND    = 13'(BEAT_BYTES - 1);
logic [12:0] bytes_to_4k;
logic [12:0] lim_burst_bytes;
logic [12:0] xfer_bytes;
logic [13:0] xfer_ceil_bytes;
logic [12:0] beat_cnt;
logic [12:0] beat_cnt_m1;
logic [7:0]  calc_awlen;
// 距下一 4KB 边界剩余字节，与单突发上限及总剩余量取最小；先扩 1 位向上取整并保护 xfer_bytes == 0 防下溢
assign bytes_to_4k     = BOUND_4K - {1'b0, cur_addr[11:0]};
assign lim_burst_bytes = (bytes_to_4k < EFF_MAX_BYTES) ? bytes_to_4k : EFF_MAX_BYTES;
assign xfer_bytes      = (rem_bytes < {{(LEN_W-13){1'b0}}, lim_burst_bytes})
                         ? rem_bytes[12:0] : lim_burst_bytes;
assign xfer_ceil_bytes = {1'b0, xfer_bytes} + {1'b0, BEAT_ROUND};
assign beat_cnt        = xfer_ceil_bytes[13:BYTE_SHIFT];
assign beat_cnt_m1     = (beat_cnt == 13'd0) ? 13'd0 : (beat_cnt - 13'd1);
assign calc_awlen      = beat_cnt_m1[7:0];
// CTRL: 在途计数器：AW 发射递增，B 响应回收递减
always_ff @(posedge i_clk) begin
    if (!i_rst_n) begin
        os_cnt <= '0;
    end else if (i_aw_fire && !i_b_fire) begin
        os_cnt <= os_cnt + 1'b1;
    end else if (!i_aw_fire && i_b_fire) begin
        os_cnt <= os_cnt - 1'b1;
    end
end
// CMD FIFO：深度 MAX_OS，允许多笔在途 AW 各自保留 awlen 而不互相覆盖
localparam int unsigned OS_PTR_W = (MAX_OS <= 1) ? 1 : $clog2(MAX_OS);
logic [7:0] cmd_awlen_mem [0:MAX_OS-1];
logic [OS_PTR_W-1:0] cmd_wptr;
logic [OS_PTR_W-1:0] cmd_rptr;
logic [OS_PTR_W:0]   cmd_cnt;
logic                cmd_fifo_empty;
logic                cmd_head_valid;
logic                w_burst_done;
logic [7:0]          cmd_awlen_head;
// CMD FIFO 空判据与 B 响应解耦；w_burst_done 必须用 cmd_head_valid 门控，防止 W 先于 AW 导致 cmd_cnt 欠流
assign cmd_fifo_empty = (cmd_cnt == '0);
assign cmd_head_valid = (!cmd_fifo_empty) || i_aw_fire;
assign cmd_awlen_head = (cmd_fifo_empty && i_aw_fire) ? calc_awlen
                      : (cmd_fifo_empty ? 8'd0 : cmd_awlen_mem[cmd_rptr]);
assign w_burst_done   = i_w_fire && cmd_head_valid && (w_beat_cnt == cmd_awlen_head);
// MEM: CMD FIFO 有效条目计数：AW 入队加 1，W 末拍出队减 1
always_ff @(posedge i_clk) begin
    if (!i_rst_n) begin
        cmd_cnt <= '0;
    end else if (i_aw_fire && !w_burst_done) begin
        cmd_cnt <= cmd_cnt + 1'b1;
    end else if (!i_aw_fire && w_burst_done) begin
        cmd_cnt <= cmd_cnt - 1'b1;
    end
end
// MEM: CMD FIFO 读写指针与数据写入（W 末拍有效握手弹出当前 awlen）
always_ff @(posedge i_clk) begin
    if (!i_rst_n) begin
        cmd_wptr <= '0;
        cmd_rptr <= '0;
    end else begin
        if (i_aw_fire) begin
            cmd_wptr <= (cmd_wptr == (MAX_OS - 1)) ? '0 : (cmd_wptr + 1'b1);
        end
        if (w_burst_done) begin
            cmd_rptr <= (cmd_rptr == (MAX_OS - 1)) ? '0 : (cmd_rptr + 1'b1);
        end
    end
end
always_ff @(posedge i_clk) begin
    if (i_aw_fire) begin
        cmd_awlen_mem[cmd_wptr] <= calc_awlen;
    end
end
// PIPE: 软停机后仍补足当前突发剩余拍，末拍拉高 wlast 后停止
always_ff @(posedge i_clk) begin
    if (!i_rst_n) begin
        w_beat_cnt <= 8'd0;
    end else if (i_w_fire) begin
        w_beat_cnt <= (w_beat_cnt == cmd_awlen_head) ? 8'd0 : (w_beat_cnt + 8'd1);
    end
end
assign o_wlast = (w_beat_cnt == cmd_awlen_head);
assign o_awlen = calc_awlen;
```

- 在途满 `os_cnt == MAX_OS` 时拉低新 AW 请求，B 响应粘滞错误位需由软件写 1 清除。
- AW 与 W 通道可并行发出，但 W 通道末拍必须与 CMD FIFO 队头记录的 `awlen` 严格一致。

## 3. 禁区与反例

```systemverilog
// 反例：直接用剩余字节当 awlen，未按 4KB 边界拆包且拍数多算一拍
assign o_awlen = rem_bytes[7:0];
assign o_wlast = (w_beat_cnt == o_awlen);
```

- `V9`：同事务且同复位策略的寄存器可共享 `always_ff`，严禁在同一 `always_ff` 内混写有复位控制寄存器与无复位数据载荷。
- `V24`：复位分支独立且优先，业务条件不得与复位条件合并。
- `V28`：`LEN_W >= 13`，且 `$clog2` 前必须对 `BEAT_BYTES <= 1` 做边界保护，避免退化位宽。
- `V34`：位宽强转使用带基数常量，禁止裸十进制强转。
- `O02`：AXI4 输出端口连接不得遗漏必需通道信号。

## 4. 落地与验收

1. 执行 `fpga_wb.py new --kind module --subsystem <subsys> --name <mod> --clock i_clk=<T_ns> --template axis` 生成十节骨架，迁入本片段并按 `V9` 隔离复位与无复位寄存器块。
2. 运行 `fpga_wb.py tidy --apply`，再执行 `core` 与 `habits` 静态门禁。
3. 仿真覆盖 4KB 边界附近、最大突发、软停机热复位与全部在途响应回收。
4. 核对 `run.do` 输出与 `fpga_wb.py doc update-verif`，确认无 4KB 跨界协议错误。
