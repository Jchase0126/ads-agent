# -*- coding: utf-8 -*-
"""线性电路中间表示（IR）：与 ADS 无关的电路描述、校验、规范化与建图计划转换。

IR 契约（schema=``ads-agent-circuit-linear``，``schema_version``=``0.1``）::

    {
      "schema": "ads-agent-circuit-linear", "schema_version": "0.1",
      "name": "可选",
      "ports":    [ {"num": 1, "node": "P1", "z0": 50.0}, ... ],
      "elements": [ {"id": "R1", "kind": "R", "nodes": ["P1", "n1"],
                     "params": {"R": 50.0}}, ... ]
    }

全部 SI 单位；节点 ``"0"`` 为地；端口 ``num`` 从 1 连续编号。

职责边界
--------
* 本模块只依赖标准库（**不** import numpy）：校验、规范化、带单位字符串解析、
  建图计划转换在没有数值库的环境里同样可用；数值求解见 ``linsolve``。
* ``validate_ir`` 只报告问题、不抛异常，返回 ``(ok, problems)``；``problems``
  每项是 ``{"reason", "where", "message"}``，``reason`` 机器可读。
* ``normalize_ir`` / ``apply_overrides`` / ``from_build_plan`` 遇到绕不过去的
  问题时抛 ``CircuitIRError``（``ValueError`` 子类，带 ``reason``）。
* 规范化与覆盖都**不改写**传入的 IR（返回深拷贝）。

元件注册表 ``KINDS``
--------------------
=========  =========  ======================================  ============================
kind       引脚数     参数（★必填，其余为默认值）              模型
=========  =========  ======================================  ============================
R          2          ★R>0                                     理想电阻
L          2          ★L>0，R>=0（串联电阻，默认 0）            Z = R + jωL
C          2          ★C>0，R>=0（串联等效电阻，默认 0）        Z = R + 1/(jωC)
S1P        1 或 2     ★file，z0（空=文件里的），interp           Y = (1−S11)/(z0(1+S11))
S2P        2          ★file，z0，interp                         Y = (I−S)(I+S)⁻¹/z0，公共地
TLIN       2          Z0=50，E=90（度），F=1e9（Hz），A=0        无耗传输线；A≠0 首版不支持
FET3       3 g,d,s    ★gm，gds，cgs，cgd，cds，tau              同 device_models.intrinsic_y3
BJT3       3 b,c,e    ★gm，★rpi，gce，cpi，cmu，tau             混合 π
VCCS       4 n+,n−,cp,cm  ★gm，tau                             电流从 n+ 流到 n−，受控于 v_cp−v_cm
=========  =========  ======================================  ============================

``interp`` 是可选的扩展参数（``"magphase"`` 默认 / ``"ri"``），对应 ADS S1P/S2P 元件
的 ``InterpDom``：默认幅度与相位分别线性，``"ri"`` 为实虚部线性。
"""

from __future__ import annotations

import copy
import math
import os
import re

SCHEMA = "ads-agent-circuit-linear"
SCHEMA_VERSION = "0.1"
#: 地节点名（契约固定为字符串 "0"）
GROUND = "0"
#: 端口未给 z0 时的默认值（与 ADS TermG 的 Z 默认一致）
DEFAULT_Z0 = 50.0
#: Touchstone 插值域：magphase = 幅度与相位分别线性（ADS 默认），ri = 实虚部线性
INTERP_MODES = ("magphase", "ri")


class CircuitIRError(ValueError):
    """IR 无法使用（结构、参数、计划转换……）。``reason`` 机器可读，``context`` 带定位信息。"""

    def __init__(self, message: str, reason: str = "bad_ir", **context):
        super().__init__(message)
        self.reason = reason
        self.context = context


# ---------------------------------------------------------------------------
# 元件注册表（结构部分：引脚数与参数规则；数值盖章在 linsolve._STAMPERS）
# ---------------------------------------------------------------------------

_REQUIRED = object()      # 必填参数的默认值哨兵

#: 参数规则：pos=有限正数；nonneg=有限非负数；finite=任意有限数；
#: file=非空路径字符串；z0=空或有限正数；interp=插值域枚举
_RULES = ("pos", "nonneg", "finite", "file", "z0", "interp")


class _Param:
    __slots__ = ("name", "default", "rule", "label")

    def __init__(self, name, default, rule, label):
        self.name = name
        self.default = default
        self.rule = rule
        self.label = label


def _p(name, default, rule, label):
    return _Param(name, default, rule, label)


#: kind → {label, terminals（int 或允许的个数元组）, nodes（引脚角色名）, params}
KINDS = {
    "R": {"label": "理想电阻", "terminals": 2, "nodes": ("n1", "n2"),
          "params": (_p("R", _REQUIRED, "pos", "电阻（Ω）"),)},
    "L": {"label": "理想电感（可带串联电阻）", "terminals": 2, "nodes": ("n1", "n2"),
          "params": (_p("L", _REQUIRED, "pos", "电感（H）"),
                     _p("R", 0.0, "nonneg", "串联电阻（Ω）"))},
    "C": {"label": "理想电容（可带串联等效电阻）", "terminals": 2, "nodes": ("n1", "n2"),
          "params": (_p("C", _REQUIRED, "pos", "电容（F）"),
                     _p("R", 0.0, "nonneg", "串联等效电阻（Ω）"))},
    "S1P": {"label": "单端口 Touchstone 文件", "terminals": (1, 2), "nodes": ("n", "nref"),
            "params": (_p("file", _REQUIRED, "file", "Touchstone 文件路径"),
                       _p("z0", None, "z0", "参考阻抗（Ω），空=用文件里的"),
                       _p("interp", "magphase", "interp", "插值域（magphase/ri）"))},
    "S2P": {"label": "二端口 Touchstone 文件", "terminals": 2, "nodes": ("n1", "n2"),
            "params": (_p("file", _REQUIRED, "file", "Touchstone 文件路径"),
                       _p("z0", None, "z0", "参考阻抗（Ω），空=用文件里的"),
                       _p("interp", "magphase", "interp", "插值域（magphase/ri）"))},
    # 默认值与 ADS ads_tlines:TLIN 的 Z/E/F 默认一致；ADS 2027 的 TLIN 没有衰减参数，
    # A 只保留字段（首版只支持 0）
    "TLIN": {"label": "无耗传输线", "terminals": 2, "nodes": ("n1", "n2"),
             "params": (_p("Z0", 50.0, "pos", "特性阻抗（Ω）"),
                        _p("E", 90.0, "finite", "频率 F 处的电长度（度）"),
                        _p("F", 1e9, "pos", "参考频率（Hz）"),
                        _p("A", 0.0, "nonneg", "F 处衰减（dB）；首版只支持 0"))},
    # 三端小信号模型，下标顺序 g,d,s；与 device_models.intrinsic_y3 相同
    "FET3": {"label": "FET 小信号模型", "terminals": 3, "nodes": ("g", "d", "s"),
             "params": (_p("gm", _REQUIRED, "nonneg", "跨导（S）"),
                        _p("gds", 0.0, "nonneg", "输出电导（S）"),
                        _p("cgs", 0.0, "nonneg", "栅源电容（F）"),
                        _p("cgd", 0.0, "nonneg", "栅漏电容（F）"),
                        _p("cds", 0.0, "nonneg", "漏源电容（F）"),
                        _p("tau", 0.0, "nonneg", "跨导延迟（s）"))},
    # 混合 π：rpi/cpi 接 b-e，cmu 接 b-c，gce 接 c-e，gm 受控于 vbe、从 c 流到 e
    "BJT3": {"label": "BJT 混合 π 模型", "terminals": 3, "nodes": ("b", "c", "e"),
             "params": (_p("gm", _REQUIRED, "nonneg", "跨导（S）"),
                        _p("rpi", _REQUIRED, "pos", "基射电阻（Ω）"),
                        _p("gce", 0.0, "nonneg", "集射电导（S）"),
                        _p("cpi", 0.0, "nonneg", "基射电容（F）"),
                        _p("cmu", 0.0, "nonneg", "基集电容（F）"),
                        _p("tau", 0.0, "nonneg", "跨导延迟（s）"))},
    # 四节点依次 n+、n−、控制 n+、控制 n−；电流从 n+ 流出到 n−
    "VCCS": {"label": "压控电流源", "terminals": 4, "nodes": ("n+", "n-", "cp", "cm"),
             "params": (_p("gm", _REQUIRED, "finite", "跨导（S），可为负"),
                        _p("tau", 0.0, "nonneg", "跨导延迟（s）"))},
}


