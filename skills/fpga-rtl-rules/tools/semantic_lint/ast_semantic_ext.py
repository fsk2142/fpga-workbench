"""Extended AST semantic rules (M17, M21, M23, M24, M26, M27, M29).

The functions in this module operate on an ``AstRuleRunner`` instance so they
can reuse the shared location/symbol helpers in ``ast_rules.py``.  Every rule
keeps the zero-false-positive discipline: only emit when the AST evidence is
unambiguous.
"""

from __future__ import annotations

from pathlib import Path
import re


_STUBS_DIR = Path(__file__).resolve().parent / "stubs" / "amd"


_RESET_WORD = (
    r"(?:rst|rst_n|rstn|reset|reset_n|resetn|arst|arst_n|"
    r"areset|areset_n|aresetn|srst|srst_n|nrst|nrst_n)"
)
_RESET_NAME_RE = re.compile(rf"^(?:[a-z0-9]+_)*{_RESET_WORD}$")
_CAMEL_RE = re.compile(r"([a-z0-9])([A-Z])")
_DISTRIBUTED_RE = re.compile(r'ram_style\s*=\s*["\']distributed["\']', re.I)

_REL_COMPARE_OPS = {
    "LessThan",
    "LessThanEqual",
    "GreaterThan",
    "GreaterThanEqual",
}
_COMPARE_OPS = _REL_COMPARE_OPS | {
    "Equality",
    "Inequality",
}
_SHIFT_OPS = {
    "LogicalShiftLeft",
    "LogicalShiftRight",
    "ArithmeticShiftLeft",
    "ArithmeticShiftRight",
}
_RIGHT_SHIFT_OPS = {
    "LogicalShiftRight",
    "ArithmeticShiftRight",
}


def _op_name(node) -> str:
    return str(getattr(node, "op", "")).split(".")[-1]


def _type_name(node) -> str:
    return type(node).__name__


def _is_reset_name(name) -> bool:
    if not name:
        return False
    spaced = _CAMEL_RE.sub(r"\1_\2", str(name)).lower()
    return bool(_RESET_NAME_RE.match(spaced))


def _const_int(runner, expr):
    try:
        return runner._constant_int_of(expr)
    except Exception:
        return None


def _unwrap_conversion(node):
    seen = 0
    while node is not None and _type_name(node) == "ConversionExpression" and seen < 32:
        node = getattr(node, "operand", None)
        seen += 1
    return node


def _runtime_signal_symbols(runner, expr):
    if expr is None:
        return []
    result = []
    for sym, _node in runner._all_named_symbols(expr):
        if _type_name(sym) in ("VariableSymbol", "NetSymbol"):
            result.append(sym)
    return result


def _base_named_symbol(node):
    cur = node
    steps = 0
    while cur is not None and steps < 64:
        steps += 1
        name = _type_name(cur)
        if name == "NamedValueExpression":
            return getattr(cur, "symbol", None)
        if name in (
            "ElementSelectExpression",
            "RangeSelectExpression",
            "MemberAccessExpression",
        ):
            cur = getattr(cur, "value", None)
            continue
        if name == "ConversionExpression":
            cur = getattr(cur, "operand", None)
            continue
        return None
    return None


