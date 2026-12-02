# -*- coding: utf-8 -*-
"""常用拓扑库（首版）：声明式拓扑条目的加载、检索、闭式初值与 IR 实例化。

一个拓扑一个文件：``backend/topologies/<id>.json``（schema=``ads-agent-topology``、
``schema_version``=``0.1``）。条目把四件事写成可计算的数据：

* **长什么样** —— ``circuit``：``circuit_ir`` 的线性电路 IR，参数值可以写成数值、
  带单位字符串（"50 Ohm"、"1 nH"）或 ``{"var": "变量名"}``；
* **为什么这样工作** —— ``behavior``：直流/高频通路、陷波频率（``notch_at`` 表达式）、
  渐近斜率（``slope``），外加文字说明；
* **初值怎么取** —— ``seeds``：教材闭式公式（ast 白名单求值，不用 ``eval``）；
* **用的时候守什么护栏** —— ``guards``：固定取值的规则 + 涉及的元件。

Agent 按类别/标签/端口数/元件数/串联臂数检索（:func:`search`），取初值
（:func:`seed_values`），再用 :func:`instantiate` 得到严格符合 IR 契约的
``ads-agent-circuit-linear`` 0.1 字典（全部 SI 数值、通过 ``circuit_ir.validate_ir``）
交给求解器。

条目字段
--------
::

    {"schema": "ads-agent-topology", "schema_version": "0.1",
     "id": "notch.lc_series_shunt", "class": "notch", "name": "...", "summary": "...",
     "ports": 2, "tags": ["shunt", "notch", "lossless", "2-element"],
     "circuit": {...IR，params 的值可为 数值 | "1 nH" | {"var": "L1"}},
     "variables": {"L1": {"unit": "nH", "min": 1, "max": 1000, "log": True,
                          "default": 100, "snap": "E12", "role": "resonator"}},
     "seeds": [{"id": "f0", "when": ["f0", "Zch"], "defaults": {...}, "locals": {...},
                "assign": {"L1": "Zch/(2*pi*f0)"}, "note": "..."}],
     "behavior": {"dc_path": "through", "hf_path": "through", "checks": [...],
                  "notes": "..."},
     "guards": [{"rule": "shunt_high_impedance_in_band", "elements": ["L1", "C1"],
                 "unless": "notch_intended"}],
     "ads_build": {"instances": [{"name": "L1", "master": "ads_rflib:L",
                                  "params": {"L": "L1 nH"}}], "ports": "TermG"},
     "sources": ["Pozar, Microwave Engineering, 4th ed., 第 8 章"],
     "status": "draft"}

必填键：schema、schema_version、id、class、name、summary、ports、tags、circuit、
behavior、ads_build、sources、status；可选键：variables、seeds、guards；其余键一律拒绝。
``id`` 必须与文件名（去掉 ``.json``）一致。

约定
----
* **元件角色** ``circuit.elements[*].role``：说明性文字；``"through"`` 专指把端口与网络
  相连的直通导线（用 1 mΩ 电阻表达），不计入元件数、不算串联臂，:func:`instantiate`
  输出时去掉。二端口条目必须有 P1→P2 通路，否则 S21 恒为 0。
* **元件数**（``n_elements``）= 不含直通导线的元件个数；**串联臂数**（``n_series``）=
  P1→P2 最短通路上的非直通元件数（三端器件算 1）。两者都由电路图算出。
* **通路取值**：``through``（该极限下 |S21| 接近 1）、``blocked``（|S21| 接近 0 且输入
  呈开路状，S11 接近 +1）、``shunt_short``（|S21| 接近 0 且输入被对地短路，S11 接近 −1）。
  单端口条目只看 S11 判据。``behavior.dc_path/hf_path`` 是描述；``behavior.checks`` 是
  交给求解器逐条验证的项，只写有把握的。
* **斜率符号**：``db_per_dec = d(20·log10|S21|)/d(log10 f)``，即波特图幅频斜率
  （频率升高时幅度下降为负）：低通的高频侧为 −20/−40/−60，高频通路的低频侧为 +20/+40/+60。
* **单位**：条目里 ``variables[*].unit`` 给出变量的自身单位，min/max/default 与
  :func:`seed_values` 的返回值、:func:`instantiate` 的 ``values`` 都用这个单位；
  带单位字符串按参数量纲解析成 SI；IR 输出一律 SI。
* **表达式**：只允许变量名、seed 的 ``when``/``defaults``/``locals`` 名、常量 ``pi``，
  四则运算与乘方，以及 sqrt/log10/log/exp/abs/min/max；用 ast 白名单求值。
  同一 seed 里 ``assign`` 靠前的变量可被靠后的表达式引用（SI 值）；未在本次 assign
  里的变量取默认值。``locals`` 是只在本 seed 内可见的中间量（SI 值，不返回）；
  ``defaults`` 是可省略的上下文名及其默认值（SI）。
* **上下文**一律 SI：频率 Hz、阻抗 Ω、电流 A、电压 V、衰减 dB。

依赖：只用标准库。``circuit_ir`` 只读引用（取元件注册表、做 IR 校验），本模块不改写它。
"""

from __future__ import annotations

import ast
import copy
import json
import math
import os
import re
from collections import deque

__all__ = [
    "TopologyError", "CLASSES", "RULES", "CHECK_TYPES", "PATH_VALUES",
    "PHASE_TRENDS", "PHASE_BANDS", "SLOPE_DB_PER_DEC", "SERIES",
    "load_library", "list_entries", "search", "get", "seed_values", "instantiate",
    "snap_value", "behavior_checks", "entry_summary", "element_count", "series_count",
    "evaluate_expression", "LIBRARY_DIR",
]

SCHEMA = "ads-agent-topology"
SCHEMA_VERSION = "0.1"
IR_SCHEMA = "ads-agent-circuit-linear"
IR_SCHEMA_VERSION = "0.1"

#: 默认拓扑库目录（与本模块同级的 topologies/）
LIBRARY_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "topologies")

#: class 取值（顺序即列表输出的分组顺序）
CLASSES = ("section", "matching", "filter", "attenuator", "notch", "feed",
           "amplifier", "interstage")
#: guards 的 rule 取值
RULES = ("dc_path_continuity", "shunt_high_impedance_in_band", "series_low_impedance_in_band",
         "feed_resonance_below_band", "stability_k_gt_1", "element_count",
         "self_resonance_above_band")
#: behavior.checks 的 type 取值
CHECK_TYPES = ("dc_path", "hf_path", "notch_at", "slope", "phase_trend",
               "s21_min_db", "s21_max_db", "s11_max_db", "gd_flatness_ns", "k_min")
#: dc_path / hf_path 的取值
PATH_VALUES = ("through", "blocked", "shunt_short")
#: phase_trend 的期望趋势取值
PHASE_TRENDS = ("lag", "lead", "flat")
#: phase_trend 的频段区域取值（默认 mid = 特征频率附近）
PHASE_BANDS = ("low", "mid", "high", "full")
#: slope 的渐近斜率取值
SLOPE_DB_PER_DEC = (0, 20, -20, 40, -40, 60, -60, 80, -80, 100, -100)
STATUSES = ("draft", "verified")

#: 直通导线的元件角色（用 1 mΩ 电阻表达，不计元件数）
THROUGH_ROLE = "through"

#: 首版拓扑条目支持的元件类型（S1P/S2P/VCCS 暂不做成拓扑）
SUPPORTED_KINDS = ("R", "L", "C", "TLIN", "FET3", "BJT3")

#: 元件参数 → 量纲（键名在 SUPPORTED_KINDS 内唯一）
PARAM_QUANTITY = {
    "R": "resistance", "Z0": "resistance", "rpi": "resistance",
    "L": "inductance",
    "C": "capacitance", "cgs": "capacitance", "cgd": "capacitance",
    "cds": "capacitance", "cpi": "capacitance", "cmu": "capacitance",
    "gm": "conductance", "gds": "conductance", "gce": "conductance",
    "F": "frequency", "E": "angle", "tau": "time", "A": "attenuation",
}

#: 各量纲允许的单位写法（键为小写归一后的记号）→ 相对 SI 基本单位的倍率
_UNITS = {
    "resistance": {"ohm": 1.0, "mohm": 1e-3, "uohm": 1e-6, "kohm": 1e3},
    "inductance": {"h": 1.0, "mh": 1e-3, "uh": 1e-6, "nh": 1e-9, "ph": 1e-12},
    "capacitance": {"f": 1.0, "mf": 1e-3, "uf": 1e-6, "nf": 1e-9, "pf": 1e-12, "ff": 1e-15},
    "conductance": {"s": 1.0, "ms": 1e-3, "us": 1e-6, "ns": 1e-9, "ps": 1e-12},
    "frequency": {"hz": 1.0, "khz": 1e3, "mhz": 1e6, "ghz": 1e9, "thz": 1e12},
    "angle": {"deg": 1.0, "rad": 57.29577951308232},
    "time": {"s": 1.0, "ms": 1e-3, "us": 1e-6, "ns": 1e-9, "ps": 1e-12},
    "attenuation": {"db": 1.0},
}