def is_known_kind(kind) -> bool:
    return isinstance(kind, str) and kind in KINDS


def _check_value(rule: str, value, label: str):
    """按规则检查一个参数值；返回错误文案，合法时返回 None。"""
    if rule == "file":
        if not isinstance(value, str) or not value.strip():
            return f"{label} 必须是非空的文件路径字符串"
        return None
    if rule == "interp":
        if value not in INTERP_MODES:
            return f"{label} 只能是 {'/'.join(INTERP_MODES)}，实际 {value!r}"
        return None
    if rule == "z0" and value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return (f"{label} 必须是数值（IR 里不带引号也不带单位；带单位的字符串请先用 "
                f"from_build_plan 转换），实际 {value!r}")
    try:
        number = float(value)
    except OverflowError:
        return f"{label} 数值过大，实际 {value!r}"
    if not math.isfinite(number):
        return f"{label} 必须是有限数，实际 {value!r}"
    if rule in ("pos", "z0") and not number > 0:
        return f"{label} 必须 > 0，实际 {number:g}"
    if rule == "nonneg" and number < 0:
        return f"{label} 必须 ≥ 0，实际 {number:g}"
    return None


def _node_name(value):
    """节点名规范化：整数转字符串、去首尾空白；非法返回 None。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return str(value)
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or any(ch.isspace() for ch in text):
        return None
    return text


def _as_int(value):
    """整数（或整数值的浮点/数字串）转 int；其余返回 None。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if math.isfinite(value) and value.is_integer() else None
    if isinstance(value, str) and re.fullmatch(r"\s*[+-]?\d+\s*", value):
        return int(value)
    return None


# ---------------------------------------------------------------------------
# 校验
# ---------------------------------------------------------------------------