# ---- M17: 32-bit int/integer hardware index and wide dynamic shift -----------
def rule_m17(runner):
    compare_ops = _COMPARE_OPS
    shift_ops = _SHIFT_OPS
    int_vars = {}
    loop_var_keys = set()

    for body_nodes in runner.body_nodes.values():
        for node in body_nodes:
            if _type_name(node) != "ForLoopStatement":
                continue
            for loop_var in getattr(node, "loopVars", []) or []:
                loop_var_keys.add(runner._symbol_key(loop_var))
            for init in getattr(node, "initializers", []) or []:
                for sym in runner._lhs_symbols(getattr(init, "left", None)):
                    loop_var_keys.add(runner._symbol_key(sym))
            for step in getattr(node, "steps", []) or []:
                for sym, _ in runner._all_named_symbols(step):
                    loop_var_keys.add(runner._symbol_key(sym))

    for body_nodes in runner.body_nodes.values():
        for node in body_nodes:
            if _type_name(node) != "VariableSymbol":
                continue
            ct = runner._canonical_type(node)
            if ct is None:
                continue
            if _type_name(ct) != "PredefinedIntegerType":
                continue
            if int(getattr(ct, "bitWidth", 0) or 0) != 32:
                continue
            key = runner._symbol_key(node)
            if key in loop_var_keys:
                continue
            int_vars[key] = node

    for body_nodes in runner.body_nodes.values():
        for node in body_nodes:
            name = _type_name(node)
            if name == "ElementSelectExpression":
                selector = getattr(node, "selector", None)
                for sym, _ in runner._all_named_symbols(selector):
                    key = runner._symbol_key(sym)
                    if key in int_vars:
                        loc = runner._node_location(selector) or runner._node_location(node)
                        vname = getattr(int_vars[key], "name", "")
                        runner._add(
                            "M17a",
                            loc,
                            f"32 位 int/integer 变量 '{vname}' 直接作为数组下标；"
                            "请收窄为 $clog2 位宽的索引寄存器，避免 32 位比较/加减进入寻址路径。",
                        )
                        break
            elif name == "BinaryExpression":
                op = _op_name(node)
                if op in compare_ops:
                    for side in (getattr(node, "left", None), getattr(node, "right", None)):
                        for sym, _ in runner._all_named_symbols(side):
                            key = runner._symbol_key(sym)
                            if key in int_vars:
                                vname = getattr(int_vars[key], "name", "")
                                loc = runner._node_location(node)
                                runner._add(
                                    "M17a",
                                    loc,
                                    f"32 位 int/integer 变量 '{vname}' 参与比较器运算；"
                                    "请先收窄位宽或改为定宽无符号寄存器。",
                                )
                                break
                        else:
                            continue
                        break
                elif op in shift_ops:
                    left = getattr(node, "left", None)
                    right = getattr(node, "right", None)
                    left_w = int(getattr(getattr(left, "type", None), "bitWidth", 0) or 0)
                    right_w = int(getattr(getattr(right, "type", None), "bitWidth", 0) or 0)
                    if left_w < 64 or right_w < 6:
                        continue
                    if _const_int(runner, right) is not None:
                        continue
                    loc = runner._node_location(node)
                    runner._add(
                        "M17b",
                        loc,
                        f"{left_w} 位向量参与非常量动态移位，移位量宽 {right_w} 位；"
                        "全范围桶形移位器会占用大量 LUT，请拆分流水或收窄移位量。",
                    )


# ---- M21: combinationally generated asynchronous reset ----------------------
def _rhs_is_combinational_complex(runner, rhs) -> bool:
    node = _unwrap_conversion(rhs)
    if node is None:
        return False
    if _const_int(runner, node) is not None:
        return False
    name = _type_name(node)
    if name == "NamedValueExpression":
        return False
    if name == "UnaryExpression":
        op = _op_name(node)
        if op in ("BitwiseNot", "LogicalNot", "Plus", "Minus"):
            return _rhs_is_combinational_complex(runner, getattr(node, "operand", None))
        return True
    return True


def _async_reset_symbol_of(runner, pb):
    pnodes = runner._block_nodes(pb)
    event_syms = []
    for node in pnodes:
        if _type_name(node) != "EventListControl":
            continue
        events = list(getattr(node, "events", []) or [])
        signal_events = [e for e in events if _type_name(e) == "SignalEventControl"]
        if len(signal_events) < 2:
            continue
        for ev in signal_events:
            expr = getattr(ev, "expr", None)
            sym = _base_named_symbol(expr)
            if sym is not None:
                event_syms.append(sym)
        if not event_syms:
            continue
        for sym in event_syms:
            if _is_reset_name(getattr(sym, "name", "")):
                return sym
        event_keys = {runner._symbol_key(sym) for sym in event_syms}
        for node in pnodes:
            if _type_name(node) != "ConditionalStatement":
                continue
            for item in getattr(node, "conditions", []) or []:
                expr = getattr(item, "expr", None)
                for sym, _ in runner._all_named_symbols(expr):
                    if runner._symbol_key(sym) in event_keys:
                        return sym
        return None
    return None


