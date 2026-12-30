# P21 BRAM/URAM 单周期 RAW 旁路转发与 Epoch 代数标签一拍清零

> profiles: MEM_FIFO, DATAPATH | 触发：直方图/像素行累积 BRAM 同址连续读写冲突（RAW 冒险）或大表帧间 1 拍逻辑热清零

## 1. 适用与前置条件

| 机制 | 工程问题 | 确定性硬件解法 | 约束与代价 |
| --- | --- | --- | --- |
| **RAW 2 级旁路转发** | BRAM 开 `DOA_REG` 读延迟 2 拍 + 运算 1 拍 = 3 拍环路，连续 2–3 拍命中同一地址会读到未写回的旧值 | 在读出端对最近 2 拍在途写记录（`fwd1`/`fwd2`）做地址比较，命中时按“最新优先（`fwd1` 优于 `fwd2` 优于 BRAM）”单拍 MUX 旁路新值 | 保持 `II = 1` 零停顿；比较宽度仅地址位宽，不影响 BRAM `DOA_REG` 吸收 |
| **Epoch 代数标签清零** | 2K–16K 深度统计表/查找表每帧热复位用 Scrub FSM 逐址写 0 耗时数千拍，错过下一帧 | 每表项附带 `EPOCH_W`（4–8 bit）代数标签与数据拼接存储；热复位仅令 `cur_epoch <= cur_epoch + 1`（1 拍清零全表）；读出若 `entry_epoch != cur_epoch` 视为有效值 `0` | 仅在 `cur_epoch` 即将回绕至 `0`（每 `2^EPOCH_W - 1` 帧一次）时触发一次后台 Scrub 清零 |

- 触发信号：直方图统计连续相同像素丢失计数、行累加器同址连写丢增量、或每帧清零 4K BRAM 来不及在消隐期完成。
- 关键不变量：BRAM 阵列本体严禁加清零复位（`M07`）；首级读出 `mem_q0` 严格单扇出进 `mem_q1`（吸收 `DOA_REG`，`[Synth 8-7052] == 0`），旁路比较与 Epoch 判别一律放在 `mem_q1` 之后。
- 不适用：深度 `<= 32` 的小表（直接用 FF 阵列 1 拍全清更简单）。

## 2. 最小骨架（片段）

> 注意：以下为可综合模块体核心片段，不可直接落盘；须先执行 `fpga_wb.py new --kind module --subsystem <subsys> --name <mod> --clock i_clk=<T_ns> --template axis` 生成标准十节骨架，迁入时按 `V9` 严格隔离带复位控制寄存器与无复位数据载荷。