def validate_ir(ir) -> tuple[bool, list]:
    """校验 IR，返回 ``(ok, problems)``；只报告不抛异常。

    检查项与 reason：
      bad_schema / unsupported_version   schema 与版本
      bad_ports / bad_port_node          端口个数、num 连续编号、节点唯一且不是地、z0>0
      bad_type                           字段类型不对（IR 不是 dict、ports 不是列表……）
      bad_element / duplicate_id         元素结构、id 唯一
      unsupported_kind                   未知 kind
      bad_nodes                          节点数与元件类型不符、节点名非法、两端接同一节点
      bad_param                          参数缺失/未知/非有限数/物理上不合理
      floating_node                      悬空节点：只连了 ≤1 个元件引脚且不是端口
      port_not_connected                 端口节点上没有接任何元件
      floating_subcircuit                既不含地也不含端口的连通分量（电压无参考）
    """
    problems = []

    def bad(reason, where, message):
        problems.append({"reason": reason, "where": where, "message": message})

    if not isinstance(ir, dict):
        return False, [{"reason": "bad_type", "where": "ir",
                        "message": "IR 必须是对象（dict），实际是 " + type(ir).__name__}]

    if ir.get("schema") != SCHEMA:
        bad("bad_schema", "schema", f"schema 必须是 {SCHEMA!r}，实际 {ir.get('schema')!r}")
    version = ir.get("schema_version")
    if isinstance(version, bool) or not isinstance(version, (str, int)) \
            or str(version) != SCHEMA_VERSION:
        bad("unsupported_version", "schema_version",
            f"schema_version 必须是 {SCHEMA_VERSION!r}，实际 {version!r}")
    name = ir.get("name")
    if name is not None and not isinstance(name, str):
        bad("bad_type", "name", "name 若给出必须是字符串")

    # ---- 端口 -------------------------------------------------------------
    raw_ports = ir.get("ports")
    ports = []                                   # (num, node, z0)
    if not isinstance(raw_ports, list) or not raw_ports:
        bad("bad_ports", "ports", "ports 必须是非空列表（至少 1 个端口）")
        raw_ports = []
    for k, port in enumerate(raw_ports):
        where = f"ports[{k}]"
        if not isinstance(port, dict):
            bad("bad_type", where, "端口必须是对象（dict）")
            continue
        num = _as_int(port.get("num"))
        if num is None or num < 1:
            bad("bad_ports", where + ".num", f"端口 num 必须是 ≥1 的整数，实际 {port.get('num')!r}")
            continue
        node = _node_name(port.get("node"))
        if node is None:
            bad("bad_port_node", where + ".node",
                f"端口节点名非法：{port.get('node')!r}（须是非空、不含空白的字符串或整数）")
            continue
        if node == GROUND:
            bad("bad_port_node", where + ".node", "端口节点不能是地")
            continue
        z0 = port.get("z0", DEFAULT_Z0)
        error = _check_value("pos", z0, f"{where}.z0")
        if error:
            bad("bad_ports", where + ".z0", error)
            continue
        ports.append((num, node, float(z0)))
    nums = sorted(p[0] for p in ports)
    if nums != list(range(1, len(nums) + 1)):
        bad("bad_ports", "ports", f"端口 num 必须从 1 连续编号，实际 {nums}")
    seen_nodes = {}
    for num, node, _z0 in ports:
        if node in seen_nodes:
            bad("bad_port_node", "ports",
                f"端口 {seen_nodes[node]} 与端口 {num} 接在同一节点 {node!r} 上（端口被短接）")
        seen_nodes[node] = num

    # ---- 元件 -------------------------------------------------------------
    raw_elements = ir.get("elements")
    if not isinstance(raw_elements, list):
        bad("bad_type", "elements", "elements 必须是列表")
        raw_elements = []
    elements = []                                # (id, kind, nodes)
    seen_ids = set()
    for k, el in enumerate(raw_elements):
        where = f"elements[{k}]"
        if not isinstance(el, dict):
            bad("bad_type", where, "元件必须是对象（dict）")
            continue
        eid = el.get("id")
        if not isinstance(eid, str) or not eid.strip():
            bad("bad_element", where + ".id", f"元件 id 必须是非空字符串，实际 {eid!r}")
            continue
        if eid in seen_ids:
            bad("duplicate_id", where + ".id", f"元件 id {eid!r} 重复")
            continue
        seen_ids.add(eid)
        kind = el.get("kind")
        spec = KINDS.get(kind) if isinstance(kind, str) else None
        if spec is None:
            bad("unsupported_kind", where + ".kind",
                f"未知元件类型 {kind!r}；可用：{', '.join(KINDS)}")
            continue
        raw_nodes = el.get("nodes")
        if not isinstance(raw_nodes, list):
            bad("bad_type", where + ".nodes", "nodes 必须是节点名列表")
            continue
        names = []
        nodes_ok = True
        for j, node in enumerate(raw_nodes):
            nm = _node_name(node)
            if nm is None:
                bad("bad_nodes", f"{where}.nodes[{j}]",
                    f"节点名非法：{node!r}（须是非空、不含空白的字符串或整数）")
                nodes_ok = False
            names.append(nm)
        if not nodes_ok:
            continue
        allowed = spec["terminals"] if isinstance(spec["terminals"], tuple) \
            else (spec["terminals"],)
        if len(names) not in allowed:
            bad("bad_nodes", where + ".nodes",
                f"{kind} 需要 {' 或 '.join(map(str, allowed))} 个节点"
                f"（{', '.join(spec['nodes'])}），实际 {len(names)} 个")
            continue
        if len(set(names)) != len(names) and not (kind == "VCCS" and _vccs_repeat_ok(names)):
            bad("bad_nodes", where + ".nodes",
                f"{eid} 的引脚接在同一节点上（{names}）：元件被短路或输出/控制端被短接，"
                f"多半是接线错误")
            continue
        raw_params = el.get("params")
        if raw_params is None:
            raw_params = {}
        if not isinstance(raw_params, dict):
            bad("bad_type", where + ".params", "params 必须是对象（dict）")
            continue
        known = {param.name for param in spec["params"]}
        for param in spec["params"]:
            if param.name not in raw_params:
                if param.default is _REQUIRED:
                    bad("bad_param", f"{where}.params.{param.name}",
                        f"{eid}（{kind}）缺少必填参数 {param.name}（{param.label}）")
                continue
            error = _check_value(param.rule, raw_params[param.name], f"{eid}.{param.name}")
            if error:
                bad("bad_param", f"{where}.params.{param.name}", error)
        for key in raw_params:
            if key not in known:
                bad("bad_param", f"{where}.params.{key}",
                    f"{eid}（{kind}）没有参数 {key!r}；可用：{', '.join(sorted(known))}")
        elements.append((eid, kind, names))

    problems.extend(_connectivity_problems(ports, elements))
    return (not problems), problems


def _vccs_repeat_ok(names) -> bool:
    """VCCS 四个节点里允许的重复：输出对/控制对各自不能短接，交叉重复合法。"""
    n_plus, n_minus, cp, cm = names
    return n_plus != n_minus and cp != cm


def _connectivity_problems(ports, elements) -> list:
    """悬空节点、未连接端口与无参考孤岛（在已通过结构检查的元件上做）。"""
    port_nodes = {node for _num, node, _z0 in ports}
    owner = {}                                   # 节点 -> 连在它上面的 "id.引脚" 列表
    parent = {GROUND: GROUND}

    def find(key):
        while parent[key] != key:
            parent[key] = parent[parent[key]]
            key = parent[key]
        return key

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for node in port_nodes:
        parent.setdefault(node, node)
    for eid, kind, names in elements:
        spec = KINDS[kind]
        for role, node in zip(spec["nodes"], names):
            parent.setdefault(node, node)
            owner.setdefault(node, []).append(f"{eid}.{role}")
        if kind in ("R", "L", "C", "TLIN"):
            union(names[0], names[1])
        elif kind == "S1P":
            if len(names) == 1:
                union(names[0], GROUND)          # 省略参考节点 = 接地
            else:
                union(names[0], names[1])
        elif kind == "S2P":
            union(names[0], names[1])
            union(names[1], GROUND)              # 公共参考地
        elif kind in ("FET3", "BJT3"):
            union(names[0], names[1])
            union(names[1], names[2])
        elif kind == "VCCS":
            union(names[0], names[1])            # 控制端是理想测压，不构成连通
    parent[GROUND] = GROUND

    problems = []
    for node, pins in owner.items():
        if node == GROUND or node in port_nodes or len(pins) > 1:
            continue
        problems.append({
            "reason": "floating_node", "where": "elements",
            "message": f"节点 {node!r} 悬空：只连了 1 个元件引脚（{pins[0]}）且不是端口"})
    for num, node, _z0 in ports:
        if node not in owner:
            problems.append({
                "reason": "port_not_connected", "where": "ports",
                "message": f"端口 {num} 的节点 {node!r} 上没有接任何元件"})
    # 既不含地也不含端口的连通分量：各节点电压没有参考，方程组必然奇异
    referenced = {find(node) for node in port_nodes} | {GROUND}
    islands = {}
    for node in owner:
        if node != GROUND and find(node) not in referenced:
            islands.setdefault(find(node), []).append(node)
    for members in islands.values():
        problems.append({
            "reason": "floating_subcircuit", "where": "elements",
            "message": "以下节点构成的子电路既不接地也不接任何端口（电压无参考）："
                       + ", ".join(repr(n) for n in sorted(members))})
    return problems