def _collect_comb_drivers_for_m21(runner, body_nodes):
    """Build sym_key -> list[(rhs_expr, loc, is_conditional)] for multi-hop M21 tracing."""
    drivers: dict[object, list[tuple[object, object, bool]]] = {}

    def walk_comb(node, in_cond: bool, owner):
        if node is None:
            return
        tname = _type_name(node)
        if tname == "AssignmentExpression":
            lhs_syms = runner._lhs_symbols(getattr(node, "left", None))
            rhs = getattr(node, "right", None)
            loc = runner._node_location(node) or runner._node_location(owner)
            for sym in lhs_syms:
                drivers.setdefault(runner._symbol_key(sym), []).append((rhs, loc, in_cond))
            return
        if tname == "ExpressionStatement":
            walk_comb(getattr(node, "expr", None), in_cond, owner)
            return
        if tname == "BlockStatement":
            for child in runner._block_children(node):
                walk_comb(child, in_cond, owner)
            return
        if tname == "ConditionalStatement":
            walk_comb(getattr(node, "ifTrue", None), True, owner)
            walk_comb(getattr(node, "ifFalse", None), True, owner)
            return
        if tname == "CaseStatement":
            for item in (getattr(node, "items", []) or []):
                walk_comb(getattr(item, "stmt", None), True, owner)
            walk_comb(getattr(node, "defaultCase", None), True, owner)
            return
        body = getattr(node, "body", None)
        if body is not None:
            walk_comb(body, in_cond, owner)

    for n in body_nodes:
        tname = _type_name(n)
        if tname == "ContinuousAssignSymbol":
            assign = getattr(n, "assignment", None)
            if assign is not None:
                lhs_syms = runner._lhs_symbols(getattr(assign, "left", None))
                rhs = getattr(assign, "right", None)
                loc = runner._node_location(assign) or runner._node_location(n)
                for sym in lhs_syms:
                    drivers.setdefault(runner._symbol_key(sym), []).append((rhs, loc, False))
        elif tname == "ProceduralBlockSymbol":
            try:
                if runner._is_combinational_proc(n):
                    walk_comb(getattr(n, "body", None), False, n)
            except Exception:
                continue
    return drivers


def rule_m21(runner):
    for body_nodes in runner.body_nodes.values():
        seq_procs = [
            n for n in body_nodes
            if _type_name(n) == "ProceduralBlockSymbol"
            and str(getattr(n, "procedureKind", "")).split(".")[-1] in ("AlwaysFF", "Always")
        ]
        if not seq_procs:
            continue
        comb_drivers = _collect_comb_drivers_for_m21(runner, body_nodes)
        if not comb_drivers:
            continue
        # Registers driven by sequential blocks are glitch-free endpoints.
        reg_keys = set()
        for pb in seq_procs:
            for sub in runner._block_nodes(pb):
                if _type_name(sub) == "AssignmentExpression":
                    for sym in runner._lhs_symbols(getattr(sub, "left", None)):
                        reg_keys.add(runner._symbol_key(sym))

        reported_keys = set()
        for pb in seq_procs:
            reset_sym = _async_reset_symbol_of(runner, pb)
            if reset_sym is None:
                continue
            reset_key = runner._symbol_key(reset_sym)
            if reset_key in reported_keys:
                continue
            reset_name = getattr(reset_sym, "name", "")
            # Multi-hop BFS through combinational drivers (max 8 hops)
            queue = [(reset_key, None, 0)]
            visited = set()
            hit_loc = None
            while queue and hit_loc is None:
                cur_key, root_loc, depth = queue.pop(0)
                if cur_key in visited or depth > 8:
                    continue
                visited.add(cur_key)
                if cur_key in reg_keys:
                    continue
                for rhs, loc, is_cond in comb_drivers.get(cur_key, ()):
                    eff_loc = root_loc or loc
                    if is_cond or _rhs_is_combinational_complex(runner, rhs):
                        hit_loc = eff_loc
                        break
                    for sym, _n in runner._all_named_symbols(rhs):
                        if _type_name(sym) == "ParameterSymbol":
                            continue
                        nxt_key = runner._symbol_key(sym)
                        if nxt_key not in visited and nxt_key in comb_drivers:
                            queue.append((nxt_key, eff_loc, depth + 1))
            if hit_loc is not None:
                reported_keys.add(reset_key)
                runner._add(
                    "M21",
                    hit_loc,
                    f"异步复位信号 '{reset_name}' 由模块内组合逻辑生成（含多跳组合驱动），毛刺可能误触发异步复位；"
                    "请保持异步复位直连输入端口或使用专用同步释放器。",
                )


# ---- M23(b): AST tautological constant comparisons --------------------------
def _flip_compare(op: str) -> str:
    return {
        "LessThan": "GreaterThan",
        "LessThanEqual": "GreaterThanEqual",
        "GreaterThan": "LessThan",
        "GreaterThanEqual": "LessThanEqual",
        "Equality": "Equality",
        "Inequality": "Inequality",
    }.get(op, op)