# ---------------------------------------------------------------------------
# IEC 60063 的 E 系列标准值（尾数部分，范围 [1, 10)）
# ---------------------------------------------------------------------------
_E96_MANTISSA = (
    1.00, 1.02, 1.05, 1.07, 1.10, 1.13, 1.15, 1.18, 1.21, 1.24, 1.27, 1.30,
    1.33, 1.37, 1.40, 1.43, 1.47, 1.50, 1.54, 1.58, 1.62, 1.65, 1.69, 1.74,
    1.78, 1.82, 1.87, 1.91, 1.96, 2.00, 2.05, 2.10, 2.15, 2.21, 2.26, 2.32,
    2.37, 2.43, 2.49, 2.55, 2.61, 2.67, 2.74, 2.80, 2.87, 2.94, 3.01, 3.09,
    3.16, 3.24, 3.32, 3.40, 3.48, 3.57, 3.65, 3.74, 3.83, 3.92, 4.02, 4.12,
    4.22, 4.32, 4.42, 4.53, 4.64, 4.75, 4.87, 4.99, 5.11, 5.23, 5.36, 5.49,
    5.62, 5.76, 5.90, 6.04, 6.19, 6.34, 6.49, 6.65, 6.81, 6.98, 7.15, 7.32,
    7.50, 7.68, 7.87, 8.06, 8.25, 8.45, 8.66, 8.87, 9.09, 9.31, 9.53, 9.76,
)
E_SERIES = {
    "E6": (1.0, 1.5, 2.2, 3.3, 4.7, 6.8),
    "E12": (1.0, 1.2, 1.5, 1.8, 2.2, 2.7, 3.3, 3.9, 4.7, 5.6, 6.8, 8.2),
    "E24": (1.0, 1.1, 1.2, 1.3, 1.5, 1.6, 1.8, 2.0, 2.2, 2.4, 2.7, 3.0,
            3.3, 3.6, 3.9, 4.3, 4.7, 5.1, 5.6, 6.2, 6.8, 7.5, 8.2, 9.1),
    "E48": _E96_MANTISSA[::2],
    "E96": _E96_MANTISSA,
    # E192 按 IEC 60063 规则生成：100·10^(k/192) 取整（与 rfcalc.standard_value 同口径）
    "E192": tuple(round(100.0 * 10.0 ** (k / 192.0)) / 100.0 for k in range(192)),
}
SERIES = tuple(E_SERIES)

# ---------------------------------------------------------------------------
# 表达式白名单
# ---------------------------------------------------------------------------
FUNCTIONS = {"sqrt": math.sqrt, "log10": math.log10, "log": math.log, "exp": math.exp,
             "abs": abs, "min": min, "max": max}
_EXPR_MAX_LEN = 400

_REQUIRED_KEYS = ("schema", "schema_version", "id", "class", "name", "summary", "ports",
                  "tags", "circuit", "behavior", "ads_build", "sources", "status")
_OPTIONAL_KEYS = ("variables", "seeds", "guards")

_ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)*$")
_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")
_LABEL_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_TAG_RE = re.compile(r"^[a-z0-9]+(?:[-_][a-z0-9]+)*$")
_MASTER_RE = re.compile(r"^[A-Za-z0-9_\-]+:[A-Za-z0-9_\-]+$")
_NUMBER_RE = re.compile(r"^\s*([+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)\s*(.*?)\s*$")

_CIRCUIT_IR = None            # circuit_ir 模块的延迟导入缓存
_CACHE = {}                   # 库目录绝对路径 → (目录签名, {id: entry})
_LEARNED_CACHE = {}           # 学习拓扑目录绝对路径 → (目录签名, {id: entry}, {id: fname})
_SOURCE = {}                  # 条目 id → 来源文件名（报错定位用）


class TopologyError(ValueError):
    """拓扑库用不了（条目不合格、参数不合法、上下文缺项……）。

    ``reason`` 机器可读；``file``、``field`` 指出出错的条目文件与字段（运行期错误
    没有 field 时为 ``None``）。``str(e)`` 是带定位的可读文案。
    """

    def __init__(self, message: str, reason: str = "bad_entry", file=None, field=None):
        super().__init__(message)
        self.reason = reason
        self.file = file
        self.field = field


def _err(fname, field, message, reason):
    where = f"{fname}: " if fname else ""
    if field is not None:
        where += f"{field}: "
    return TopologyError(where + message, reason, fname, field)


# ---------------------------------------------------------------------------
# circuit_ir（只读引用）与数值/单位工具
# ---------------------------------------------------------------------------
def _ir_module():
    """延迟导入 ``circuit_ir``（backend 目录在 sys.path 上，或作为包成员）。"""
    global _CIRCUIT_IR
    if _CIRCUIT_IR is None:
        try:
            import circuit_ir as module
        except ImportError:
            try:
                from . import circuit_ir as module  # noqa: F401
            except (ImportError, ValueError, SystemError):
                raise TopologyError(
                    "topology_lib 需要 backend/circuit_ir.py（IR 契约与校验器），当前无法导入",
                    "missing_dependency") from None
        _CIRCUIT_IR = module
    return _CIRCUIT_IR


def _is_number(value) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except (OverflowError, TypeError):
        return False


def _norm_unit(text) -> str:
    text = str(text).strip()
    for src, dst in (("\u00b5", "u"), ("\u03bc", "u"), ("\u03a9", "ohm"),
                     ("\u2126", "ohm"), ("\u00b0", "deg")):
        text = text.replace(src, dst)
    return text.lower()


def _unit_factor(quantity, unit):
    """单位记号 → 相对 SI 基本单位的倍率；不认识返回 None。"""
    if not isinstance(unit, str):
        return None
    return _UNITS.get(quantity, {}).get(_norm_unit(unit))


def _unit_list(quantity) -> str:
    return "/".join(sorted(_UNITS.get(quantity, {})))


def _parse_quantity(text, quantity, fname, where) -> float:
    """带单位字符串 → SI 数值（按参数量纲解释；不带单位 = 基本单位）。"""
    match = _NUMBER_RE.match(text) if isinstance(text, str) else None
    if not match:
        raise _err(fname, where, f"参数值 {text!r} 不是数值加单位（如 \"1 nH\"、\"50 Ohm\"）",
                   "bad_value")
    factor = _unit_factor(quantity, match.group(2) or _base_unit(quantity))
    if factor is None:
        raise _err(fname, where,
                   f"单位 {match.group(2)!r} 不是{quantity}的合法单位；可用：{_unit_list(quantity)}",
                   "unknown_unit")
    value = float(match.group(1)) * factor
    if not math.isfinite(value):
        raise _err(fname, where, f"参数值 {text!r} 超出有限数范围", "bad_value")
    return value


def _base_unit(quantity) -> str:
    return {"resistance": "ohm", "inductance": "h", "capacitance": "f", "conductance": "s",
            "frequency": "hz", "angle": "deg", "time": "s", "attenuation": "db"}[quantity]


def _check_unit_value(raw, quantity, fname, where):
    """电路参数的常量写法：数值或带单位字符串；返回 SI 数值。"""
    if _is_number(raw):
        return float(raw)
    if isinstance(raw, str):
        return _parse_quantity(raw, quantity, fname, where)
    raise _err(fname, where, f"参数值只能是数值、带单位字符串或 {{\"var\": ...}}，实际 {raw!r}",
               "bad_value")


# ---------------------------------------------------------------------------
# 表达式：ast 白名单
# ---------------------------------------------------------------------------
def _check_expression(expr, allowed, where, fname):
    """语法与白名单检查；返回表达式引用的名字集合。"""
    if not isinstance(expr, str) or not expr.strip():
        raise _err(fname, where, "表达式必须是非空字符串", "bad_expr")
    if len(expr) > _EXPR_MAX_LEN:
        raise _err(fname, where, f"表达式过长（>{_EXPR_MAX_LEN} 字符）", "bad_expr")
    try:
        tree = ast.parse(expr, mode="eval")
    except (SyntaxError, ValueError, MemoryError, RecursionError) as exc:
        raise _err(fname, where, f"表达式 {expr!r} 无法解析：{exc}", "bad_expr") from None
    used = set()
    _check_node(tree.body, allowed, where, fname, used)
    return used


def _check_node(node, allowed, where, fname, used):
    if isinstance(node, ast.Constant):
        if isinstance(node.value, bool) or not isinstance(node.value, (int, float)):
            raise _err(fname, where, "表达式里只能是数值常量", "bad_expr")
    elif isinstance(node, ast.Name):
        if not isinstance(node.ctx, ast.Load) or node.id not in allowed:
            raise _err(fname, where, f"表达式引用了未定义的名字 {node.id!r}", "unknown_name")
        used.add(node.id)
    elif isinstance(node, ast.UnaryOp):
        if not isinstance(node.op, (ast.UAdd, ast.USub)):
            raise _err(fname, where, "表达式里不允许这个一元运算符", "bad_expr")
        _check_node(node.operand, allowed, where, fname, used)
    elif isinstance(node, ast.BinOp):
        if not isinstance(node.op, (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Pow)):
            raise _err(fname, where, "表达式里不允许这个运算符", "bad_expr")
        _check_node(node.left, allowed, where, fname, used)
        _check_node(node.right, allowed, where, fname, used)
    elif isinstance(node, ast.Call):
        if not isinstance(node.func, ast.Name) or node.func.id not in FUNCTIONS:
            raise _err(fname, where,
                       f"表达式只允许调用 {'/'.join(FUNCTIONS)}", "bad_expr")
        if node.keywords:
            raise _err(fname, where, "表达式里的函数调用不允许关键字参数", "bad_expr")
        for arg in node.args:
            _check_node(arg, allowed, where, fname, used)
    else:
        raise _err(fname, where, f"表达式里有不允许的语法（{type(node).__name__}）", "bad_expr")