def format_problems(problems) -> str:
    """把 validate_ir 的 problems 拼成多行可读文本。"""
    return "\n".join(f"- [{p['reason']}] {p['where']}: {p['message']}" for p in problems)


def require_valid_ir(ir) -> tuple[bool, list]:
    """校验并在有问题时抛 ``CircuitIRError``（reason 取第一项问题的 reason）。"""
    ok, problems = validate_ir(ir)
    if not ok:
        raise CircuitIRError(
            f"IR 校验失败（{len(problems)} 项）：\n{format_problems(problems)}",
            reason=problems[0]["reason"], problems=problems)
    return ok, problems


# ---------------------------------------------------------------------------
# 规范化与参数覆盖
# ---------------------------------------------------------------------------

def normalize_ir(ir) -> dict:
    """返回规范化副本（先校验，有问题抛 ``CircuitIRError``）。

    规范化内容：端口按 num 排序并补 z0；节点名规范化（整数转字符串、去空白）；
    params 按注册表顺序补默认值、数值转 float。顶层与元件上的其它键原样保留。
    """
    require_valid_ir(ir)
    out = copy.deepcopy(ir)
    out["schema"] = SCHEMA
    out["schema_version"] = SCHEMA_VERSION
    if isinstance(out.get("name"), str) and out["name"].strip():
        out["name"] = out["name"].strip()
    else:
        out.pop("name", None)

    ports = []
    for port in out["ports"]:
        node = _node_name(port["node"])
        ports.append({"num": _as_int(port["num"]), "node": node,
                      "z0": float(port.get("z0", DEFAULT_Z0))})
    out["ports"] = sorted(ports, key=lambda p: p["num"])

    index = {el["id"]: el for el in out["elements"]}
    for eid, el in index.items():
        spec = KINDS[el["kind"]]
        raw = el.get("params") or {}
        params = {}
        for param in spec["params"]:
            if param.name in raw:
                value = raw[param.name]
                if param.rule == "file":
                    value = value.strip()
                elif param.rule in ("z0", "interp"):
                    pass
                else:
                    value = float(value)
            else:
                value = param.default
            params[param.name] = value
        el["nodes"] = [_node_name(n) for n in el["nodes"]]
        el["params"] = params
    return out


def apply_overrides(ir, overrides=None) -> dict:
    """返回应用了参数覆盖的规范化 IR 副本（覆盖后重新校验）。

    ``overrides`` 形如 ``{"L1": {"L": 2e-9}}``：按元件 id 定位，只改给出的参数。
    引用不存在的元件/参数、或给出物理上不合法的值，抛 ``CircuitIRError``（reason=bad_param）。
    """
    out = normalize_ir(ir)
    if overrides is None:
        return out
    if not isinstance(overrides, dict):
        raise CircuitIRError("overrides 必须是 {元件 id: {参数名: 值}} 形式的对象", "bad_param")
    index = {el["id"]: el for el in out["elements"]}
    for eid, changes in overrides.items():
        el = index.get(eid) if isinstance(eid, str) else None
        if el is None:
            raise CircuitIRError(
                f"overrides 引用了不存在的元件 id {eid!r}；IR 里的元件："
                + ", ".join(sorted(index)), "bad_param", where=f"overrides[{eid!r}]")
        if not isinstance(changes, dict):
            raise CircuitIRError(
                f"overrides[{eid!r}] 必须是 {{参数名: 值}} 形式的对象，实际 {changes!r}",
                "bad_param", where=f"overrides[{eid!r}]")
        spec = KINDS[el["kind"]]
        known = {param.name: param for param in spec["params"]}
        for key, value in changes.items():
            param = known.get(key)
            if param is None:
                raise CircuitIRError(
                    f"元件 {eid}（{el['kind']}）没有参数 {key!r}；可用："
                    + ", ".join(known), "bad_param", where=f"overrides[{eid!r}][{key!r}]")
            error = _check_value(param.rule, value, f"{eid}.{key}")
            if error:
                raise CircuitIRError(error, "bad_param", where=f"overrides[{eid!r}][{key!r}]")
            if param.rule == "file":
                value = value.strip()
            elif param.rule not in ("z0", "interp"):
                value = float(value)
            el["params"][key] = value
    return out


# ---------------------------------------------------------------------------
# 带单位字符串解析（建图计划里的 "50 Ohm"、"1 nH"、"2.2 pF"）
# ---------------------------------------------------------------------------

#: 词头 → 倍率（m/M 一律按毫，与 ADS 一致；兆用 meg）
_PREFIX = {"": 1.0, "k": 1e3, "meg": 1e6, "m": 1e-3, "u": 1e-6, "n": 1e-9,
           "p": 1e-12, "f": 1e-15, "g": 1e9, "t": 1e12}
#: 各量纲：({基本单位: 倍率}, {允许省略基本单位的词头表})。
#: 频率的 m/M 按兆（毫赫兹从不使用，ADS 同样如此处理）；时间不允许只写词头。
_QUANTITY_UNITS = {
    "resistance": ({"ohm": 1.0, "ohms": 1.0}, _PREFIX),
    "inductance": ({"h": 1.0, "henry": 1.0, "henrys": 1.0, "henries": 1.0}, _PREFIX),
    # 电容的 fF（飞法）不在这张表里表达：基本单位符号 f 与"飞"词头同字母，登记成
    # "词头 f + 基本单位 F"会被读成法拉。完整写法在 _unit_factor 开头单独识别。
    "capacitance": ({"f": 1.0, "farad": 1.0, "farads": 1.0}, dict(_PREFIX, f=1.0)),
    "conductance": ({"s": 1.0, "siemens": 1.0, "mho": 1.0, "mhos": 1.0},
                    {k: v for k, v in _PREFIX.items() if k}),
    "time": ({"s": 1.0, "sec": 1.0, "secs": 1.0, "second": 1.0, "seconds": 1.0,
              "min": 60.0, "mins": 60.0, "hr": 3600.0, "hrs": 3600.0,
              "hour": 3600.0, "hours": 3600.0},
             # 只放开无歧义词头：m 与毫西门子、k 与千无法区分，必须写全单位
             {"p": 1e-12, "n": 1e-9, "u": 1e-6, "f": 1e-15}),
    "frequency": ({"hz": 1.0, "hertz": 1.0},
                  {"": 1.0, "k": 1e3, "m": 1e6, "g": 1e9, "t": 1e12}),
    "angle": ({"deg": 1.0, "degree": 1.0, "degrees": 1.0, "rad": math.degrees(1.0),
               "radian": math.degrees(1.0), "radians": math.degrees(1.0)}, {}),
}
QUANTITIES = tuple(_QUANTITY_UNITS)