def rule_m23(runner):
    for body_nodes in runner.body_nodes.values():
        for node in body_nodes:
            if _type_name(node) != "BinaryExpression":
                continue
            op = _op_name(node)
            if op not in _COMPARE_OPS:
                continue
            left = getattr(node, "left", None)
            right = getattr(node, "right", None)
            left_val = _const_int(runner, left)
            right_val = _const_int(runner, right)
            if left_val is not None and right_val is not None:
                continue
            if left_val is None and right_val is None:
                continue
            if left_val is not None:
                const_val = left_val
                sig_expr = right
                op = _flip_compare(op)
            else:
                const_val = right_val
                sig_expr = left
            if sig_expr is None:
                continue
            sig_core = _unwrap_conversion(sig_expr)
            if sig_core is None:
                sig_core = sig_expr
            if not _runtime_signal_symbols(runner, sig_core):
                continue
            stype = getattr(sig_core, "type", None)
            if stype is None:
                continue
            if getattr(stype, "isSigned", None) is not False:
                continue
            width = int(getattr(stype, "bitWidth", 0) or 0)
            if width <= 0:
                continue
            max_val = (1 << width) - 1
            tautology = False
            if const_val < 0:
                tautology = True
            elif const_val >= (1 << width):
                tautology = True
            elif const_val == 0 and op in ("LessThan", "GreaterThanEqual"):
                tautology = True
            elif const_val == max_val and op in ("LessThanEqual", "GreaterThan"):
                tautology = True
            if not tautology:
                continue
            loc = runner._node_location(node)
            runner._add(
                "M23c",
                loc,
                f"无符号 {width} 位表达式与常量 {const_val} 的比较结果恒为定值（恒真/恒假）；"
                "请检查位宽或删除无效比较。",
            )


# ---- M24: self-determined carry loss in concat / right-shift LHS ------------
def _orig_bit_width(node) -> int:
    """Bit width of the operand before any context-driven ConversionExpression."""
    core = _unwrap_conversion(node)
    if core is None:
        return 0
    return int(getattr(getattr(core, "type", None), "bitWidth", 0) or 0)


def _is_explicitly_extended(runner, node) -> bool:
    """True when operand is already zero/sign-extended via concat (e.g. {1'b0, a}) or wider explicit cast."""
    if node is None:
        return False
    # Explicit wider cast, e.g. 9'(a) where a is 8-bit
    if _type_name(node) == "ConversionExpression":
        outer_w = int(getattr(getattr(node, "type", None), "bitWidth", 0) or 0)
        inner = _unwrap_conversion(node)
        inner_w = int(getattr(getattr(inner, "type", None), "bitWidth", 0) or 0) if inner is not None else 0
        if outer_w > inner_w > 0:
            return True
    core = _unwrap_conversion(node)
    if core is None or _type_name(core) != "ConcatenationExpression":
        return False
    ops = list(getattr(core, "operands", []) or [])
    if len(ops) < 2:
        return False
    head = ops[0]
    head_val = _const_int(runner, head)
    if head_val == 0:
        return True
    hcore = _unwrap_conversion(head)
    if hcore is not None and _type_name(hcore) == "IntegerLiteral":
        try:
            val = getattr(hcore, "value", None)
            if val is not None and int(val) == 0:
                return True
        except Exception:
            if re.fullmatch(r"\d*'[bBoOdDhH]0+", str(getattr(hcore, "value", "")).strip()):
                return True
    # Sign extension {a[W-1], a} or {{K{a[W-1]}}, a}
    if hcore is not None and _type_name(hcore) in ("ElementSelectExpression", "ReplicationExpression"):
        return True
    return False


def _addsub_loss(runner, node) -> bool:
    if node is None or _type_name(node) != "BinaryExpression":
        return False
    if _op_name(node) not in ("Add", "Subtract"):
        return False
    if _const_int(runner, node) is not None:
        return False
    left = getattr(node, "left", None)
    right = getattr(node, "right", None)
    if _const_int(runner, left) is not None and _const_int(runner, right) is not None:
        return False
    if _is_explicitly_extended(runner, left) and (
        _is_explicitly_extended(runner, right) or _const_int(runner, right) is not None
    ):
        return False
    if _is_explicitly_extended(runner, right) and _const_int(runner, left) is not None:
        return False
    width = int(getattr(getattr(node, "type", None), "bitWidth", 0) or 0)
    orig_lw = _orig_bit_width(left)
    orig_rw = _orig_bit_width(right)
    if width <= 0 or orig_lw <= 0 or orig_rw <= 0:
        return False
    # Only flag when the context width did not grow beyond the original
    # operands (e.g. (i_a + i_b) << 2 assigned to a 10-bit target is safe).
    return width <= max(orig_lw, orig_rw)