```systemverilog
// CFG: BRAM RAW 2 级旁路转发 + Epoch 代数标签一拍逻辑清零（直方图/累加表 II=1 骨架）
localparam int unsigned ADDR_W  = 10;
localparam int unsigned VAL_W   = 20;
localparam int unsigned EPOCH_W = 6;
localparam int unsigned MEM_W   = EPOCH_W + VAL_W;
(* ram_style = "block" *) logic [MEM_W-1:0] hist_mem [0:(1<<ADDR_W)-1];
logic [EPOCH_W-1:0] cur_epoch;
logic               s1_vld;
logic               s2_vld;
logic [ADDR_W-1:0]  s1_addr;
logic [ADDR_W-1:0]  s2_addr;
logic [VAL_W-1:0]   s1_inc;
logic [VAL_W-1:0]   s2_inc;
logic [MEM_W-1:0]   mem_q0;
logic [MEM_W-1:0]   mem_q1;
// 写回阶段与最近 2 拍转发历史（fwd1 为刚写入的最新值，fwd2 为前 1 拍写入值）
logic               wr_en;
logic [ADDR_W-1:0]  wr_addr;
logic [VAL_W-1:0]   wr_val;
logic               fwd1_vld;
logic [ADDR_W-1:0]  fwd1_addr;
logic [VAL_W-1:0]   fwd1_val;
logic               fwd2_vld;
logic [ADDR_W-1:0]  fwd2_addr;
logic [VAL_W-1:0]   fwd2_val;
logic [VAL_W-1:0]   mem_val_valid;
logic [VAL_W-1:0]   cur_base_val;
logic [VAL_W-1:0]   upd_val;
// Epoch 有效判别：读出标签与当前代数不相等时直接视作 0（1 拍逻辑清零全表）
assign mem_val_valid = (mem_q1[MEM_W-1:VAL_W] == cur_epoch) ? mem_q1[VAL_W-1:0] : '0;
// 2 级 RAW 旁路转发：最新写回 fwd1 优先级高于 fwd2，均未命中才取 BRAM 读出值
assign cur_base_val  = (fwd1_vld && (fwd1_addr == s2_addr)) ? fwd1_val :
                       (fwd2_vld && (fwd2_addr == s2_addr)) ? fwd2_val :
                       mem_val_valid;
assign upd_val       = cur_base_val + s2_inc;
assign wr_en         = s2_vld;
assign wr_addr       = s2_addr;
assign wr_val        = upd_val;
// MEM: 简单双口 BRAM 读写（带精确 EN 门控省功耗，阵列严禁复位；mem_q0 单扇出进 mem_q1 吸收 DOA_REG）
always_ff @(posedge i_clk) begin
    if (i_upd_vld) begin
        mem_q0 <= hist_mem[i_upd_addr];
    end
    if (wr_en) begin
        hist_mem[wr_addr] <= {cur_epoch, wr_val};
    end
end
// PIPE: 第 2 拍输出寄存与旁路数据链（无复位数据块，严格隔离 V9）
always_ff @(posedge i_clk) begin
    if (s1_vld) begin
        mem_q1 <= mem_q0;
    end
    s1_addr   <= i_upd_addr;
    s2_addr   <= s1_addr;
    s1_inc    <= i_upd_inc;
    s2_inc    <= s1_inc;
    fwd1_addr <= wr_addr;
    fwd1_val  <= wr_val;
    fwd2_addr <= fwd1_addr;
    fwd2_val  <= fwd1_val;
end
// CTRL: 有效流水、转发有效位与帧间 1 拍逻辑清零代数（带复位控制块）
always_ff @(posedge i_clk) begin
    if (!i_rst_n) begin
        cur_epoch <= EPOCH_W'(1'b1);
        s1_vld    <= 1'b0;
        s2_vld    <= 1'b0;
        fwd1_vld  <= 1'b0;
        fwd2_vld  <= 1'b0;
    end else if (i_frame_clear) begin
        // 1 拍递增代数即逻辑清零全表；清空转发有效位防跨帧旧值污染（回绕至 0 前须触发一次后台 Scrub）
        cur_epoch <= (cur_epoch == '1) ? EPOCH_W'(1'b1) : (cur_epoch + EPOCH_W'(1'b1));
        s1_vld    <= 1'b0;
        s2_vld    <= 1'b0;
        fwd1_vld  <= 1'b0;
        fwd2_vld  <= 1'b0;
    end else begin
        s1_vld   <= i_upd_vld;
        s2_vld   <= s1_vld;
        fwd1_vld <= wr_en;
        fwd2_vld <= fwd1_vld;
    end
end
assign o_epoch_wrap_req = (cur_epoch == '1);
```

- 上例涵盖“读出 2 拍（`mem_q0 -> mem_q1`）+ 当拍组合写回”的 2 拍 RAW 窗口（`fwd1`/`fwd2`）；若运算级本身再多打 1 拍流水，则同步扩展为 3 级转发（`fwd1`/`fwd2`/`fwd3`）。
- 上电后首帧将 `cur_epoch` 初始化为 `1`（BRAM 上电 INIT 为 `0`），天然全部视为无效 `0`；仅在 `o_epoch_wrap_req` 置位后的消隐期执行一次全表写 `0` Scrub，即可保证零历史别名。

## 3. 禁区与反例

```systemverilog
// 反例：无 RAW 转发直接读 BRAM 累加，且热复位用 for 循环清零整个 BRAM 阵列（触发 M07）
always_ff @(posedge i_clk) begin
    if (!i_rst_n) begin
        for (int k = 0; k < 1024; k++) begin
            hist_mem[k] <= '0;
        end
    end else if (i_upd_vld) begin
        hist_mem[i_upd_addr] <= mem_q1 + i_upd_inc;
    end
end
```

- `M07`：严禁在复位分支清零未打包存储阵列。
- `V9`：存储阵列与 `mem_q0`/`mem_q1`、旁路数据严禁加复位；控制有效位与 `cur_epoch` 放独立复位块。
- `[Synth 8-7052]`：`mem_q0` 必须单扇出进 `mem_q1`，旁路比较与 Epoch 判别一律置于 `mem_q1` 出口。

## 4. 落地与验收

1. 执行 `fpga_wb.py new --kind module --subsystem <subsys> --name <mod> --clock i_clk=<T_ns> --template axis` 生成十节骨架，迁入本片段并按需调整转发深度。
2. 运行 `fpga_wb.py gate --fix` 与 `fpga_wb.py est-timing`，确认 0 `M07` 且逻辑级数达标。
3. 仿真重点覆盖：连续 1/2/3/4 拍命中同一地址（RAW 转发）、帧间 `i_frame_clear` 后立刻读旧址返回 `0`、`cur_epoch` 回绕 Scrub。
4. OOC 综合后检查 `run_synth.log` 确认 `[Synth 8-7052] == 0` 且 BRAM 推断符合预期。