_VALUE_RE = re.compile(
    r"^\s*([+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)\s*([^\s]*)\s*$")
_FORTRAN_EXP_RE = re.compile(r"(?<=[\d.])[dD](?=[+-]?\d)")


def _norm_unit(text: str) -> str:
    """单位记号归一：小写，µ/μ→u，Ω/Ω→ohm，°→deg。"""
    text = text.replace("\u00b5", "u").replace("\u03bc", "u")     # µ μ
    text = text.replace("\u03a9", "ohm").replace("\u2126", "ohm")  # Ω Ω
    text = text.replace("\u00b0", "deg")                           # °
    return text.lower()


def _unit_factor(unit: str, quantity):
    """单位记号 → 相对 SI 基本单位（Ω/H/F/S/s/Hz/度）的倍率；不认识返回 None。"""
    if unit == "":
        return 1.0
    if quantity in (None, "capacitance") and unit in ("ff", "ffarad", "ffarads"):
        # fF / fFarad（飞法，1e-15 F）：电容的基本单位符号 f 与"飞"词头同字母，按通用
        # 规则拆分，"fF" 读成词头 f × 基本单位 F = 1 F，"fFarad" 同样（词头表里的 f
        # 按法拉解释）；不带量纲时 "fF" 还会被判成有歧义。完整写法在这里单独识别；
        # "5 f" 仍按法拉解释，保持既有行为。2026-11-30：此前 "433 fF" 被静默解析成
        # 433 F，而 ir_to_ads 对小于 1 pF 的电容正好输出 fF。
        return 1e-15
    if quantity is not None:
        bases, bare = _QUANTITY_UNITS[quantity]
        for base in sorted(bases, key=len, reverse=True):
            if unit.endswith(base):
                prefix = unit[:len(unit) - len(base)]
                if prefix in bare or prefix == "":
                    return bare.get(prefix, 1.0) * bases[base]
        return bare.get(unit)                 # 只写词头："n" → nH
    factors = set()
    for bases, bare in _QUANTITY_UNITS.values():
        for base in sorted(bases, key=len, reverse=True):
            if unit.endswith(base):
                prefix = unit[:len(unit) - len(base)]
                if prefix == "" or prefix in bare:
                    factors.add(bare.get(prefix, 1.0) * bases[base])
        if unit in bare and unit not in bases:
            factors.add(bare[unit])
    if len(factors) != 1:
        return None
    return factors.pop()


def parse_quantity(text, quantity=None) -> float:
    """把带工程单位的字符串解析成 SI 数值（"50 Ohm"→50，"1 nH"→1e-9）。

    * 数值本身（int/float，非 bool）原样返回 float；
    * 字符串：``数值 [单位]``，单位与数值之间可有空格也可紧贴（"1nH"）；
      支持 ``1e-9`` / ``1.5E3`` 指数与 Fortran 的 ``D`` 指数；大小写不敏感；
    * ``quantity`` 给出期望量纲（见 ``QUANTITIES``）时，单位按该量纲解释，且允许
      只写词头（"10 n"=10 nH，"2 p"=2 pF，"50"=50 Ω），与 ADS 习惯一致；
    * 不给 ``quantity`` 时，单位在所有量纲里必须唯一（"nH"、"pF"、"GHz" 可以；
      "s"（西门子/秒）、"k" 这类有歧义的报错）；
    * m/M 前缀一律按毫，频率的 MHz 按兆。

    解析不了抛 ``CircuitIRError``（reason=bad_param）。
    """
    label = f"参数值 {text!r}"
    if isinstance(text, bool):
        raise CircuitIRError(f"{label} 必须是数值或带单位的字符串", "bad_param")
    if isinstance(text, (int, float)):
        value = float(text)
        if not math.isfinite(value):
            raise CircuitIRError(f"{label} 必须是有限数", "bad_param")
        return value
    if not isinstance(text, str):
        raise CircuitIRError(f"{label} 必须是数值或带单位的字符串", "bad_param")
    if quantity is not None and quantity not in _QUANTITY_UNITS:
        raise CircuitIRError(f"未知量纲 {quantity!r}；可用：{', '.join(QUANTITIES)}", "bad_param")
    body = _FORTRAN_EXP_RE.sub("e", text.strip())
    match = _VALUE_RE.match(body)
    if not match:
        raise CircuitIRError(
            f"{label} 不是字面数值：快评引擎不解析 ADS 表达式/变量，请给出数值或"
            f"数值加单位的字符串（如 \"50 Ohm\"、\"1 nH\"）", "bad_param")
    number = float(match.group(1))
    unit = _norm_unit(match.group(2))
    try:
        factor = _unit_factor(unit, quantity)
    except KeyError:
        raise CircuitIRError(f"未知量纲 {quantity!r}；可用：{', '.join(QUANTITIES)}",
                             "bad_param") from None
    if factor is None:
        hint = f"（期望量纲 {quantity}）" if quantity else "（不带期望量纲时单位必须无歧义）"
        raise CircuitIRError(
            f"{label} 的单位 {match.group(2)!r} 不认识或有歧义{hint}", "bad_param")
    value = number * factor
    if not math.isfinite(value):
        raise CircuitIRError(f"{label} 超出有限数范围", "bad_param")
    return value


# ---------------------------------------------------------------------------
# 建图计划 → IR
# ---------------------------------------------------------------------------

#: 建图计划里不参与电气拓扑的 master（仿真控制器、变量、注释）：转换时跳过。
#: 不在这张表里、也不在 _PLAN_MASTER 表里的 master 一律报错，不静默丢弃。
_PLAN_NON_ELECTRICAL = frozenset({
    "ads_simulation:S_Param", "ads_simulation:SweepPlan", "ads_simulation:ParameterSweep",
    "ads_simulation:MeasEqn", "ads_simulation:Eqn", "ads_simulation:Optim",
    "ads_simulation:Goal", "ads_simulation:DC", "ads_simulation:HB",
    "ads_datacmps:VAR", "ads_annotations:NOTE",
})

#: 不走参数映射表、但有固定含义的 master：接地与端口（见 from_build_plan）。
_PLAN_FIXED = {"ads_rflib:GROUND": 1, "ads_simulation:TermG": 1,
               "ads_datacmps:S1P": 2, "ads_datacmps:S2P": 3}

#: R/L/C 上可忽略的非电气参数（温度、噪声开关、额定告警、瞬态初值、版图尺寸）。
#: 温度系数 TC1/TC2 非零会改变元件值，Model/_M 改变模型本身 —— 这些单独拦截。
_PASSIVE_IGNORED = frozenset({"Temp", "Trise", "Tnom", "Noise", "InitCond", "wPmax",
                              "wImax", "wBV", "Width", "Length"})