def rule_m24(runner):
    flagged = set()
    for body_nodes in runner.body_nodes.values():
        for node in body_nodes:
            name = _type_name(node)
            if name == "ConcatenationExpression":
                for operand in getattr(node, "operands", []) or []:
                    core = _unwrap_conversion(operand)
                    if _addsub_loss(runner, core):
                        if id(core) in flagged:
                            continue
                        flagged.add(id(core))
                        loc = runner._node_location(operand) or runner._node_location(node)
                        runner._add(
                            "M24",
                            loc,
                            "拼接操作数为自定宽上下文，内部加法/减法进位在拼接前被静默截断；"
                            "请先显式零扩展再加，并在拼接中保留进位位。",
                        )
            elif name == "BinaryExpression" and _op_name(node) in _RIGHT_SHIFT_OPS:
                left = _unwrap_conversion(getattr(node, "left", None))
                if _addsub_loss(runner, left):
                    if id(left) in flagged:
                        continue
                    flagged.add(id(left))
                    loc = runner._node_location(left) or runner._node_location(node)
                    runner._add(
                        "M24",
                        loc,
                        "右移左操作数内的加法/减法按操作数最大位宽自定宽求值，进位被截断；"
                        "请先显式扩展位宽再做右移。",
                    )
            elif name == "BinaryExpression" and _op_name(node) in _REL_COMPARE_OPS:
                for side in (getattr(node, "left", None), getattr(node, "right", None)):
                    core = _unwrap_conversion(side)
                    if not _addsub_loss(runner, core):
                        continue
                    # 仅对双非常量信号加减（如 (a + b) > thresh）发 review 提示，避开常见 cnt + 1 < DEPTH 误报
                    c_left = getattr(core, "left", None)
                    c_right = getattr(core, "right", None)
                    if _const_int(runner, c_left) is not None or _const_int(runner, c_right) is not None:
                        continue
                    if id(core) in flagged:
                        continue
                    flagged.add(id(core))
                    loc = runner._node_location(core) or runner._node_location(node)
                    runner._add(
                        "M24",
                        loc,
                        "大小比较操作数内的双信号加法/减法未扩展进位位，求和溢出时可能反转比较结果；"
                        "建议显式扩 1 位（如 `{1'b0, a} + {1'b0, b} > {1'b0, thresh}`）后比较。",
                        warning_level="info",
                        status="review",
                    )


# ---- M26: large unpacked array async read in combinational context ----------
def _attribute_is_distributed(runner, sym) -> bool:
    try:
        attrs = list(runner.comp.getAttributes(sym))
    except Exception:
        attrs = []
    for attr in attrs:
        if getattr(attr, "name", "") != "ram_style":
            continue
        value = getattr(attr, "value", None)
        text = str(value).lower()
        if "distributed" in text:
            return True
        match = re.search(r"'h([0-9a-fA-F]+)", text)
        if match:
            hex_text = match.group(1)
            if len(hex_text) % 2:
                hex_text = "0" + hex_text
            try:
                if b"distributed" in bytes.fromhex(hex_text).lower():
                    return True
            except ValueError:
                pass
    loc = runner._loc_of_symbol(sym)
    if loc is not None:
        path, line, _col = loc
        try:
            lines = Path(path).read_text(encoding="utf-8-sig", errors="replace").splitlines()
        except OSError:
            lines = []
        for idx in (line - 1, line - 2):
            if 0 <= idx < len(lines) and _DISTRIBUTED_RE.search(lines[idx]):
                return True
    return False