def _real(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TopologyError("表达式结果是布尔值或非数值", "expr_failed")
    try:
        if not math.isfinite(value):
            raise TopologyError("表达式结果超出有限数范围", "expr_failed")
    except OverflowError:
        raise TopologyError("表达式结果超出有限数范围", "expr_failed") from None
    return value


def _eval_node(node, names):
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        try:
            return names[node.id]
        except KeyError:
            raise TopologyError(f"表达式引用了未提供的名字 {node.id!r}", "unknown_name") from None
    if isinstance(node, ast.UnaryOp):
        value = _real(_eval_node(node.operand, names))
        return value if isinstance(node.op, ast.UAdd) else -value
    if isinstance(node, ast.BinOp):
        left = _real(_eval_node(node.left, names))
        right = _real(_eval_node(node.right, names))
        op = node.op
        try:
            if isinstance(op, ast.Add):
                out = left + right
            elif isinstance(op, ast.Sub):
                out = left - right
            elif isinstance(op, ast.Mult):
                out = left * right
            elif isinstance(op, ast.Div):
                out = left / right
            elif isinstance(op, ast.Pow):
                out = math.pow(left, right)
            else:
                raise TopologyError("表达式里有不允许的运算符", "bad_expr")
        except ZeroDivisionError:
            raise TopologyError("表达式除以零", "expr_failed") from None
        except (OverflowError, ValueError) as exc:
            raise TopologyError(f"表达式求值失败：{exc}", "expr_failed") from None
        return _real(out)
    if isinstance(node, ast.Call):
        args = [_real(_eval_node(arg, names)) for arg in node.args]
        try:
            return _real(FUNCTIONS[node.func.id](*args))
        except (ValueError, OverflowError, ZeroDivisionError, TypeError) as exc:
            raise TopologyError(f"表达式求值失败：{type(exc).__name__}: {exc}",
                                "expr_failed") from None
    raise TopologyError("表达式里有不允许的语法", "bad_expr")


def evaluate_expression(expr, names):
    """在白名单内求值：``names`` 是 {名字: 数值}（SI），``pi`` 内置。

    供求解器算 ``notch_at`` 的频率；语法或名字不合法、结果不是有限数时抛 ``TopologyError``。
    """
    _check_expression(expr, set(names or {}) | {"pi"}, "<expression>", None)
    names = dict(names or {})
    names.setdefault("pi", math.pi)
    try:
        tree = ast.parse(expr, mode="eval")
    except (SyntaxError, ValueError):                              # pragma: no cover
        raise TopologyError(f"表达式 {expr!r} 无法解析", "bad_expr") from None
    return _real(_eval_node(tree.body, names))


# ---------------------------------------------------------------------------
# 条目校验
# ---------------------------------------------------------------------------
def _fail_type(fname, where, what):
    raise _err(fname, where, f"{what}类型不对", "bad_type")


def _require_object(value, fname, where, what):
    if not isinstance(value, dict):
        _fail_type(fname, where, what)
    return value


def _require_list(value, fname, where, what):
    if not isinstance(value, list):
        _fail_type(fname, where, what)
    return value


def _node_ok(node) -> bool:
    return isinstance(node, str) and bool(node) and not any(ch.isspace() for ch in node)


def _validate_scalars(data, fname):
    if data["schema"] != SCHEMA:
        raise _err(fname, "schema", f"schema 必须是 {SCHEMA!r}，实际 {data['schema']!r}",
                   "bad_value")
    if data["schema_version"] != SCHEMA_VERSION:
        raise _err(fname, "schema_version",
                   f"schema_version 必须是 {SCHEMA_VERSION!r}，实际 {data['schema_version']!r}",
                   "bad_value")
    entry_id = data["id"]
    if not isinstance(entry_id, str) or not _ID_RE.match(entry_id) or len(entry_id) > 64:
        raise _err(fname, "id",
                   f"id 必须是字母数字下划线的标识符（可带一级点号前缀），实际 {entry_id!r}",
                   "bad_value")
    stem = os.path.splitext(fname)[0]
    if entry_id != stem:
        raise _err(fname, "id", f"id {entry_id!r} 必须与文件名一致（期望 {stem}.json）",
                   "id_mismatch")
    if data["class"] not in CLASSES:
        raise _err(fname, "class", f"class 只能是 {CLASSES} 之一，实际 {data['class']!r}",
                   "unknown_class")
    for key, limit in (("name", 80), ("summary", 300)):
        text = data[key]
        if not isinstance(text, str) or not text.strip() or len(text) > limit:
            raise _err(fname, key, f"{key} 必须是非空字符串（≤{limit} 字），实际 {text!r}",
                       "bad_value")
    ports = data["ports"]
    if isinstance(ports, bool) or not isinstance(ports, int) or ports not in (1, 2):
        raise _err(fname, "ports", f"ports 只能是 1（单端口）或 2，实际 {ports!r}", "bad_value")
    tags = _require_list(data["tags"], fname, "tags", "tags")
    if not tags:
        raise _err(fname, "tags", "tags 不能为空（至少一个标签）", "bad_value")
    for k, tag in enumerate(tags):
        if not isinstance(tag, str) or not _TAG_RE.match(tag):
            raise _err(fname, f"tags[{k}]",
                       f"标签必须是小写字母数字，用连字符或下划线分隔（如 lossless、2-element、"
                       f"dc_feed），实际 {tag!r}",
                       "bad_value")
    if len(set(tags)) != len(tags):
        raise _err(fname, "tags", "tags 里有重复标签", "bad_value")
    sources = _require_list(data["sources"], fname, "sources", "sources")
    if not sources or any(not isinstance(s, str) or not s.strip() for s in sources):
        raise _err(fname, "sources", "sources 必须是非空字符串列表（至少一条出处）", "bad_value")
    if data["status"] not in STATUSES:
        raise _err(fname, "status", f"status 只能是 {STATUSES} 之一，实际 {data['status']!r}",
                   "bad_value")


def _validate_circuit(entry, fname):
    """电路模板的结构检查；返回 (端口节点列表, 元件 id 列表, 变量引用列表)。"""
    circuit = _require_object(entry["circuit"], fname, "circuit", "circuit")
    unknown = sorted(set(circuit) - {"schema", "schema_version", "ports", "elements"})
    if unknown:
        raise _err(fname, "circuit", f"circuit 里有不认识的键 {unknown}", "unknown_field")
    if "schema" in circuit and circuit["schema"] != IR_SCHEMA:
        raise _err(fname, "circuit.schema", f"circuit.schema 必须是 {IR_SCHEMA!r}", "bad_value")
    if "schema_version" in circuit and circuit["schema_version"] != IR_SCHEMA_VERSION:
        raise _err(fname, "circuit.schema_version",
                   f"circuit.schema_version 必须是 {IR_SCHEMA_VERSION!r}", "bad_value")
    ports = _require_list(circuit.get("ports"), fname, "circuit.ports", "circuit.ports")
    if not ports or len(ports) != entry["ports"]:
        raise _err(fname, "circuit.ports",
                   f"circuit 有 {len(ports)} 个端口，与 ports 字段（{entry['ports']}）不一致",
                   "bad_value")
    port_nodes = []
    for k, port in enumerate(ports):
        where = f"circuit.ports[{k}]"
        _require_object(port, fname, where, "端口")
        unknown = sorted(set(port) - {"num", "node", "z0"})
        if unknown:
            raise _err(fname, where, f"端口里有不认识的键 {unknown}", "unknown_field")
        num = port.get("num")
        if isinstance(num, bool) or not isinstance(num, int) or num != k + 1:
            raise _err(fname, where + ".num",
                       f"端口 num 必须从 1 连续编号，第 {k} 项应为 {k + 1}，实际 {num!r}",
                       "bad_value")
        node = port.get("node")
        if not _node_ok(node):
            raise _err(fname, where + ".node", f"端口节点名非法：{node!r}", "bad_value")
        if "z0" in port:
            _check_unit_value(port["z0"], "resistance", fname, where + ".z0")
        port_nodes.append(node)
    if len(set(port_nodes)) != len(port_nodes):
        raise _err(fname, "circuit.ports", "两个端口接在同一节点上（端口被短接）", "bad_value")
    elements = _require_list(circuit.get("elements"), fname, "circuit.elements",
                             "circuit.elements")
    if not elements:
        raise _err(fname, "circuit.elements", "circuit.elements 不能为空", "bad_value")
    ir = _ir_module()
    ids, refs = [], []
    for k, el in enumerate(elements):
        where = f"circuit.elements[{k}]"
        _require_object(el, fname, where, "元件")
        unknown = sorted(set(el) - {"id", "kind", "role", "nodes", "params"})
        if unknown:
            raise _err(fname, where, f"元件里有不认识的键 {unknown}", "unknown_field")
        eid = el.get("id")
        if not isinstance(eid, str) or not _NAME_RE.match(eid):
            raise _err(fname, where + ".id", f"元件 id 必须是标识符，实际 {eid!r}", "bad_value")
        if eid in ids:
            raise _err(fname, where + ".id", f"元件 id {eid!r} 重复", "bad_value")
        ids.append(eid)
        role = el.get("role")
        if role is not None and (not isinstance(role, str) or not _LABEL_RE.match(role)):
            raise _err(fname, where + ".role", f"元件角色必须是 snake_case 标识符，实际 {role!r}",
                       "bad_value")
        kind = el.get("kind")
        if kind not in SUPPORTED_KINDS:
            raise _err(fname, where + ".kind",
                       f"首版拓扑条目只支持 {SUPPORTED_KINDS}，实际 {kind!r}", "bad_value")
        nodes = _require_list(el.get("nodes"), fname, where + ".nodes", "nodes")
        terminals = ir.KINDS[kind]["terminals"]
        allowed = terminals if isinstance(terminals, tuple) else (terminals,)
        if len(nodes) not in allowed:
            raise _err(fname, where + ".nodes",
                       f"{kind} 需要 {' 或 '.join(map(str, allowed))} 个节点"
                       f"（{', '.join(ir.KINDS[kind]['nodes'])}），实际 {len(nodes)} 个",
                       "bad_value")
        for j, node in enumerate(nodes):
            if not _node_ok(node):
                raise _err(fname, f"{where}.nodes[{j}]", f"节点名非法：{node!r}", "bad_value")
        params = el.get("params")
        if params is None:
            params = {}
        _require_object(params, fname, where + ".params", "params")
        known = {param.name for param in ir.KINDS[kind]["params"]}
        for key, raw in params.items():
            pwhere = f"{where}.params.{key}"
            if key not in known:
                raise _err(fname, pwhere, f"{kind} 没有参数 {key!r}；可用：{', '.join(sorted(known))}",
                           "bad_value")
            quantity = PARAM_QUANTITY.get(key)
            if quantity is None:
                raise _err(fname, pwhere, f"参数 {key} 不能写成拓扑变量", "bad_value")
            if isinstance(raw, dict):
                if set(raw) != {"var"} or not isinstance(raw["var"], str) \
                        or not _NAME_RE.match(raw["var"]):
                    raise _err(fname, pwhere,
                               f"变量引用必须写成 {{\"var\": \"变量名\"}}，实际 {raw!r}", "bad_value")
                rule = next(param.rule for param in ir.KINDS[kind]["params"]
                            if param.name == key)
                refs.append((raw["var"], quantity, rule, pwhere))
            else:
                _check_unit_value(raw, quantity, fname, pwhere)
    return port_nodes, ids, refs


def _validate_variables(entry, refs, fname):
    variables = entry.get("variables")
    if variables is None:
        variables = {}
        entry["variables"] = variables
    _require_object(variables, fname, "variables", "variables")
    info = {}                                  # 变量名 → [量纲, IR 参数规则, 首个引用位置]
    for name, quantity, rule, where in refs:
        if name in info and info[name][0] != quantity:
            raise _err(fname, where, f"变量 {name!r} 同时被不同量纲的参数引用", "bad_value")
        info.setdefault(name, [quantity, rule, where])
    for name, (_quantity, _rule, where) in info.items():
        if name not in variables:
            raise _err(fname, where, f"电路引用了未定义的变量 {name!r}", "unknown_var")
    for name, spec in variables.items():
        where = f"variables.{name}"
        if not _NAME_RE.match(name) or name in FUNCTIONS or name == "pi":
            raise _err(fname, where, f"变量名 {name!r} 不合法（不能是函数名或 pi）", "bad_value")
        if name not in info:
            raise _err(fname, where, "变量没有被电路里的任何参数引用", "unused_var")
        quantity, rule, _where = info[name]
        _require_object(spec, fname, where, "变量定义")
        unknown = sorted(set(spec) - {"unit", "min", "max", "log", "default", "snap", "role"})
        if unknown:
            raise _err(fname, where, f"变量定义里有不认识的键 {unknown}", "unknown_field")
        for key in ("unit", "min", "max", "default"):
            if key not in spec:
                raise _err(fname, where, f"变量定义缺少必填键 {key}", "missing_field")
        factor = _unit_factor(quantity, spec["unit"])
        if factor is None:
            raise _err(fname, where + ".unit",
                       f"单位 {spec['unit']!r} 不是 {quantity} 的合法单位；可用：{_unit_list(quantity)}",
                       "unknown_unit")
        numbers = {}
        for key in ("min", "max", "default"):
            if not _is_number(spec[key]):
                raise _err(fname, f"{where}.{key}", f"{key} 必须是有限数值，实际 {spec[key]!r}",
                           "bad_value")
            numbers[key] = float(spec[key])
        low, high, default = numbers["min"], numbers["max"], numbers["default"]
        if low < 0 or high < low:
            raise _err(fname, where, f"变量范围不合法：min={low:g}、max={high:g}（需 0 ≤ min ≤ max）",
                       "bad_value")
        if rule == "pos" and low <= 0:
            raise _err(fname, where + ".min", f"这个参数必须 > 0，min 也必须 > 0，实际 {low:g}",
                       "bad_value")
        if not low <= default <= high:
            raise _err(fname, where + ".default",
                       f"default={default:g} 必须落在 [min, max] = [{low:g}, {high:g}] 内",
                       "bad_value")
        log = spec.get("log", False)
        if not isinstance(log, bool):
            raise _err(fname, where + ".log", f"log 必须是布尔值，实际 {log!r}", "bad_value")
        snap = spec.get("snap")
        if snap is not None and (not isinstance(snap, str) or snap.upper() not in E_SERIES):
            raise _err(fname, where + ".snap",
                       f"snap 只能是 {SERIES} 之一，实际 {snap!r}", "bad_value")
        role = spec.get("role")
        if role is not None and (not isinstance(role, str) or not role.strip()):
            raise _err(fname, where + ".role", f"role 必须是非空字符串，实际 {role!r}", "bad_value")


def _validate_seeds(entry, fname):
    seeds = entry.get("seeds")
    if seeds is None:
        seeds = []
        entry["seeds"] = seeds
    _require_list(seeds, fname, "seeds", "seeds")
    variables = entry.get("variables") or {}
    seen = set()
    for k, seed in enumerate(seeds):
        where = f"seeds[{k}]"
        _require_object(seed, fname, where, "seed")
        unknown = sorted(set(seed) - {"id", "when", "defaults", "locals", "assign", "note"})
        if unknown:
            raise _err(fname, where, f"seed 里有不认识的键 {unknown}", "unknown_field")
        sid = seed.get("id")
        if not isinstance(sid, str) or not _LABEL_RE.match(sid):
            raise _err(fname, where + ".id", f"seed id 必须是 snake_case 标识符，实际 {sid!r}",
                       "bad_value")
        if sid in seen:
            raise _err(fname, where + ".id", f"seed id {sid!r} 重复", "bad_value")
        seen.add(sid)
        when = seed.get("when", [])
        if when is None:
            when = []
        _require_list(when, fname, where + ".when", "when")
        defaults = seed.get("defaults", {})
        if defaults is None:
            defaults = {}
        _require_object(defaults, fname, where + ".defaults", "defaults")
        locals_ = seed.get("locals", {})
        if locals_ is None:
            locals_ = {}
        _require_object(locals_, fname, where + ".locals", "locals")
        reserved = set(variables) | set(FUNCTIONS) | {"pi"}
        for name in when:
            if not _NAME_RE.match(name):
                raise _err(fname, where + ".when", f"上下文名必须是标识符，实际 {name!r}",
                           "bad_value")
            if name in reserved:
                raise _err(fname, where + ".when",
                           f"上下文名 {name!r} 与变量名、函数名或 pi 重名", "bad_value")
        for name, value in defaults.items():
            if not _NAME_RE.match(name) or name in reserved or name in when:
                raise _err(fname, where + ".defaults",
                           f"defaults 的名字 {name!r} 不合法或与 when/变量名重名", "bad_value")
            if not _is_number(value):
                raise _err(fname, f"{where}.defaults.{name}",
                           f"defaults 的值必须是有限数值（SI），实际 {value!r}", "bad_value")
        assign = seed.get("assign")
        _require_object(assign, fname, where + ".assign", "assign")
        if not assign:
            raise _err(fname, where + ".assign", "assign 不能为空", "bad_value")
        allowed = reserved | set(when) | set(defaults)
        for name, expr in locals_.items():
            if not _NAME_RE.match(name) or name in allowed:
                raise _err(fname, where + ".locals",
                           f"locals 的名字 {name!r} 不合法或与已有名字重名", "bad_value")
            _check_expression(expr, allowed, f"{where}.locals.{name}", fname)
            allowed.add(name)
        for name, expr in assign.items():
            if name not in variables:
                raise _err(fname, f"{where}.assign",
                           f"assign 的目标 {name!r} 不是条目变量", "unknown_var")
            _check_expression(expr, allowed, f"{where}.assign.{name}", fname)
            allowed.add(name)
        note = seed.get("note")
        if note is not None and (not isinstance(note, str) or not note.strip()):
            raise _err(fname, where + ".note", "note 必须是非空字符串", "bad_value")


def _check_band_freq(raw, fname, where):
    """检查项的频率边界：带单位字符串（如 "1 GHz"），必须为正；返回 Hz 数值。"""
    if not isinstance(raw, str) or not raw.strip():
        raise _err(fname, where, f"频率边界 {raw!r} 必须是带单位的正数字符串（如 \"1 GHz\"）",
                   "bad_value")
    hz = _parse_quantity(raw, "frequency", fname, where)
    if not hz > 0:
        raise _err(fname, where, f"频率边界 {raw!r} 必须为正，实际解析为 {hz!r} Hz", "bad_value")
    return hz


def _check_limit_value(check, fname, where, positive=False):
    """检查项的数值边界：有限实数（不接受布尔）；positive 时必须严格为正。"""
    value = check["value"]
    if isinstance(value, bool) or not _is_number(value):
        raise _err(fname, where + ".value", f"value 必须是有限数值，实际 {value!r}", "bad_value")
    if positive and value <= 0:
        raise _err(fname, where + ".value", f"value 必须为正数，实际 {value!r}", "bad_value")
    return float(value)


def _validate_behavior(entry, fname):
    behavior = _require_object(entry["behavior"], fname, "behavior", "behavior")
    if set(behavior) != {"dc_path", "hf_path", "checks", "notes"}:
        raise _err(fname, "behavior",
                   "behavior 必须恰好含 dc_path、hf_path、checks、notes 四个键", "bad_value")
    for key in ("dc_path", "hf_path"):
        if behavior[key] not in PATH_VALUES:
            raise _err(fname, f"behavior.{key}",
                       f"{key} 只能是 {PATH_VALUES} 之一，实际 {behavior[key]!r}", "bad_value")
        if entry["ports"] == 1 and behavior[key] == "through":
            raise _err(fname, f"behavior.{key}", "单端口条目没有 P1→P2 直通通路，不能写 through",
                       "bad_value")
    checks = _require_list(behavior["checks"], fname, "behavior.checks", "behavior.checks")
    allowed = set(entry.get("variables") or {}) | {"pi"}
    sides = set()
    phase_bands = set()
    band_limits = set()
    k_min_seen = False
    for k, check in enumerate(checks):
        where = f"behavior.checks[{k}]"
        _require_object(check, fname, where, "检查项")
        ctype = check.get("type")
        if ctype not in CHECK_TYPES:
            raise _err(fname, where + ".type",
                       f"检查项 type 只能是 {CHECK_TYPES} 之一，实际 {ctype!r}", "unknown_check")
        if ctype in ("dc_path", "hf_path"):
            if set(check) != {"type", "value"}:
                raise _err(fname, where, f"{ctype} 检查项只含 type 与 value", "bad_value")
            if check["value"] not in PATH_VALUES:
                raise _err(fname, where + ".value",
                           f"value 只能是 {PATH_VALUES} 之一，实际 {check['value']!r}", "bad_value")
            if check["value"] != behavior[ctype]:
                raise _err(fname, where + ".value",
                           f"检查项写的是 {check['value']!r}，与 behavior.{ctype}="
                           f"{behavior[ctype]!r} 矛盾", "bad_value")
        elif ctype == "notch_at":
            if set(check) != {"type", "expr", "tol_rel"}:
                raise _err(fname, where, "notch_at 检查项只含 type、expr、tol_rel", "bad_value")
            _check_expression(check["expr"], allowed, where + ".expr", fname)
            tol = check["tol_rel"]
            if not _is_number(tol) or not 0 < tol <= 1:
                raise _err(fname, where + ".tol_rel",
                           f"tol_rel 必须在 (0, 1] 内，实际 {tol!r}", "bad_value")
        elif ctype == "slope":
            if set(check) != {"type", "side", "db_per_dec"}:
                raise _err(fname, where, "slope 检查项只含 type、side、db_per_dec", "bad_value")
            side = check["side"]
            if side not in ("low", "high"):
                raise _err(fname, where + ".side", f"side 只能是 low 或 high，实际 {side!r}",
                           "bad_value")
            if side in sides:
                raise _err(fname, where + ".side", f"side={side!r} 重复出现", "bad_value")
            sides.add(side)
            slope = check["db_per_dec"]
            if isinstance(slope, bool) or slope not in SLOPE_DB_PER_DEC:
                raise _err(fname, where + ".db_per_dec",
                           f"db_per_dec 只能是 {SLOPE_DB_PER_DEC} 之一，实际 {slope!r}", "bad_value")
        elif ctype == "phase_trend":
            unknown = sorted(set(check) - {"type", "expected", "band"})
            if unknown or "expected" not in check:
                raise _err(fname, where,
                           "phase_trend 检查项只含 type、expected（以及可选 band）", "bad_value")
            expected = check["expected"]
            if expected not in PHASE_TRENDS:
                raise _err(fname, where + ".expected",
                           f"expected 只能是 {PHASE_TRENDS} 之一，实际 {expected!r}", "bad_value")
            band = check.get("band", "mid")
            if band not in PHASE_BANDS:
                raise _err(fname, where + ".band",
                           f"band 只能是 {PHASE_BANDS} 之一，实际 {band!r}", "bad_value")
            if band in phase_bands:
                raise _err(fname, where + ".band", f"band={band!r} 重复出现", "bad_value")
            phase_bands.add(band)
        elif ctype in ("s21_min_db", "s21_max_db", "s11_max_db", "gd_flatness_ns"):
            if set(check) != {"type", "f_low", "f_high", "value"}:
                raise _err(fname, where,
                           f"{ctype} 检查项只含 type、f_low、f_high、value", "bad_value")
            lo = _check_band_freq(check["f_low"], fname, where + ".f_low")
            hi = _check_band_freq(check["f_high"], fname, where + ".f_high")
            if lo >= hi:
                raise _err(fname, where,
                           f"f_low {check['f_low']!r} 必须小于 f_high {check['f_high']!r}",
                           "bad_value")
            positive = ctype == "gd_flatness_ns"       # 平坦度上限必须为正
            _check_limit_value(check, fname, where, positive=positive)
            band_key = (ctype, lo, hi)
            if band_key in band_limits:
                raise _err(fname, where, f"{ctype} 在同一频段重复出现", "bad_value")
            band_limits.add(band_key)
        elif ctype == "k_min":
            if set(check) != {"type", "value"}:
                raise _err(fname, where, "k_min 检查项只含 type 与 value", "bad_value")
            if k_min_seen:
                raise _err(fname, where, "k_min 每个条目最多出现一次", "bad_value")
            _check_limit_value(check, fname, where, positive=True)   # 稳定系数下限必须为正
            k_min_seen = True
    if not isinstance(behavior["notes"], str) or not behavior["notes"].strip():
        raise _err(fname, "behavior.notes", "notes 必须是非空字符串", "bad_value")


def _validate_guards(entry, ids, fname):
    guards = entry.get("guards")
    if guards is None:
        guards = []
        entry["guards"] = guards
    _require_list(guards, fname, "guards", "guards")
    for k, guard in enumerate(guards):
        where = f"guards[{k}]"
        _require_object(guard, fname, where, "guard")
        if "rule" not in guard or "elements" not in guard:
            raise _err(fname, where, "guard 缺少 rule 或 elements", "missing_field")
        unknown = sorted(set(guard) - {"rule", "elements", "unless", "note"})
        if unknown:
            raise _err(fname, where, f"guard 里有不认识的键 {unknown}", "unknown_field")
        if guard["rule"] not in RULES:
            raise _err(fname, where + ".rule",
                       f"rule 只能是 {RULES} 之一，实际 {guard['rule']!r}", "unknown_rule")
        elements = _require_list(guard["elements"], fname, where + ".elements", "elements")
        if not elements:
            raise _err(fname, where + ".elements", "elements 不能为空", "bad_value")
        for name in elements:
            if name not in ids:
                raise _err(fname, where + ".elements", f"guard 引用了不存在的元件 {name!r}",
                           "unknown_element")
        if len(set(elements)) != len(elements):
            raise _err(fname, where + ".elements", "elements 里有重复的元件", "bad_value")
        unless = guard.get("unless")
        if unless is not None and (not isinstance(unless, str) or not _LABEL_RE.match(unless)):
            raise _err(fname, where + ".unless",
                       f"unless 必须是 snake_case 标识符，实际 {unless!r}", "bad_value")
        note = guard.get("note")
        if note is not None and (not isinstance(note, str) or not note.strip()):
            raise _err(fname, where + ".note", "note 必须是非空字符串", "bad_value")


def _validate_ads_build(entry, ids, functional, fname):
    build = _require_object(entry["ads_build"], fname, "ads_build", "ads_build")
    unknown = sorted(set(build) - {"instances", "ports", "note"})
    if unknown:
        raise _err(fname, "ads_build", f"ads_build 里有不认识的键 {unknown}", "unknown_field")
    instances = _require_list(build.get("instances"), fname, "ads_build.instances",
                              "ads_build.instances")
    names = []
    for k, inst in enumerate(instances):
        where = f"ads_build.instances[{k}]"
        _require_object(inst, fname, where, "ADS 实例")
        unknown = sorted(set(inst) - {"name", "master", "params", "note"})
        if unknown:
            raise _err(fname, where, f"ADS 实例里有不认识的键 {unknown}", "unknown_field")
        name = inst.get("name")
        if not isinstance(name, str) or name not in ids:
            raise _err(fname, where + ".name",
                       f"实例 name {name!r} 必须是电路里的元件 id", "bad_value")
        if name in names:
            raise _err(fname, where + ".name", f"实例 {name!r} 重复", "bad_value")
        names.append(name)
        master = inst.get("master")
        if not isinstance(master, str) or not _MASTER_RE.match(master):
            raise _err(fname, where + ".master",
                       f"master 必须形如 ads_rflib:L，实际 {master!r}", "bad_value")
        params = inst.get("params")
        if params is None:
            params = {}
        _require_object(params, fname, where + ".params", "params")
        for key, value in params.items():
            if not isinstance(key, str) or not isinstance(value, (str, int, float)) \
                    or isinstance(value, bool):
                raise _err(fname, f"{where}.params",
                           f"ADS 参数 {key}={value!r} 必须是字符串或数值", "bad_value")
        note = inst.get("note")
        if note is not None and (not isinstance(note, str) or not note.strip()):
            raise _err(fname, where + ".note", "note 必须是非空字符串", "bad_value")
    missing = sorted(set(functional) - set(names))
    if missing:
        raise _err(fname, "ads_build.instances",
                   f"这些元件缺少 ADS 实例：{missing}（直通导线除外）", "bad_value")
    if not isinstance(build.get("ports"), str) or not build["ports"].strip():
        raise _err(fname, "ads_build.ports", "ports 必须是非空字符串（如 TermG）", "bad_value")
    note = build.get("note")
    if note is not None and (not isinstance(note, str) or not note.strip()):
        raise _err(fname, "ads_build.note", "note 必须是非空字符串", "bad_value")


def _validate_entry(data, fname):
    if not isinstance(data, dict):
        raise _err(fname, None, "条目必须是 JSON 对象（dict）", "bad_type")
    missing = [key for key in _REQUIRED_KEYS if key not in data]
    if missing:
        raise _err(fname, missing[0],
                   f"缺少必填键 {missing}；必填：{list(_REQUIRED_KEYS)}，可选：{list(_OPTIONAL_KEYS)}",
                   "missing_field")
    unknown = sorted(set(data) - set(_REQUIRED_KEYS) - set(_OPTIONAL_KEYS))
    if unknown:
        raise _err(fname, unknown[0], f"不认识的键 {unknown}（多半是拼写错误，一律拒绝）",
                   "unknown_field")
    _validate_scalars(data, fname)
    _port_nodes, ids, refs = _validate_circuit(data, fname)
    _validate_variables(data, refs, fname)
    _validate_seeds(data, fname)
    _validate_behavior(data, fname)
    _validate_guards(data, ids, fname)
    functional = [el["id"] for el in data["circuit"]["elements"]
                  if el.get("role") != THROUGH_ROLE]
    _validate_ads_build(data, ids, functional, fname)
    # 默认值实例化必须通过 circuit_ir.validate_ir（含必填参数、悬空节点、端口短接……）
    ir = _instantiate(data, {}, fname)
    for el in ir["elements"]:
        if el["kind"] == "TLIN" and el["params"].get("A", 0.0) != 0.0:
            raise _err(fname, "circuit.elements",
                       f"{el['id']}（TLIN）的 A 首版必须为 0", "bad_value")
    if data["ports"] == 2 and series_count(data) is None:
        raise _err(fname, "circuit.elements",
                   "二端口条目缺少 P1→P2 通路（S21 会恒为 0）", "no_through_path")
    return data


# ---------------------------------------------------------------------------
# 加载
# ---------------------------------------------------------------------------
def _resolve_root(root) -> str:
    path = LIBRARY_DIR if root is None else os.fspath(root)
    path = os.path.normpath(os.path.abspath(path))
    if not os.path.isdir(path):
        raise TopologyError(f"拓扑库目录不存在：{path}", "bad_root", path)
    return path


def _dir_signature(root) -> tuple:
    names = sorted(name for name in os.listdir(root) if name.lower().endswith(".json"))
    return tuple((name, os.stat(os.path.join(root, name)).st_mtime_ns,
                  os.stat(os.path.join(root, name)).st_size) for name in names)


def _default_learned_dir() -> str:
    """默认学习拓扑目录：``paths.data_root()/learned_topologies``。"""
    try:
        import paths as _paths
    except ImportError:
        from . import paths as _paths  # noqa: F401
    return os.path.normpath(os.path.join(_paths.data_root(), "learned_topologies"))


def _load_learned_entries(learned_dir: str) -> tuple[dict, dict]:
    """宽容加载学习拓扑目录中的合法 ``*.json``：目录不存在或单条损坏不抛异常。"""
    if not os.path.isdir(learned_dir):
        return {}, {}
    try:
        signature = _dir_signature(learned_dir)
    except OSError:
        return {}, {}
    cached = _LEARNED_CACHE.get(learned_dir)
    if cached is not None and cached[0] == signature:
        return cached[1], cached[2]
    entries = {}
    sources = {}
    folded = set()
    try:
        names = sorted(n for n in os.listdir(learned_dir) if n.lower().endswith(".json"))
    except OSError:
        return {}, {}
    for name in names:
        path = os.path.join(learned_dir, name)
        try:
            with open(path, "r", encoding="utf-8-sig") as fp:
                data = json.load(fp)
            entry = _validate_entry(data, name)
        except (OSError, json.JSONDecodeError, TopologyError):
            continue
        key = entry["id"].lower()
        if key in folded:
            continue
        folded.add(key)
        entries[entry["id"]] = entry
        sources[entry["id"]] = name
    _LEARNED_CACHE[learned_dir] = (signature, entries, sources)
    return entries, sources


def load_library(root=None, *, include_learned: bool = False, learned_dir=None) -> dict:
    """加载并严格校验拓扑库，返回 ``{id: entry}``（每次调用返回深拷贝）。

    ``root`` 省略时用 ``backend/topologies``。目录按文件名排序逐个加载；任何内置条目不合格
    都直接抛 :class:`TopologyError`（带文件与字段）。结果按目录签名缓存（文件改动即失效）。
    当 ``include_learned=True`` 或提供 ``learned_dir`` 时，额外加载学习拓扑目录（默认
    ``paths.data_root()/learned_topologies``）中的合法 ``*.json``；目录不存在不报错，
    单条损坏跳过，且内置条目 ID 在冲突时优先。
    """
    root = _resolve_root(root)
    try:
        signature = _dir_signature(root)
    except OSError as exc:
        raise TopologyError(f"拓扑库目录不可读：{root}（{exc}）", "bad_root", root) from None
    cached = _CACHE.get(root)
    if cached is not None and cached[0] == signature:
        library = cached[1]
    else:
        library = {}
        source = {}
        for name in sorted(n for n in os.listdir(root) if n.lower().endswith(".json")):
            path = os.path.join(root, name)
            try:
                with open(path, "r", encoding="utf-8-sig") as fp:
                    data = json.load(fp)
            except OSError as exc:
                raise TopologyError(f"{name}: 文件无法读取（{exc.strerror}）", "bad_json", name) from None
            except json.JSONDecodeError as exc:
                raise TopologyError(
                    f"{name}: JSON 解析失败（第 {exc.lineno} 行第 {exc.colno} 列）：{exc.msg}",
                    "bad_json", name) from None
            entry = _validate_entry(data, name)
            # Windows 文件名不区分大小写：只差大小写的两个 id 会抢同一个文件名，按重复处理
            folded = {}
            for known in library:
                folded.setdefault(known.lower(), known)
            if entry["id"].lower() in folded:
                raise TopologyError(
                    f"{name}: 条目 id {entry['id']!r} 与 {source[folded[entry['id'].lower()]]} 的 id 重复",
                    "duplicate_id", name, "id")
            library[entry["id"]] = entry
            source[entry["id"]] = name
        _CACHE[root] = (signature, library)
        _SOURCE.update(source)

    merged = copy.deepcopy(library)
    if include_learned or learned_dir is not None:
        ldir = (os.path.normpath(os.path.abspath(os.fspath(learned_dir)))
                if learned_dir is not None else _default_learned_dir())
        learned, learned_src = _load_learned_entries(ldir)
        builtin_folded = {known.lower() for known in merged}
        for eid, entry in learned.items():
            if eid.lower() in builtin_folded:
                continue
            merged[eid] = copy.deepcopy(entry)
            _SOURCE.setdefault(eid, learned_src[eid])
    return merged


def _as_entry(entry):
    if isinstance(entry, str):
        return get(entry)
    if isinstance(entry, dict) and isinstance(entry.get("circuit"), dict):
        return entry
    raise TopologyError("条目必须是 load_library()/get() 返回的 dict 或条目 id 字符串",
                        "bad_entry")


def _entry_file(entry) -> str:
    return _SOURCE.get(entry.get("id"), "<内存条目>")


def _var_quantities(entry) -> dict:
    """{变量名: 量纲}，由电路里的 {"var": ...} 引用统计而来。"""
    out = {}
    for el in entry["circuit"]["elements"]:
        for key, raw in (el.get("params") or {}).items():
            if isinstance(raw, dict):
                out[raw["var"]] = PARAM_QUANTITY[key]
    return out


# ---------------------------------------------------------------------------
# 摘要与计数
# ---------------------------------------------------------------------------
def element_count(entry) -> int:
    """功能元件数：不含直通导线（``role == "through"``）。"""
    return sum(1 for el in _as_entry(entry)["circuit"]["elements"]
               if el.get("role") != THROUGH_ROLE)


def series_count(entry):
    """P1→P2 最短通路上的非直通元件数（三端器件算 1）；单端口为 0，不通为 None。"""
    circuit = _as_entry(entry)["circuit"]
    ports = {port["num"]: port["node"] for port in circuit["ports"]}
    if 2 not in ports:
        return 0
    adjacency = {}

    def link(a, b, weight):
        adjacency.setdefault(a, []).append((b, weight))
        adjacency.setdefault(b, []).append((a, weight))

    for el in circuit["elements"]:
        kind, nodes = el["kind"], el["nodes"]
        if kind in ("FET3", "BJT3"):
            for i, j in ((0, 1), (0, 2), (1, 2)):
                link(nodes[i], nodes[j], 1)
        else:
            link(nodes[0], nodes[1], 0 if el.get("role") == THROUGH_ROLE else 1)
    start, target = ports[1], ports[2]
    distance = {start: 0}
    queue = deque([(start, 0)])
    while queue:
        node, dist = queue.popleft()
        if dist > distance.get(node, dist):
            continue
        for neighbor, weight in adjacency.get(node, ()):
            candidate = dist + weight
            if candidate < distance.get(neighbor, math.inf):
                distance[neighbor] = candidate
                (queue.appendleft if weight == 0 else queue.append)((neighbor, candidate))
    return distance.get(target)


def entry_summary(entry) -> dict:
    """条目摘要：id、class、name、summary、ports、元件数、串联臂数、tags、seed 列表、status。"""
    entry = _as_entry(entry)
    return {
        "id": entry["id"], "class": entry["class"], "name": entry["name"],
        "summary": entry["summary"], "ports": entry["ports"],
        "n_elements": element_count(entry), "n_series": series_count(entry),
        "tags": list(entry["tags"]),
        "seeds": [seed["id"] for seed in entry.get("seeds") or []],
        "status": entry["status"],
    }


def _ordered(library):
    return sorted(library.values(), key=lambda e: (CLASSES.index(e["class"]), e["id"]))


def list_entries(library=None) -> list:
    """摘要列表，顺序确定：按 class 在 :data:`CLASSES` 里的先后、再按 id。"""
    library = load_library() if library is None else library
    return [entry_summary(entry) for entry in _ordered(library)]


def get(entry_id, library=None):
    """按 id 取条目（深拷贝）；不存在抛 ``TopologyError``（reason=unknown_id）。

    ``library`` 省略时加载**含习得库**的完整库（与 search_topologies /
    evaluate_circuit 的默认口径一致）——否则 generate_build_plan 直接传习得条目的
    topology_id 会报"找不到"（2026-11-30 复审）。传入 library 时按调用方给的用。
    """
    library = load_library(include_learned=True) if library is None else library
    if not isinstance(library, dict):
        raise TopologyError("library 必须是 load_library() 返回的 dict", "bad_args")
    if not isinstance(entry_id, str) or entry_id not in library:
        raise TopologyError(
            f"没有 id 为 {entry_id!r} 的拓扑；可用：{', '.join(e['id'] for e in _ordered(library))}",
            "unknown_id")
    return copy.deepcopy(library[entry_id])


# ---------------------------------------------------------------------------
# 检索
# ---------------------------------------------------------------------------
_SEARCH_KEYS = ("class", "tags", "ports", "max_elements", "max_series", "q")


def _str_list(value, key):
    if value is None:
        return []
    items = [value] if isinstance(value, str) else value
    if not isinstance(items, (list, tuple)) \
            or any(not isinstance(item, str) or not item.strip() for item in items):
        raise TopologyError(f"search 的 {key} 必须是非空字符串或字符串列表", "bad_args")
    return list(items)


def search(args=None, library=None) -> list:
    """按条件筛选条目，返回 ``[摘要 + {"why": [匹配理由]}]``，顺序同 :func:`list_entries`。

    ``args`` 的键（都可省略；不认识的键报错，避免拼写错误悄悄放宽条件）：

    * ``class``：class 名或列表（任一匹配）；
    * ``tags``：标签或列表（**全部**匹配，大小写不敏感）；
    * ``ports``：1 或 2；
    * ``max_elements``：功能元件数上限（不含直通导线）；
    * ``max_series``：串联臂数上限（见 :func:`series_count`）；
    * ``q``：文本，对 id/name/summary/tags 做不区分大小写的子串匹配。
    """
    library = load_library() if library is None else library
    args = {} if args is None else args
    if not isinstance(args, dict):
        raise TopologyError("search 的 args 必须是 dict", "bad_args")
    unknown = sorted(set(args) - set(_SEARCH_KEYS))
    if unknown:
        raise TopologyError(f"search 收到不认识的筛选条件 {unknown}；可用：{list(_SEARCH_KEYS)}",
                            "bad_args")
    classes = _str_list(args.get("class"), "class")
    for name in classes:
        if name not in CLASSES:
            raise TopologyError(f"class 只能是 {CLASSES} 之一，实际 {name!r}", "unknown_class")
    tags = [tag.lower() for tag in _str_list(args.get("tags"), "tags")]
    ports = args.get("ports")
    if ports is not None and (isinstance(ports, bool) or not isinstance(ports, int)
                              or ports not in (1, 2)):
        raise TopologyError(f"ports 只能是 1 或 2，实际 {ports!r}", "bad_args")
    limits = {}
    for key in ("max_elements", "max_series"):
        value = args.get(key)
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise TopologyError(f"{key} 必须是非负整数，实际 {value!r}", "bad_args")
        limits[key] = value
    query = args.get("q")
    if query is not None and (not isinstance(query, str) or not query.strip()):
        raise TopologyError("q 必须是非空字符串", "bad_args")
    needle = query.strip().lower() if query else ""
    results = []
    for entry in _ordered(library):
        summary = entry_summary(entry)
        why = []
        for name in classes:
            if entry["class"] == name:
                why.append(f"class={name}")
        if classes and not why:
            continue
        hit = [tag for tag in tags if tag in entry["tags"]]
        if len(hit) != len(tags):
            continue
        if tags:
            why.append("tags 全部命中：" + ", ".join(hit))
        if ports is not None:
            if entry["ports"] != ports:
                continue
            why.append(f"ports={ports}")
        if "max_elements" in limits:
            if summary["n_elements"] > limits["max_elements"]:
                continue
            why.append(f"元件数 {summary['n_elements']} ≤ {limits['max_elements']}")
        if "max_series" in limits:
            if summary["n_series"] is None or summary["n_series"] > limits["max_series"]:
                continue
            why.append(f"串联臂 {summary['n_series']} ≤ {limits['max_series']}")
        if needle:
            fields = [name for name, text in (("id", entry["id"]), ("name", entry["name"]),
                                              ("summary", entry["summary"]),
                                              ("tags", " ".join(entry["tags"])))
                      if needle in text.lower()]
            if not fields:
                continue
            why.append(f"q 命中 {'/'.join(fields)}")
        results.append(dict(summary, why=why))
    return results


# ---------------------------------------------------------------------------
# E 系列吸附
# ---------------------------------------------------------------------------
def snap_value(value, series="E12") -> float:
    """把数值吸附到 IEC 60063 的 E 系列最近档位（跨十进制通用；按对数距离取最近）。

    ``series`` 可取 E6/E12/E24/E48/E96/E192（大小写不敏感）。例如 2.37 pF 在 E12 吸到
    2.2、E24 吸到 2.4。返回值与输入同量纲（库里的变量用自身单位）。``0`` 无法吸附，报错。
    """
    if not _is_number(value):
        raise TopologyError(f"snap_value 的 value 必须是有限数值，实际 {value!r}", "bad_value")
    key = series.upper() if isinstance(series, str) else None
    if key not in E_SERIES:
        raise TopologyError(f"series 只能是 {SERIES} 之一，实际 {series!r}", "bad_args")
    number = float(value)
    if number == 0:
        raise TopologyError("snap_value 不能吸附 0", "bad_value")
    magnitude = abs(number)
    exponent = math.floor(math.log10(magnitude))
    mantissa = magnitude / 10.0 ** exponent
    if mantissa >= 10.0:                      # 9.999… 的浮点边界
        mantissa /= 10.0
        exponent += 1
    elif mantissa < 1.0:
        mantissa *= 10.0
        exponent -= 1
    candidates = E_SERIES[key] + (10.0,)      # 10.0 代表进位到下一个十进制
    best = min(candidates, key=lambda m: (abs(math.log(m / mantissa)), m))
    if best >= 10.0:
        best, exponent = 1.0, exponent + 1
    return float(f"{'-' if number < 0 else ''}{best:.6g}e{exponent}")


# ---------------------------------------------------------------------------
# 实例化
# ---------------------------------------------------------------------------
def _var_si(spec, quantity):
    """变量自身单位 → SI 的倍率。"""
    return _unit_factor(quantity, spec["unit"])


def _resolve_value(raw, quantity, si_values, fname, where) -> float:
    if isinstance(raw, dict):
        return float(si_values[raw["var"]])
    return _check_unit_value(raw, quantity, fname, where)


def _value_to_si(raw, spec, quantity, name, fname, where) -> float:
    """instantiate 的 values：数值 = 变量自身单位；带单位字符串按量纲解析。"""
    factor = _var_si(spec, quantity)
    if isinstance(raw, str):
        return _parse_quantity(raw, quantity, fname, where)
    if not _is_number(raw):
        raise _err(fname, where, f"变量 {name} 的值必须是数值（单位 {spec['unit']}）或带单位字符串，"
                                 f"实际 {raw!r}", "bad_value")
    return float(raw) * factor


def _instantiate(entry, values, fname):
    ir = _ir_module()
    variables = entry.get("variables") or {}
    quantities = _var_quantities(entry)
    si_values = {}
    for name, spec in variables.items():
        where = f"values.{name}"
        if name in values:
            value = _value_to_si(values[name], spec, quantities[name], name, fname, where)
        else:
            value = float(spec["default"]) * _var_si(spec, quantities[name])
        factor = _var_si(spec, quantities[name])
        low, high = float(spec["min"]) * factor, float(spec["max"]) * factor
        if not math.isfinite(value) or not low <= value <= high:
            own = value / factor
            raise _err(fname, where,
                       f"变量 {name}={own:g} {spec['unit']} 超出允许范围 "
                       f"[{float(spec['min']):g}, {float(spec['max']):g}] {spec['unit']}",
                       "out_of_range")
        si_values[name] = value
    circuit = entry["circuit"]
    ports = []
    for port in circuit["ports"]:
        z0 = port.get("z0", ir.DEFAULT_Z0)
        ports.append({"num": int(port["num"]), "node": port["node"],
                      "z0": float(_check_unit_value(z0, "resistance", fname, "circuit.ports"))})
    elements = []
    for k, el in enumerate(circuit["elements"]):
        params = {}
        for key, raw in (el.get("params") or {}).items():
            params[key] = _resolve_value(raw, PARAM_QUANTITY[key], si_values, fname,
                                         f"circuit.elements[{k}].params.{key}")
        elements.append({"id": el["id"], "kind": el["kind"], "nodes": list(el["nodes"]),
                         "params": params})
    out = {"schema": ir.SCHEMA, "schema_version": ir.SCHEMA_VERSION, "name": entry["id"],
           "ports": ports, "elements": elements}
    ok, problems = ir.validate_ir(out)
    if not ok:
        raise _err(fname, "circuit",
                   "实例化结果没有通过 circuit_ir.validate_ir：\n" + ir.format_problems(problems),
                   "bad_ir")
    return out


def instantiate(entry, values=None) -> dict:
    """把条目实例化成严格符合 IR 契约的 ``ads-agent-circuit-linear`` 0.1 字典。

    * ``values``：``{变量名: 数值}``，数值用**变量自身单位**（与 :func:`seed_values` 的
      返回值同口径），也可写带单位字符串（"10 nH"）；未给出的变量取 default；
    * ``{"var": ...}`` 全部解析成 SI 数值，带单位字符串解析成 SI，元件上的 ``role`` 去掉；
    * 超出变量范围或结果过不了 ``circuit_ir.validate_ir`` 时抛 ``TopologyError``。

    ``entry`` 可以是条目 dict 或条目 id。
    """
    entry = _as_entry(entry)
    values = {} if values is None else values
    if not isinstance(values, dict):
        raise TopologyError("values 必须是 {变量名: 数值} 形式的 dict", "bad_args")
    unknown = sorted(set(values) - set(entry.get("variables") or {}))
    if unknown:
        raise _err(_entry_file(entry), f"values.{unknown[0]}",
                   f"条目 {entry['id']!r} 没有变量 {unknown}；可用："
                   f"{sorted(entry.get('variables') or {})}", "unknown_var")
    return _instantiate(entry, values, _entry_file(entry))


# ---------------------------------------------------------------------------
# 闭式初值
# ---------------------------------------------------------------------------
def _find_seed(entry, seed_id):
    for seed in entry.get("seeds") or []:
        if seed.get("id") == seed_id:
            return seed
    known = [seed["id"] for seed in entry.get("seeds") or []]
    raise _err(_entry_file(entry), "seeds",
               f"条目 {entry['id']!r} 没有 seed {seed_id!r}；可用：{known}", "unknown_seed")


def seed_values(entry, seed_id, context=None, snap=False) -> dict:
    """按闭式初值公式求值，返回 ``{变量名: 以变量自身单位表示的数值}``。

    ``context`` 是 SI 上下文（频率 Hz、阻抗 Ω……），键需覆盖 seed 的 ``when``；
    缺项抛 ``TopologyError``（reason=missing_context）并列出缺的名字。
    ``defaults`` 里的名字可以不给；多余的名字忽略。``snap=True`` 时按变量的 ``snap``
    系列吸附到标准值。只返回本 seed 的 ``assign`` 覆盖到的变量，其余变量用默认值。
    """
    entry = _as_entry(entry)
    fname = _entry_file(entry)
    seed = _find_seed(entry, seed_id)
    context = {} if context is None else context
    if not isinstance(context, dict):
        raise _err(fname, f"seeds[{seed_id}].when", "context 必须是 {名字: SI 数值} 的 dict",
                   "bad_args")
    when = seed.get("when") or []
    defaults = seed.get("defaults") or {}
    missing = [name for name in when if name not in context]
    if missing:
        raise _err(fname, f"seeds[{seed_id}].when",
                   f"seed {seed_id!r}（{entry['id']}）缺少上下文：{', '.join(missing)}。"
                   f"{seed.get('note', '')}", "missing_context")
    variables = entry.get("variables") or {}
    quantities = _var_quantities(entry)
    names = {"pi": math.pi}
    for name in when:
        value = context[name]
        if not _is_number(value):
            raise _err(fname, f"seeds[{seed_id}].when",
                       f"上下文 {name} 必须是 SI 数值（频率 Hz、阻抗 Ω、电流 A、电压 V），"
                       f"实际 {value!r}", "bad_value")
        names[name] = float(value)
    for name, value in defaults.items():
        if name in context and not _is_number(context[name]):
            raise _err(fname, f"seeds[{seed_id}].defaults",
                       f"上下文 {name} 必须是 SI 数值，实际 {context[name]!r}", "bad_value")
        names[name] = float(context[name]) if name in context else float(value)
    for name, spec in variables.items():      # 本次没 assign 的变量取默认值（SI）
        names.setdefault(name, float(spec["default"]) * _var_si(spec, quantities[name]))
    for name, expr in (seed.get("locals") or {}).items():
        names[name] = _checked_eval(expr, names, fname, f"seeds[{seed_id}].locals.{name}")
    out = {}
    for name, expr in seed["assign"].items():
        where = f"seeds[{seed_id}].assign.{name}"
        value = _checked_eval(expr, names, fname, where)
        names[name] = value
        spec = variables[name]
        factor = _var_si(spec, quantities[name])
        low, high = float(spec["min"]) * factor, float(spec["max"]) * factor
        if not low <= value <= high:
            raise _err(fname, where,
                       f"seed 算出的 {name}={value / factor:g} {spec['unit']} 超出变量范围 "
                       f"[{float(spec['min']):g}, {float(spec['max']):g}] {spec['unit']}"
                       f"（请检查上下文；{seed.get('note', '')}）", "out_of_range")
        own = value / factor
        if snap and spec.get("snap"):
            own = snap_value(own, spec["snap"])
        out[name] = own
    return out


def _checked_eval(expr, names, fname, where):
    try:
        _check_expression(expr, set(names), where, fname)
        return float(_eval_node(ast.parse(expr, mode="eval").body, names))
    except TopologyError as exc:
        if exc.file is None and exc.field is None:
            raise _err(fname, where,
                       f"表达式 {expr!r} 求值失败：{exc}（seed 的适用条件见其 note）",
                       exc.reason) from None
        raise
    except (SyntaxError, ValueError, ZeroDivisionError, OverflowError) as exc:
        raise _err(fname, where, f"表达式 {expr!r} 求值失败：{exc}", "expr_failed") from None


# ---------------------------------------------------------------------------
# 行为检查与护栏
# ---------------------------------------------------------------------------
def behavior_checks(entry) -> list:
    """返回交给求解器逐条验证的规范化列表：``behavior.checks`` 在前、``guards`` 在后。

    每项带 ``kind``（``check`` / ``guard``）与 ``source``（来源字段路径）；``notch_at``
    项附带 ``vars``（表达式引用的变量，可用 :func:`evaluate_expression` 以 SI 值求值）；
    ``s21_min_db`` / ``s21_max_db`` / ``s11_max_db`` / ``gd_flatness_ns`` 项附带
    ``f_low_hz`` / ``f_high_hz``（频段边界的 SI 数值，Hz）。
    斜率符号约定见模块说明。
    """
    entry = _as_entry(entry)
    behavior = entry["behavior"]
    variables = set(entry.get("variables") or {})
    out = []
    for k, check in enumerate(behavior["checks"]):
        item = dict(check)
        item["kind"] = "check"
        item["source"] = f"behavior.checks[{k}]"
        if check["type"] == "notch_at":
            used = _check_expression(check["expr"], variables | {"pi"}, item["source"], None)
            item["vars"] = sorted(used - {"pi"})
        elif check["type"] == "phase_trend":
            item.setdefault("band", "mid")
        elif check["type"] in ("s21_min_db", "s21_max_db", "s11_max_db", "gd_flatness_ns"):
            item["f_low_hz"] = _parse_quantity(check["f_low"], "frequency", None,
                                               item["source"] + ".f_low")
            item["f_high_hz"] = _parse_quantity(check["f_high"], "frequency", None,
                                                item["source"] + ".f_high")
        out.append(item)
    for k, guard in enumerate(entry.get("guards") or []):
        item = dict(guard)
        item["kind"] = "guard"
        item["source"] = f"guards[{k}]"
        out.append(item)
    return out