def _plan_master(master: str):
    """master 名大小写不敏感地归一到 ``lib:Cell``；不认识返回 None。"""
    if not isinstance(master, str) or ":" not in master:
        return None
    library, cell = master.split(":", 1)
    key = f"{library.lower()}:{cell.lower()}"
    for known in list(_PLAN_MASTER) + list(_PLAN_NON_ELECTRICAL) + list(_PLAN_FIXED):
        if known.lower() == key:
            return known
    return None


def _pin_number(pin, inst: str, master: str, n_pins: int) -> int:
    value = _as_int(pin)
    if value is None or not 1 <= value <= n_pins:
        raise CircuitIRError(
            f"连线引用了 {master} 实例 {inst!r} 的引脚 {pin!r}；该元件只有 1..{n_pins} 号引脚",
            "unsupported_pin", instance=inst, pin=pin)
    return value


def _take(name: str, master: str, params: dict, mapping: dict, ignore=frozenset(),
          zero=None, base_dir=None) -> dict:
    """按映射表从计划参数里取出 IR 参数。

    ``mapping``：计划参数名 → (IR 参数名, 量纲, 省略时的 ADS 默认值或 None=必填)；
    ``zero``：{计划参数名: (量纲, 理想模型假设的值, ADS 默认值)} —— 实际值（未给出时取
    ADS 默认值）必须等于假设值，否则 IR 模型表示不了；
    ``ignore``：可忽略的非电气参数。其余未认识的参数一律报错（不静默丢弃）。
    """
    params = {} if params is None else params
    if not isinstance(params, dict):
        raise CircuitIRError(f"实例 {name!r} 的 params 必须是对象（dict）", "bad_plan",
                             instance=name)
    where = f"{master} {name}"
    out = {}
    for key, (ir_name, quantity, default) in mapping.items():
        if key not in params or params[key] is None:
            if default is None:
                raise CircuitIRError(
                    f"{where} 缺少必填参数 {key}", "bad_param", instance=name, param=key)
            out[ir_name] = default
            continue
        out[ir_name] = parse_quantity(params[key], quantity)
    leftovers = sorted(set(params) - set(mapping) - set(zero or {}) - set(ignore)
                       - {k for k, v in params.items() if v is None})
    if leftovers:
        raise CircuitIRError(
            f"{where} 有快评引擎不认识的参数 {leftovers}：只有 {sorted(mapping)}"
            f"参与电气模型，{sorted(ignore)} 可忽略；其余参数的含义无法确认，不做静默丢弃。"
            f"若确认不影响小信号结果，请改写计划去掉它们", "unsupported_param",
            instance=name, params=leftovers)
    for key, (quantity, required, ads_default) in (zero or {}).items():
        raw = params.get(key)
        value = ads_default if raw is None else parse_quantity(raw, quantity)
        if value != required:
            hint = (f"；若确认该项为 {required:g}，请在计划里显式写出 {key}={required:g}"
                    if raw is None else "")
            raise CircuitIRError(
                f"{where} 的 {key}={value!r} 不等于理想模型假设的 {required!r}：IR 的理想元件"
                f"模型不含温度系数/寄生/滚降等项，快评结果会与 ADS 不符，已拒绝转换{hint}",
                "unsupported_param", instance=name, param=key)
    return out


def _plan_file(value, name: str, base_dir) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CircuitIRError(f"实例 {name!r} 的 File 必须是文件路径字符串", "bad_param",
                             instance=name, param="File")
    path = value.strip().strip("\"'")
    if base_dir and not os.path.isabs(path):
        path = os.path.join(base_dir, path)
    return path


def _plan_interp(params: dict, name: str) -> str:
    """S1P/S2P 的 InterpDom/InterpMode/ExtrapMode → IR 的 interp。

    ADS 2027 的 ads_datacmps 定义（itemdef.ael）：InterpDom 的 ID0=Data Based（默认，
    实测即幅度/相位线性）、ID1=Rectangular（网表值 "ri"）、ID2=Polar（"ma"）、ID3=DB；
    InterpMode 的 Mode0=linear（默认）；ExtrapMode 默认 Constant Extrapolation。
    """
    domain = params.get("InterpDom")
    if domain is None or domain == "":
        mode = "magphase"
    else:
        key = str(domain).strip().lower()
        if key in ("id1", "ri", "rectangular"):
            mode = "ri"
        elif key in ("id0", "id2", "ma", "polar", "magphase"):
            mode = "magphase"
        else:
            raise CircuitIRError(
                f"实例 {name!r} 的 InterpDom={domain!r} 不支持：快评只支持线性的 "
                f"Rectangular（ri）与 Polar/默认（magphase）", "unsupported_param",
                instance=name, param="InterpDom")
    mode_value = params.get("InterpMode")
    if mode_value is not None and str(mode_value).strip().lower() not in ("mode0", "linear", "0"):
        raise CircuitIRError(
            f"实例 {name!r} 的 InterpMode={mode_value!r} 不支持：快评只做线性插值"
            f"（Mode0/linear）", "unsupported_param", instance=name, param="InterpMode")
    extrap = params.get("ExtrapMode")
    if extrap is not None and str(extrap).strip().lower() not in ("emode2", "constant"):
        raise CircuitIRError(
            f"实例 {name!r} 的 ExtrapMode={extrap!r} 不支持：快评只支持越界取端值"
            f"（EMode2/constant）", "unsupported_param", instance=name, param="ExtrapMode")
    ftype = params.get("Type")
    if ftype is not None and str(ftype).strip().lower() not in ("type1", "touchstone"):
        raise CircuitIRError(
            f"实例 {name!r} 的 Type={ftype!r} 不支持：快评只读 Touchstone 文件",
            "unsupported_param", instance=name, param="Type")
    return mode