def _array_total_shape(runner, sym):
    """Return ``(total_depth, total_bits)`` across nested unpacked dimensions."""
    ct = runner._canonical_type(sym)
    if ct is None:
        return 0, 0
    if _type_name(ct) != "FixedSizeUnpackedArrayType":
        return 0, 0
    total_depth = 1
    elem = ct
    steps = 0
    while elem is not None and _type_name(elem) == "FixedSizeUnpackedArrayType" and steps < 16:
        steps += 1
        rng = getattr(elem, "range", None)
        depth = int(getattr(rng, "width", 0) or 0)
        if depth <= 0:
            try:
                depth = abs(int(getattr(rng, "left", 0)) - int(getattr(rng, "right", 0))) + 1
            except Exception:
                depth = 0
        if depth <= 0:
            return 0, 0
        total_depth *= depth
        nxt = getattr(elem, "elementType", None)
        if nxt is not None:
            nxt = getattr(nxt, "canonicalType", None) or nxt
        elem = nxt
    elem_bits = int(getattr(elem, "bitWidth", 0) or 0) if elem is not None else 0
    if elem_bits <= 0:
        return 0, 0
    return total_depth, total_depth * elem_bits


def _lhs_select_ids(runner, root):
    """Element-select nodes appearing on an assignment LHS are writes, not reads."""
    ids = set()
    for sub in runner._block_nodes(root):
        if _type_name(sub) != "AssignmentExpression":
            continue
        node = getattr(sub, "left", None)
        stack = [node]
        while stack:
            cur = stack.pop()
            if cur is None:
                continue
            cname = _type_name(cur)
            if cname == "ElementSelectExpression":
                ids.add(id(cur))
                stack.append(getattr(cur, "value", None))
            elif cname == "RangeSelectExpression":
                stack.append(getattr(cur, "value", None))
            elif cname == "ConcatenationExpression":
                for operand in getattr(cur, "operands", []) or []:
                    stack.append(operand)
            elif cname == "MemberAccessExpression":
                stack.append(getattr(cur, "value", None))
            elif cname == "ConversionExpression":
                stack.append(getattr(cur, "operand", None))
    return ids


def rule_m26(runner):
    for body_nodes in runner.body_nodes.values():
        big_arrays = {}
        for node in body_nodes:
            if _type_name(node) not in ("VariableSymbol", "NetSymbol"):
                continue
            depth, total_bits = _array_total_shape(runner, node)
            if depth <= 0 or total_bits <= 0:
                continue
            if not (total_bits >= 4096 or (depth >= 64 and total_bits >= 1024)):
                continue
            if _attribute_is_distributed(runner, node):
                continue
            big_arrays[runner._symbol_key(node)] = node

        if not big_arrays:
            continue
        roots = []
        for node in body_nodes:
            if _type_name(node) == "ContinuousAssignSymbol":
                roots.append(node)
            elif _type_name(node) == "ProceduralBlockSymbol":
                try:
                    if runner._is_combinational_proc(node):
                        roots.append(node)
                except Exception:
                    continue
        for root in roots:
            lhs_ids = _lhs_select_ids(runner, root)
            for sub in runner._block_nodes(root):
                if _type_name(sub) != "ElementSelectExpression":
                    continue
                if id(sub) in lhs_ids:
                    continue
                sym = _base_named_symbol(sub)
                if sym is None:
                    continue
                if runner._symbol_key(sym) not in big_arrays:
                    continue
                loc = runner._node_location(sub) or runner._node_location(root)
                runner._add(
                    "M26",
                    loc,
                    f"大容量未打包数组 '{getattr(sym, 'name', '')}' 在组合上下文中异步读取且未声明 "
                    'ram_style = "distributed"；可能退化为 LUTRAM/寄存器阵列，请改为 BRAM 流水读或加分布式 RAM 属性。',
                )


# ---- M27: bare interface port and cross-instance hierarchical reference -----
def rule_m27(runner):
    body_paths = set(runner.body_nodes.keys())
    for body_key, body_nodes in runner.body_nodes.items():
        for node in body_nodes:
            name = _type_name(node)
            if name == "InterfacePortSymbol":
                modport = getattr(node, "modport", None)
                if modport is None or not str(modport).strip():
                    loc = runner._loc_of_symbol(node)
                    runner._add(
                        "M27a",
                        loc,
                        f"接口端口 '{getattr(node, 'name', '')}' 未声明 modport；"
                        "请为接口端口绑定明确 modport，限制可见信号与方向。",
                    )
            elif name == "HierarchicalValueExpression":
                sym = getattr(node, "symbol", None)
                if sym is None:
                    continue
                sym_type = _type_name(sym)
                if sym_type in ("ModportPortSymbol", "EnumValueSymbol", "TypeSymbol"):
                    continue
                if "Field" in sym_type or "Member" in sym_type:
                    continue
                if sym_type not in ("VariableSymbol", "NetSymbol", "ParameterSymbol"):
                    continue
                ps = getattr(sym, "parentScope", None)
                ci = getattr(ps, "containingInstance", None) if ps is not None else None
                ci_path = getattr(ci, "hierarchicalPath", None)
                if ci_path is None:
                    continue
                ci_path = str(ci_path)
                if ci_path.startswith("$unit") or ci_path.startswith("$root"):
                    continue
                if ci_path not in body_paths:
                    continue
                if ci_path == str(body_key):
                    continue
                full_path = getattr(sym, "hierarchicalPath", None)
                display = str(full_path) if full_path else getattr(sym, "name", "")
                loc = runner._node_location(node)
                runner._add(
                    "M27b",
                    loc,
                    f"可综合 RTL 出现跨实例层次引用 '{display}'；"
                    "请通过显式端口连接传递信号，禁止跨越子实例边界访问内部信号。",
                )