def from_build_plan(plan: dict, base_dir=None, ignore_masters=()) -> dict:
    """把 ``build_schematic`` 的计划格式转成（规范化后的）IR。

    计划格式：``instances[{name, master, params}]`` + ``connections[{a:[实例,引脚],
    b:[...]}]``。连线用并查集合并成网络；所有接到 ``ads_rflib:GROUND`` 的网络都是地；
    ``ads_simulation:TermG`` 的 1 号脚是端口（参考地是隐含的）。

    支持的 master：
      ads_rflib:R / L / C      参数 R、L（可带串联 R）、C（Ohm/nH/pF 等单位字符串或数值）
      ads_tlines:TLIN          参数 Z、E、F（理想传输线；ir_to_ads 对 TLIN 元件的输出）
      ads_rflib:GROUND         单脚接地
      ads_simulation:TermG     端口：Num、Z（默认 50 Ohm）
      ads_datacmps:S1P / S2P   Touchstone 数据文件（File；InterpDom=ID1/ri 时按实虚部插值）
      ads_rflib:FET            转成 FET3：g=1、d=2、s=3；G/T/Cgs/Cdg/Cds/Rds，
                               Ggs/Ri/Cdc/F 必须显式为 0（FET3 没有这些项）
    ``ads_simulation:S_Param`` 等控制器、``ads_datacmps:VAR``、注释不参与电气拓扑，跳过。
    **不认识的 master 报错（reason=unknown_master），绝不静默丢弃**；确认不参与电气
    拓扑的 master 可以通过 ``ignore_masters`` 显式声明跳过。

    ``base_dir`` 给出时，相对的 File 路径按它补全。参数值只接受字面数值或带单位的
    字符串；引用 ADS 变量/表达式的值无法解析，会明确报错。

    转换结果再做一遍完整校验（悬空引脚、端口短接等都会在这里被拦下）。
    """
    if not isinstance(plan, dict):
        raise CircuitIRError("建图计划必须是对象（dict）", "bad_plan")
    instances = plan.get("instances")
    if not isinstance(instances, list) or not instances:
        raise CircuitIRError("建图计划缺少 instances 列表（或为空）", "bad_plan")
    connections = plan.get("connections") or []
    if not isinstance(connections, list):
        raise CircuitIRError("建图计划的 connections 必须是列表", "bad_plan")
    extra_ignore = {str(m).lower() for m in ignore_masters}

    masters, params_of, n_pins = {}, {}, {}
    for inst in instances:
        if not isinstance(inst, dict):
            raise CircuitIRError("instances 的每一项必须是对象（dict）", "bad_plan")
        name, master = inst.get("name"), inst.get("master")
        if not isinstance(name, str) or not name.strip():
            raise CircuitIRError(f"instance 缺少 name：{inst!r}", "bad_plan")
        if name in masters:
            raise CircuitIRError(f"建图计划里实例名 {name!r} 重复", "bad_plan", instance=name)
        if not isinstance(master, str) or ":" not in master:
            raise CircuitIRError(
                f"实例 {name!r} 的 master {master!r} 不合法（应形如 ads_rflib:R）",
                "bad_plan", instance=name)
        canonical = _plan_master(master)
        if canonical is None:
            if master.strip().lower() in extra_ignore:
                masters[name] = None            # 调用方显式声明忽略
                continue
            raise CircuitIRError(
                f"建图计划里有线性快评不认识的元件 {master}（实例 {name}）。"
                f"支持的 master：{', '.join(_PLAN_MASTER)}、ads_rflib:GROUND、"
                f"ads_simulation:TermG；不参与电气拓扑的控制器/注释会自动跳过。"
                f"微带线等分布参数元件请先等效成理想传输线 TLIN；"
                f"确认不参与电气拓扑的元件可用 ignore_masters 显式声明跳过。",
                "unknown_master", instance=name, master=master)
        masters[name] = canonical
        params_of[name] = inst.get("params") or {}
        if canonical in _PLAN_MASTER:
            n_pins[name] = _PLAN_MASTER[canonical]["pins"]
        elif canonical in _PLAN_FIXED:
            n_pins[name] = _PLAN_FIXED[canonical]

    # ---- 并查集：连线把 (实例, 引脚) 合并成网络 ---------------------------
    parent = {}
    for inst, count in n_pins.items():
        for pin in range(1, count + 1):
            parent[(inst, pin)] = (inst, pin)

    def find(key):
        while parent[key] != key:
            parent[key] = parent[parent[key]]
            key = parent[key]
        return key

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    def pin_key(endpoint, side):
        if not isinstance(endpoint, (list, tuple)) or len(endpoint) != 2:
            raise CircuitIRError(
                f"连线的 {side} 端必须是 [实例名, 引脚]：{endpoint!r}", "bad_plan")
        inst, pin = endpoint
        if not isinstance(inst, str) or inst not in masters:
            raise CircuitIRError(f"连线引用了不存在的实例 {inst!r}", "bad_plan")
        master = masters[inst]
        if master is None or inst not in n_pins:
            raise CircuitIRError(
                f"连线 {side} 端接到了不参与电气拓扑的实例 {inst!r}（{master}）上",
                "bad_plan", instance=inst)
        return (inst, _pin_number(pin, inst, master, n_pins[inst]))

    for conn in connections:
        if not isinstance(conn, dict) or "a" not in conn or "b" not in conn:
            raise CircuitIRError(f"连线格式不合法：{conn!r}", "bad_plan")
        union(pin_key(conn["a"], "a"), pin_key(conn["b"], "b"))

    ground_roots = {find((g, 1)) for g, m in masters.items() if m == "ads_rflib:GROUND"}

    # ---- 网络命名：含 TermG 的网络用端口实例名，其余用最小 (实例, 引脚) ----
    nets = {}
    for key in parent:
        nets.setdefault(find(key), []).append(key)
    net_name = {}
    used = set()
    port_insts = {name for name, m in masters.items() if m == "ads_simulation:TermG"}
    for root, pins in nets.items():
        if root in ground_roots:
            net_name[root] = GROUND
            continue
        terms = sorted(inst for inst, _pin in pins if inst in port_insts)
        base = terms[0] if terms else "{}_{}".format(*min(pins))
        candidate, serial = base, 1
        while candidate in used:
            serial += 1
            candidate = f"{base}_{serial}"
        used.add(candidate)
        net_name[root] = candidate

    def net_of(inst, pin):
        return net_name[find((inst, pin))]

    # ---- 生成端口与元件 ---------------------------------------------------
    ports, elements = [], []
    for inst in instances:
        name = inst.get("name") if isinstance(inst, dict) else None
        master = masters.get(name)
        if master in (None, "ads_rflib:GROUND") or master in _PLAN_NON_ELECTRICAL:
            continue
        raw = params_of.get(name) or {}
        if master == "ads_simulation:TermG":
            num = _as_int(raw.get("Num", 1))
            if num is None or num < 1:
                raise CircuitIRError(
                    f"端口 {name!r} 的 Num={raw.get('Num')!r} 必须是 ≥1 的整数", "bad_param",
                    instance=name, param="Num")
            z_raw = raw.get("Z", DEFAULT_Z0)
            z_text = str(z_raw).strip().strip("\"'")
            if any(tok in z_text.lower() for tok in ("+", "j", "i")) and not _is_plain_number(z_text):
                raise CircuitIRError(
                    f"端口 {name!r} 的 Z={z_raw!r} 是复数阻抗：快评只支持实数端口阻抗",
                    "unsupported_param", instance=name, param="Z")
            leftover = sorted(set(raw) - {"Num", "Z", "Noise", "Temp", "Vdc"})
            if leftover:
                raise CircuitIRError(
                    f"端口 {name!r} 有不认识的参数 {leftover}", "unsupported_param",
                    instance=name, params=leftover)
            ports.append({"num": num, "node": net_of(name, 1), "z0": parse_quantity(z_text, "resistance")})
            continue
        if master in ("ads_datacmps:S1P", "ads_datacmps:S2P"):
            if "File" not in raw:
                raise CircuitIRError(f"实例 {name!r} 缺少 File 参数", "bad_param",
                                     instance=name, param="File")
            is1 = master.endswith("S1P")
            leftover = sorted(set(raw) - {"File", "Type", "Block", "InterpMode", "InterpDom",
                                          "ExtrapMode", "Temp", "CheckPassivity", "EnforcePassivity"}
                              - {k for k in raw if str(k).startswith("Imp")})
            if leftover:
                raise CircuitIRError(
                    f"实例 {name!r} 有不认识的参数 {leftover}", "unsupported_param",
                    instance=name, params=leftover)
            nodes = [net_of(name, 1)]
            if is1:
                # S1P 的 2 号脚是参考端：悬空或接地都是地，接到别的网络则作为第二节点
                ref = find((name, 2))
                if ref in ground_roots or len(nets[ref]) == 1:
                    nodes.append(GROUND)
                else:
                    nodes.append(net_name[ref])
            else:
                nodes.append(net_of(name, 2))
                ref = find((name, 3))
                if ref not in ground_roots:
                    # 没接线的网络只含这一个引脚 → 视为默认接地；接了别的网络则不支持
                    if len(nets[ref]) > 1:
                        raise CircuitIRError(
                            f"S2P 实例 {name!r} 的参考脚 3 必须接地（公共参考地），"
                            f"实际接到网络 {net_name[ref]!r}", "unsupported_param",
                            instance=name, param="pin3")
            elements.append({
                "id": name, "kind": "S1P" if is1 else "S2P", "nodes": nodes,
                "params": {"file": _plan_file(raw["File"], name, base_dir),
                           "z0": None, "interp": _plan_interp(raw, name)}})
            continue
        spec = _PLAN_MASTER[master]
        if master == "ads_rflib:FET":
            values = _take(name, master, raw, spec["map"], spec["ignore"], spec.get("zero"),
                           base_dir)
            rds = values.pop("Rds")
            if not rds > 0:
                raise CircuitIRError(
                    f"FET 实例 {name!r} 的 Rds={rds!r} 必须 > 0（gds = 1/Rds）", "bad_param",
                    instance=name, param="Rds")
            values = {"gm": values["G"], "tau": values["T"], "cgs": values["Cgs"],
                      "cgd": values["Cdg"], "cds": values["Cds"], "gds": 1.0 / rds}
            nodes = [net_of(name, pin) for pin in (1, 2, 3)]        # g, d, s
            kind = "FET3"
        else:
            values = _take(name, master, raw, spec["map"], spec["ignore"], spec.get("zero"),
                           base_dir)
            kind = spec["kind"]
            nodes = [net_of(name, pin) for pin in range(1, spec["pins"] + 1)]
        elements.append({"id": name, "kind": kind, "nodes": nodes, "params": values})

    ir = {"schema": SCHEMA, "schema_version": SCHEMA_VERSION, "ports": ports,
          "elements": elements}
    cell = plan.get("cell")
    if isinstance(cell, str) and cell.strip():
        ir["name"] = cell.strip()
    return normalize_ir(ir)                     # 顺手做完整校验，问题在这里就拦下