# ---- M29: internal tristate / internal inout ports --------------------------
def _m29_is_stub_path(path: Path) -> bool:
    try:
        resolved = Path(path).resolve()
        return resolved.is_relative_to(_STUBS_DIR)
    except (AttributeError, OSError, ValueError):
        return False


def _m29_is_rtl_arch_path(path: Path) -> bool:
    try:
        parts = [p.lower() for p in Path(path).parts]
    except (OSError, ValueError):
        return False
    rtl_indices = [i for i, part in enumerate(parts) if part == "rtl"]
    if not rtl_indices:
        return False
    last_rtl = rtl_indices[-1]
    return last_rtl + 1 < len(parts) and parts[last_rtl + 1] == "arch"


def _m29_literal_has_z(node) -> bool:
    value = getattr(node, "value", None)
    if value is None:
        return False
    try:
        return int(value.countZs()) > 0
    except Exception:
        return False


_M29_SKIP_EQUALITY_OPS = {
    "WildcardEquality",
    "WildcardInequality",
    "CaseEquality",
    "CaseInequality",
}


def _m29_rhs_nodes(runner, rhs):
    """Walk an assignment RHS while skipping wildcard/case equality subtrees."""
    nodes = []
    try:
        from pyslang.ast import VisitAction
    except Exception:
        VisitAction = None

    def visit(node):
        nodes.append(node)
        if (
            VisitAction is not None
            and _type_name(node) == "BinaryExpression"
            and _op_name(node) in _M29_SKIP_EQUALITY_OPS
        ):
            return VisitAction.Skip
        return None

    try:
        rhs.visit(visit)
    except Exception:
        return runner._block_nodes(rhs)
    return nodes


def _m29_unique_top_name(runner):
    """Return the sole root top definition name, or None when ambiguous."""
    try:
        root = runner.comp.getRoot()
        top_instances = list(getattr(root, "topInstances", []) or [])
        if len(top_instances) != 1:
            return None
        inst = top_instances[0]
        body = getattr(inst, "body", None)
        if body is None:
            return None
        definition = getattr(body, "definition", None)
        name = (
            getattr(definition, "name", None)
            or getattr(body, "name", None)
            or getattr(inst, "name", None)
        )
        return str(name) if name else None
    except Exception:
        return None


def _m29_return_exprs(runner, body, body_nodes):
    """Collect ReturnStatement expressions in procedural and function bodies."""
    exprs = []
    seen = set()

    def add_expr(expr):
        if expr is None or id(expr) in seen:
            return
        seen.add(id(expr))
        exprs.append(expr)

    for node in body_nodes:
        if _type_name(node) == "ReturnStatement":
            add_expr(getattr(node, "expr", None))

    def walk_scope(scope):
        try:
            members = list(scope)
        except Exception:
            return
        for member in members:
            name = _type_name(member)
            if name in ("InstanceSymbol", "InstanceSymbolBase", "InstanceBodySymbol"):
                continue
            if name == "SubroutineSymbol":
                for sub in runner._block_nodes(member):
                    if _type_name(sub) == "ReturnStatement":
                        add_expr(getattr(sub, "expr", None))
                continue
            if getattr(member, "isScope", False):
                walk_scope(member)

    if body is not None:
        walk_scope(body)
    return exprs


def _m29_body_path(runner, body, body_nodes):
    if body is not None:
        loc = runner._location(getattr(body, "location", None))
        if loc is None:
            definition = getattr(body, "definition", None)
            if definition is not None:
                loc = runner._location(getattr(definition, "location", None))
        if loc is not None:
            return loc[0]
    for node in body_nodes:
        loc = runner._node_location(node) or runner._loc_of_symbol(node)
        if loc is not None:
            return loc[0]
    return None