def _is_plain_number(text: str) -> bool:
    try:
        float(text)
    except ValueError:
        return False
    return True


#: 参与电气拓扑的 master：kind、引脚数、参数映射、可忽略参数、必须为 0 的参数。
#: 省略参数时的默认值取自 ADS 2027 的 itemdef.ael（与 ADS 对同一份计划的解一致）。
_PLAN_MASTER = {
    "ads_rflib:R": {
        "kind": "R", "pins": 2,
        "map": {"R": ("R", "resistance", 50.0)},
        "ignore": _PASSIVE_IGNORED,
        "zero": {"TC1": (None, 0.0, 0.0), "TC2": (None, 0.0, 0.0), "Model": ("file", 0.0, 0.0),
                 "_M": (None, 1.0, 1.0)},
    },
    "ads_rflib:L": {
        "kind": "L", "pins": 2,
        "map": {"L": ("L", "inductance", 1.0e-9), "R": ("R", "resistance", 0.0)},
        "ignore": _PASSIVE_IGNORED,
        "zero": {"TC1": (None, 0.0, 0.0), "TC2": (None, 0.0, 0.0), "Model": ("file", 0.0, 0.0),
                 "_M": (None, 1.0, 1.0)},
    },
    "ads_rflib:C": {
        "kind": "C", "pins": 2,
        "map": {"C": ("C", "capacitance", 1.0e-12), "R": ("R", "resistance", 0.0)},
        "ignore": _PASSIVE_IGNORED,
    },
    # ads_tlines:TLIN（理想传输线）：快评 IR 的 TLIN 同名同义。ir_to_ads 对 TLIN
    # 元件发出的就是它（Z/E/F），此前不在表里，quarter_wave 等含线条目生成计划后
    # 转不回快评电路（2026-11-30 复审）。
    "ads_tlines:TLIN": {
        "kind": "TLIN", "pins": 2,
        "map": {"Z": ("Z0", "resistance", 50.0), "E": ("E", "angle", 90.0),
                "F": ("F", "frequency", 1.0e9)},
        "ignore": _PASSIVE_IGNORED,
    },
    "ads_rflib:FET": {
        "kind": "FET3", "pins": 3,
        "map": {"G": ("G", "conductance", 20.0e-6), "T": ("T", "time", 1.0e-9),
                "Cgs": ("Cgs", "capacitance", 10.0e-12), "Cdg": ("Cdg", "capacitance", 10.0e-12),
                "Cds": ("Cds", "capacitance", 10.0e-12), "Rds": ("Rds", "resistance", 500.0)},
        "ignore": frozenset(),
        "zero": {"Ggs": ("conductance", 0.0, 1.0e-6), "Ri": ("resistance", 0.0, 0.1),
                 "Cdc": ("capacitance", 0.0, 10.0e-12), "F": ("frequency", 0.0, 1.0e9)},
    },
}