def rule_m29(runner):
    manifest = runner.manifest if isinstance(runner.manifest, dict) else {}
    raw_top = manifest.get("top")
    manifest_top = (
        str(raw_top).strip()
        if isinstance(raw_top, str) and raw_top.strip()
        else None
    )
    fallback_top = None if manifest_top is not None else _m29_unique_top_name(runner)
    emitted = set()
    body_items = list(runner.body_nodes.items())
    bodies = runner.bodies if len(runner.bodies) == len(body_items) else None

    for idx, (_body_key, body_nodes) in enumerate(body_items):
        body = bodies[idx] if bodies is not None else None
        definition = getattr(body, "definition", None) if body is not None else None
        def_kind = str(getattr(definition, "definitionKind", "")).split(".")[-1]
        if def_kind and def_kind != "Module":
            continue
        def_name = str(
            getattr(definition, "name", "")
            or getattr(body, "name", "")
            or ""
        )
        if manifest_top is not None:
            if def_name == manifest_top:
                continue
        elif fallback_top is not None and def_name == fallback_top:
            continue

        src_path = _m29_body_path(runner, body, body_nodes)
        if src_path is not None and (
            _m29_is_stub_path(src_path) or _m29_is_rtl_arch_path(src_path)
        ):
            continue

        # A) internal sub-module inout ports
        for node in body_nodes:
            if _type_name(node) != "PortSymbol":
                continue
            if str(getattr(node, "direction", "")).split(".")[-1] != "InOut":
                continue
            loc = runner._loc_of_symbol(node) or runner._node_location(node)
            if loc is None:
                continue
            key = (loc[0], loc[1], loc[2], "inout")
            if key in emitted:
                continue
            emitted.add(key)
            port_name = getattr(node, "name", "") or "?"
            runner._add(
                "M29a",
                loc,
                f"内部子模块定义 '{def_name or '?'}' 使用 inout 双向端口 '{port_name}'；"
                "内部子模块禁止 inout，请拆分为单向 i/o/t 端口，"
                "并在顶层或 rtl/arch/ 唯一例化 IOBUF。",
            )

        # B) tristate Z literal driven from assignment RHS subtrees only
        rhs_roots = []
        seen_roots = set()
        for node in body_nodes:
            node_name = _type_name(node)
            if node_name == "ContinuousAssignSymbol":
                assignment = getattr(node, "assignment", None)
                rhs = getattr(assignment, "right", None) if assignment is not None else None
            elif node_name == "AssignmentExpression":
                rhs = getattr(node, "right", None)
            elif node_name in ("NetSymbol", "VariableSymbol"):
                rhs = getattr(node, "initializer", None)
            elif node_name == "ReturnStatement":
                rhs = getattr(node, "expr", None)
            else:
                continue
            if rhs is None or id(rhs) in seen_roots:
                continue
            seen_roots.add(id(rhs))
            rhs_roots.append(rhs)
        for rhs in _m29_return_exprs(runner, body, body_nodes):
            if id(rhs) in seen_roots:
                continue
            seen_roots.add(id(rhs))
            rhs_roots.append(rhs)
        for rhs in rhs_roots:
            for sub in _m29_rhs_nodes(runner, rhs):
                if _type_name(sub) not in (
                    "IntegerLiteral",
                    "UnbasedUnsizedIntegerLiteral",
                ):
                    continue
                if not _m29_literal_has_z(sub):
                    continue
                loc = runner._node_location(sub) or runner._node_location(rhs)
                if loc is None:
                    continue
                key = (loc[0], loc[1], loc[2], "tri")
                if key in emitted:
                    continue
                emitted.add(key)
                literal = str(getattr(sub, "value", "")) or "z"
                runner._add(
                    "M29b",
                    loc,
                    f"内部子模块定义 '{def_name or '?'}' 用三态字面量 {literal} 驱动赋值右值；"
                    "内部子模块禁止三态输出，请改为单向 o/t 端口，"
                    "并在顶层或 rtl/arch/ 唯一例化 IOBUF。",
                )


def run(runner):
    rule_m17(runner)
    rule_m21(runner)
    rule_m23(runner)
    rule_m24(runner)
    rule_m26(runner)
    rule_m27(runner)
    rule_m29(runner)
