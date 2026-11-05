# -*- coding: utf-8 -*-
"""DDS 数据展示窗口生成 —— 渲染器（接口契约 §1 / §2 / §3）。

职责边界
========
输入一份 ``DisplaySpec``（JSON，契约 §1），输出一份 ``.dds`` 文件与一份
固定字段的结果 JSON（契约 §2）。本模块**只管渲染**：

* 不做自然语言理解（谁把用户的话翻成 spec 不归我管）；
* 不找 ADS 安装、不拉子进程（那是 ``dds_runner.py`` 的事）；
* 结果只写 ``--result`` 指向的文件，**不靠 stdout 传结果**（DDS 往
  stdout 打大量噪音，见契约 §3.3）。

为什么顶层只能 import 标准库（铁律 1，不可协商）
================================================
``import keysight.ads.dds`` 放在 :func:`render_display` 函数体内。原因：
本模块要在**普通 Python**（没有 keysight、没有 HPEESOF_DIR）下被 import ——
``tests/test_dds_display.py`` 与 ``tests/run_tests.py`` 都在这种环境里跑。
顶层一旦 import keysight，整个测试基线会直接崩在收集阶段。
``import keysight…`` 在本文中只出现在 :func:`render_display` 里，请勿上提。

复核判据只认 ``trace.variable``（铁律 3）
==========================================
``trace.expression`` 的 setter **不校验**：设一个不存在的变量、设方括号
语法，它都静默接受，读回来还是脏值。只有读 ``trace.variable`` 才会
``RuntimeError: The expression is invalid and does not have a variable.``
所以"这条曲线到底能不能算出来"的唯一判据是 ``.variable``，不是回读
``.expression``。marker 同理：无有效曲线的 marker 上 ``indep_value`` 返回
字符串 ``'<invalid>'``，不能当成"已定位"。

半成品绝不落最终路径（铁律 4）
==============================
先存成 ``<name>.partial.dds``（``open_dds_file`` 要求文件名带 ``.dds``，
而 ``DDSFile.save`` 会给不带扩展名的名字自动补 ``.dds``，所以临时名写成
``<name>.partial`` 落盘就是 ``<name>.partial.dds``），复核通过后才
``os.replace`` 到 ``<name>.dds``。复核没全过时按契约 §3.2 步骤 10 保留
``.partial`` 供排查，并在 ``notes`` 里说明。

DDS 的几个坑（都是实测出来的，别按直觉改）
==========================================
* ``rect`` / ``stacked`` 只吃实数量，复数表达式在 ``add_trace`` 时就抛
  ``RuntimeError: Complex data is not supported on this plot type.``，
  所以渲染前先用 :func:`is_real_valued` 拦一道，给用户 dB/mag 改写建议，
  而不是把 DDS 的英文栈丢给用户。
* 数据集变量名是 ``S[1,1]``，DDS 表达式是 ``S(2,1)``；方括号语法会被 DDS
  拒绝，所以 :func:`normalize_spec` 统一转圆括号（只转"标识符紧跟方括号
  数字列表"，不做全局替换，免得误伤函数名）。
* ``add_marker`` 的 ``type`` 必须传 ``dds.MarkerType`` 枚举成员，传字符串
  ``"MAX"`` 会 ``RuntimeError: MarkerType has no value: "MAX"``。
* ``GraphicalObject`` 没有 ``.remove()``，删对象用 ``delete_object()``；
  ``list`` 图的 trace 是 ``TextTrace``，**没有 marker API**，只能降级记录。
* 有未保存修改时裸 ``f.close()`` 抛 ``RuntimeError: Unable to close the
  modified object.``，所以清理一律 ``close(force=True)``。
* 中文页名/标题写进 ``.dds`` 是正确 UTF-8，但**读回来是乱码**（C++ 层按
  cp936 窄字节返回被当 UTF-8 解码，信息已丢），所以不能靠回读校验标题。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys

__all__ = [
    "SpecError",
    "PLOT_KINDS",
    "REAL_ONLY_KINDS",
    "REAL_WRAPPERS",
    "MARKER_TYPES",
    "SKELETON_KINDS",
    "dataset_var_to_expression",
    "is_real_valued",
    "normalize_spec",
    "check_spec_feasible",
    "render_display",
    "main",
]


class SpecError(ValueError):
    """规格不合法（契约 §3.3 退出码 2）。

    只由 :func:`normalize_spec` / :func:`check_spec_feasible` 抛。消息一律
    中文人话，且**非空**（面板会直接显示给用户）。
    """


#: 合法的图类型（契约 §3.1）。顺序即报错信息里列出的顺序。
PLOT_KINDS = ("rect", "stacked", "smith", "polar", "list")

#: 只接受实数量的图类型（实测：复数会抛 Complex data is not supported）。
REAL_ONLY_KINDS = ("rect", "stacked")

#: 把复数变成实数量的包裹函数（Contract §1.3 实测矩阵）。
REAL_WRAPPERS = ("dB", "mag", "phase", "real", "imag", "log10", "abs")

#: marker 类型（``dds.MarkerType`` 的成员名，契约 §2.3）。
MARKER_TYPES = ("NORMAL", "MAX", "MIN", "PEAK", "VALLEY")

#: 版式骨架：模板 / 空白 / 网格。
SKELETON_KINDS = ("template", "blank", "generic-grid")

#: 默认骨架：没有模板就用空白页自己摆图。
DEFAULT_SKELETON_KIND = "blank"

#: 页面默认名（中文页名写进文件是正确 UTF-8，只是读回乱码，见模块 docstring）。
DEFAULT_PAGE_NAME = "显示"

#: runner 通过该环境变量把 ``<ADS>\circuit\templates`` 传进来（契约 §3.2 步骤 5）。
TEMPLATE_DIR_ENV = "ADS_DDS_TEMPLATE_DIR"

#: 导入 keysight 失败的固定前缀 —— CLI 靠它判退出码 3（契约 §3.3）。
ENV_UNAVAILABLE_PREFIX = (
    "无法在当前 Python 环境导入 keysight.ads.dds"
    "（需要 ADS 自带的 python.exe 与 HPEESOF_DIR/PYTHONPATH）"
)

#: 结果 JSON 里 notes 的上限（契约 §2：单条 ≤240 字符、最多 8 条）。
_NOTE_MAX = 8
_NOTE_MAX_CHARS = 240

#: CLI 退出码（契约 §3.3）。
EXIT_OK = 0
EXIT_ERROR = 1
EXIT_SPEC_ERROR = 2
EXIT_ENV_UNAVAILABLE = 3

#: 方括号变量语法：``S[2,1]`` → ``S(2,1)``。只匹配"标识符紧跟方括号数字列表"。
_BRACKET_VAR_RE = re.compile(
    r"(?<![A-Za-z_0-9.])([A-Za-z_]\w*)\s*\[\s*([0-9]+(?:\s*,\s*[0-9]+)*)\s*\]")

#: 带下标的函数式变量：``S(2,1)`` / ``Y(1,1)``（用于反推数据集变量名）。
_INDEXED_CALL_RE = re.compile(
    r"(?<![A-Za-z_0-9])([A-Za-z_]\w*)\s*\(\s*([0-9]+(?:\s*,\s*[0-9]+)*)\s*\)")

#: 裸标识符（用于 ``freq`` / ``Vout`` 这类无下标变量）。
#:
#: 点号与方括号必须一起吃掉：DC 块的变量名是 ``IC.i``，谐波平衡是
#: ``HB.Zload[0]``，这些都是**一个**变量。早先只认 ``[A-Za-z_]\\w*``，
#: 会把 ``IC.i`` 拆成 ``["IC", "i"]``，于是 ``check_spec_feasible`` 在渲染前
#: 就报"变量 IC 不存在"，整份 DC 规格被误拒（真实模板 BJT_curve_tracer.ddt /
#: DC_BJT_T.ddt 用的正是 ``IC.i``）。
_BARE_IDENT_RE = re.compile(
    r"(?<![A-Za-z_0-9])([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*(?:\[\s*[0-9]+\s*\])*)(?![A-Za-z_0-9.])")

#: 不算"变量引用"的词：实数量包裹函数 + 常见数学函数。
_NON_VARIABLE_WORDS = frozenset(
    [w.lower() for w in REAL_WRAPPERS]
    + ["exp", "sqrt", "ln", "log", "conj", "polar", "complex", "atan",
       "sin", "cos", "tan", "pi", "e", "db", "angle", "unwrap"])

#: 带下标但结果**是实数量**的数据变量族。``S(2,1)`` / ``Y(1,1)`` 是复数，
#: 但 ``PortZ(1)``（端口阻抗）是实数 —— 不认这一族的话，rect 图里裸画
#: ``PortZ(1)`` 会被当成复数量拦下来（实测 ADS 能画）。
_REAL_INDEXED_FUNCS = frozenset(["portz"])

#: 顶层二元运算符（用于递归判定"实数量"）。
_BINARY_OPS = "+-*/^"


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------
def _short_exc(exc):
    """把异常压成一行中文可读文本（不含换行，长度受限）。"""
    text = str(exc).strip()
    if not text:
        text = exc.__class__.__name__
    text = " ".join(text.split())
    label = exc.__class__.__name__
    if not text.startswith(label):
        text = "%s: %s" % (label, text)
    if len(text) > _NOTE_MAX_CHARS:
        text = text[: _NOTE_MAX_CHARS - 1] + "…"
    return text


def _empty_result():
    """契约 §2 的固定字段（顺序即 JSON 里的顺序）。"""
    return {
        "ok": False,
        "dds_path": None,
        "plots": 0,
        "traces": 0,
        "valid": 0,
        "invalid": 0,
        "markers": [],
        "notes": [],
        "degraded": [],
        "reason": "",
    }


def _note(result, text, priority=False):
    """往 ``result["notes"]`` 追加一条（去重、单条限长、总数封顶）。

    ``priority=True`` 时，若已经满了就挤掉最后一条 —— 失败说明比"用了哪个
    模板"重要，不能被上限吃掉。
    """
    notes = result["notes"]
    text = " ".join(str(text or "").split())
    if not text:
        return
    if len(text) > _NOTE_MAX_CHARS:
        text = text[: _NOTE_MAX_CHARS - 1] + "…"
    if text in notes:
        return
    if len(notes) < _NOTE_MAX:
        notes.append(text)
    elif priority:
        notes[-1] = text


def _degrade(result, code, detail):
    """记录一条降级事实（``code`` 取值见契约 §2.1，重复的只留一条）。"""
    detail = " ".join(str(detail or "").split())
    if len(detail) > _NOTE_MAX_CHARS:
        detail = detail[: _NOTE_MAX_CHARS - 1] + "…"
    entry = {"code": code, "detail": detail}
    if entry not in result["degraded"]:
        result["degraded"].append(entry)


def _as_bool(value):
    """宽松布尔：JSON 里手写 ``"false"`` 也算假。"""
    if isinstance(value, str):
        return value.strip().lower() not in ("", "0", "false", "no", "off", "none")
    return bool(value)


def _positive_int(value, default):
    """正整数（非法/缺失一律用默认值，不为此报错）。"""
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return number if number >= 1 else default


def _index_text(index_text):
    """``"1 , 1"`` → ``"1,1"``（去空格，统一逗号）。"""
    return ",".join(part.strip() for part in str(index_text).split(","))


# ---------------------------------------------------------------------------
# 契约 §1.2 —— 表达式语法转换
# ---------------------------------------------------------------------------
def dataset_var_to_expression(name):
    """把数据集变量名改写成 DDS 表达式：``S[2,1]`` → ``S(2,1)``。

    只转"标识符紧跟方括号数字列表"这一种形态（契约 §1.2），**不做全局
    方括号替换** —— 否则 ``mag[1]`` 之类会误伤，函数名也会被牵连。
    已经是圆括号的表达式原样返回；非字符串原样返回（容错，不抛）。
    """
    if not isinstance(name, str):
        return name

    def _replace(match):
        return "%s(%s)" % (match.group(1), _index_text(match.group(2)))

    return _BRACKET_VAR_RE.sub(_replace, name)


# ---------------------------------------------------------------------------
# 契约 §1.3 —— 实数量判定
# ---------------------------------------------------------------------------
def _matching_paren(text, start):
    """``text[start] == '('`` 时返回与之配对的 ``')'`` 下标，找不到返回 -1。"""
    depth = 0
    for i in range(start, len(text)):
        char = text[i]
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return i
    return -1


def _split_top_level_binary(text):
    """在顶层（括号外）找最后一个二元运算符，返回 ``(左, 运算符, 右)``。

    找不到返回 ``None``。跳过 ``1e-3`` 里的 ``-``。
    """
    depth = 0
    split_at = -1
    for i, char in enumerate(text):
        if char == "(":
            depth += 1
            continue
        if char == ")":
            depth = max(0, depth - 1)
            continue
        if depth or char not in _BINARY_OPS or i == 0 or i == len(text) - 1:
            continue
        # 1e-3 / 2E+9 里的正负号不是运算符
        if char in "+-" and text[i - 1] in "eE" and i >= 2 and text[i - 2].isdigit():
            continue
        split_at = i
    if split_at < 0:
        return None
    return text[:split_at].strip(), text[split_at], text[split_at + 1:].strip()


def _is_real_expr(text):
    """实数量判定本体（递归）。判不了的一律按"可能是复数"处理。"""
    text = text.strip()
    if not text:
        return False
    # 去掉整串被一对括号包住的情况：(dB(S(2,1))) → dB(S(2,1))
    while text.startswith("(") and _matching_paren(text, 0) == len(text) - 1:
        text = text[1:-1].strip()
        if not text:
            return False
    # 字面量（1、2.5、1e-3）是实的
    try:
        float(text)
        return True
    except ValueError:
        pass
    # 顶层二元运算：两侧都是实数量才算实（复数 ± 实数仍是复数）
    split = _split_top_level_binary(text)
    if split is not None:
        left, _op, right = split
        return _is_real_expr(left) and _is_real_expr(right)
    # 函数调用形态：name(...)
    match = re.match(r"^([A-Za-z_]\w*)\s*\((.*)\)$", text, re.S)
    if match:
        name = match.group(1).strip().lower()
        if name in _REAL_INDEXED_FUNCS:
            # PortZ(1) 是端口阻抗（实数量），不是 S/Y 那种复数
            return True
        if name in _NON_VARIABLE_WORDS and name in [w.lower() for w in REAL_WRAPPERS]:
            # dB()/mag()/phase()/real()/imag()/log10()/abs() 出来都是实数
            return True
        if name in _NON_VARIABLE_WORDS:
            return _is_real_expr(match.group(2))  # sqrt/exp/ln 等保实性
        # S(2,1)/Y(1,1) 之类带下标的裸数据变量是复数
        return False
    # 裸标识符：频率/电压这类标量是实的（复合量都带下标或运算）。
    # 允许点号：``IC.i`` / ``VCE`` / ``HB.LOfreq[0]`` 这类带块名前缀的标量
    # 也是实数量（真实模板 DC_BJT_T.ddt 用它直接画 rect）。
    if re.match(r"^[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*$", text):
        return True
    return False


def is_real_valued(expr):
    """表达式结果是否实数量（``rect`` / ``stacked`` 只能画实数量）。

    ``dB(S(2,1))`` / ``mag(S(1,1))`` / ``dB(mag(S(1,1)))`` / ``freq`` → True；
    裸 ``S(2,1)`` / ``Y(1,1)`` → False（实测这两类图对复数直接抛
    ``Complex data is not supported on this plot type.``）。
    """
    if not isinstance(expr, str):
        return False
    return _is_real_expr(expr)


# ---------------------------------------------------------------------------
# 契约 §1.1 —— 规范化
# ---------------------------------------------------------------------------
def _default_output_name(dataset):
    """dataset 文件名去扩展名 + ``_display``（契约 §1.1）。"""
    base = os.path.splitext(os.path.basename(str(dataset)))[0].strip()
    if not base:
        base = "display"
    return base + "_display"


def _normalize_plot(raw, index):
    """单张图：kind / title / expressions / markers（含自动命名与默认值）。"""
    if not isinstance(raw, dict):
        raise SpecError("plots[%d] 必须是对象，收到 %r" % (index, type(raw).__name__))
    kind = str(raw.get("kind") or "").strip().lower()
    if kind not in PLOT_KINDS:
        raise SpecError(
            "plots[%d].kind=%r 不是合法图类型；允许值：%s"
            % (index, raw.get("kind"), " / ".join(PLOT_KINDS)))

    raw_expressions = raw.get("expressions")
    if isinstance(raw_expressions, str):
        raw_expressions = [raw_expressions]  # 单条写成字符串也算数
    if not isinstance(raw_expressions, (list, tuple)) or not raw_expressions:
        raise SpecError("plots[%d]（%s）的 expressions 至少要有一条表达式" % (index, kind))
    expressions = []
    for expr in raw_expressions:
        if not isinstance(expr, str) or not expr.strip():
            raise SpecError("plots[%d]（%s）的 expressions 里存在空表达式" % (index, kind))
        expressions.append(dataset_var_to_expression(expr.strip()))

    title = raw.get("title")
    title = "" if title is None else str(title).strip()

    raw_markers = raw.get("markers")
    if raw_markers is None:
        raw_markers = []
    if not isinstance(raw_markers, (list, tuple)):
        raise SpecError("plots[%d].markers 必须是数组" % index)
    markers = []
    for marker_index, raw_marker in enumerate(raw_markers):
        where = "plots[%d].markers[%d]" % (index, marker_index)
        markers.append(_normalize_marker(raw_marker, where, marker_index))

    return {"kind": kind, "title": title,
            "expressions": expressions, "markers": markers}


def _normalize_marker(raw_marker, where, marker_index=0):
    """单个 marker 的形状校验与默认值（按图挂法与规格级摊开共用一份）。"""
    if not isinstance(raw_marker, dict):
        raise SpecError("%s 必须是对象" % where)
    marker_type = str(raw_marker.get("type") or "NORMAL").strip().upper()
    if marker_type not in MARKER_TYPES:
        raise SpecError(
            "%s.type=%r 不是合法 marker 类型；允许值：%s"
            % (where, raw_marker.get("type"), " / ".join(MARKER_TYPES)))
    at = raw_marker.get("at")
    at_text = "" if at is None else (at if isinstance(at, str) else str(at))
    name = raw_marker.get("name")
    name_text = name.strip() if isinstance(name, str) and name.strip() else "m%d" % (marker_index + 1)
    marker = {"name": name_text, "type": marker_type, "at": at_text}
    # 可选扩展：marker 挂到第几条曲线上（默认 0）。契约没定义，缺省不加键。
    if raw_marker.get("trace") is not None:
        try:
            marker["trace"] = int(raw_marker["trace"])
        except (TypeError, ValueError):
            raise SpecError("%s.trace 必须是整数" % where)
    return marker


def _distribute_top_level_markers(raw_markers, plots):
    """把"规格级 markers（带 plot 下标）"摊到各图的 ``markers`` 里。

    契约 §1 的 marker 是**按图**挂的（``plots[i].markers``），但对话工具
    ``build_data_display`` 的入参是平面列表 ``[{plot, trace, name, at, ...}]``。
    两种写法都收下：平面形态按 ``plot`` 下标摊开，``at`` 兼容 ``indep_value``。

    早先这里只认按图的写法，于是有人按工具形态把 markers 写在顶层时，会被
    **静默丢弃** —— 结果 ``ok: true``、一个 marker 都没有，正是"不报错但
    没用"那类最难查的错。
    """
    if raw_markers is None:
        return
    if not isinstance(raw_markers, (list, tuple)):
        raise SpecError("markers 必须是数组")
    for item in raw_markers:
        if not isinstance(item, dict):
            raise SpecError("markers 的每一项必须是对象")
        index = item.get("plot", 0)
        try:
            index = int(index)
        except (TypeError, ValueError):
            raise SpecError("markers[].plot 必须是整数，收到 %r" % (item.get("plot"),))
        if index < 0 or index >= len(plots):
            # 越界不算致命：整份规格作废的代价远大于少一个 marker，
            # 但要留下可查的痕迹（check_spec_feasible 会把它变成 problem）。
            plots[0].setdefault("_marker_overflow", []).append(index)
            continue
        marker = {"name": item.get("name") or ""}
        at = item.get("at", item.get("indep_value", item.get("indep")))
        marker["at"] = "" if at is None else str(at)
        marker["type"] = item.get("type") or "NORMAL"
        if "trace" in item:
            marker["trace"] = item.get("trace")
        target = plots[index]
        existing = list(target.get("markers") or [])
        target["markers"] = existing + [
            _normalize_marker(marker, "markers[%d]" % index, len(existing))]


def normalize_spec(spec):
    """补默认值 + 形状校验，返回一份新的规范化规格（契约 §1.1）。

    **只做规范化**：不读数据集、不 import keysight、不判断可行性
    （那是 :func:`check_spec_feasible` 的事）。不合法一律抛
    :class:`SpecError`，消息是给用户看的中文。
    """
    if not isinstance(spec, dict):
        raise SpecError("规格必须是一个 JSON 对象（dict），收到 %r"
                        % type(spec).__name__)

    version = spec.get("version", 1)
    if version != 1:
        raise SpecError("不支持的规格版本 %r：当前只支持 version=1" % (version,))
    norm = {"version": 1}

    dataset = spec.get("dataset")
    if not isinstance(dataset, str) or not dataset.strip():
        raise SpecError("缺少 dataset（数据集绝对路径）")
    dataset = dataset.strip()
    if not os.path.isabs(dataset):
        raise SpecError("dataset 必须是绝对路径，收到 %r" % (dataset,))
    norm["dataset"] = dataset

    page = spec.get("page")
    norm["page"] = page.strip() if isinstance(page, str) and page.strip() else DEFAULT_PAGE_NAME

    raw_skeleton = spec.get("skeleton")
    if raw_skeleton is None:
        raw_skeleton = {}
    if not isinstance(raw_skeleton, dict):
        raise SpecError("skeleton 必须是对象")
    kind = str(raw_skeleton.get("kind") or DEFAULT_SKELETON_KIND).strip().lower()
    if kind not in SKELETON_KINDS:
        raise SpecError(
            "skeleton.kind=%r 不合法；允许值：%s"
            % (raw_skeleton.get("kind"), " / ".join(SKELETON_KINDS)))
    skeleton = {"kind": kind}
    template = raw_skeleton.get("template")
    template = template.strip() if isinstance(template, str) else ""
    if kind == "template":
        if not template:
            raise SpecError(
                "skeleton.kind=template 时必须给出 skeleton.template（.ddt 文件名或绝对路径）")
        skeleton["template"] = template
    elif template:
        skeleton["template"] = template
    skeleton["trim_extra_plots"] = (
        True if "trim_extra_plots" not in raw_skeleton
        else _as_bool(raw_skeleton.get("trim_extra_plots")))
    norm["skeleton"] = skeleton

    raw_plots = spec.get("plots")
    if not isinstance(raw_plots, (list, tuple)) or not raw_plots:
        raise SpecError("plots 至少要有一个图")
    norm["plots"] = [_normalize_plot(raw, i) for i, raw in enumerate(raw_plots)]
    _distribute_top_level_markers(spec.get("markers"), norm["plots"])

    raw_grid = spec.get("grid")
    if raw_grid is not None:
        if not isinstance(raw_grid, dict):
            raise SpecError("grid 必须是对象（{rows, cols}）")
        # ``columns`` 是给模型看的别名：模型按英文习惯写"列数"时更自然，而内部
        # 统一用 ``cols``（Page.align_grid 的第三个位置参数也叫 columns）。两处
        # 都要认，否则模型写 columns 会被静默当成"没给列数"，网格排版悄悄退回
        # 排成一行 —— 这种"不报错但没用"最难查。
        raw_cols = raw_grid.get("cols")
        if raw_cols is None:
            raw_cols = raw_grid.get("columns")
        norm["grid"] = {
            "rows": _positive_int(raw_grid.get("rows"), 1),
            "cols": _positive_int(raw_cols, len(norm["plots"])),
        }

    raw_output = spec.get("output")
    if raw_output is None:
        raw_output = {}
    if not isinstance(raw_output, dict):
        raise SpecError("output 必须是对象（{dir, name}）")
    out_dir = raw_output.get("dir")
    out_dir = out_dir.strip() if isinstance(out_dir, str) else ""
    if not out_dir:
        out_dir = os.path.dirname(dataset)
    if "name" in raw_output:
        name = raw_output.get("name")
        if not isinstance(name, str):
            raise SpecError("output.name 必须是字符串，收到 %r" % type(name).__name__)
        name = name.strip()
        if not name:
            raise SpecError("output.name 不能为空")
        if any(char in name for char in ("/", "\\", ":")):
            raise SpecError("output.name 不能包含路径分隔符或冒号（/ \\\\ :），收到 %r" % (name,))
    else:
        name = _default_output_name(dataset)
    norm["output"] = {"dir": out_dir, "name": name}
    return norm


# ---------------------------------------------------------------------------
# 契约 §1.4 —— 静态可行性
# ---------------------------------------------------------------------------
def _as_str_list(value):
    """把 ``["a","b"]`` / ``"a"`` / ``None`` 统一成字符串列表。"""
    if value is None:
        return []
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, (list, tuple, set, frozenset)):
        return [str(item) for item in value if str(item).strip()]
    return []


def _coerce_variables(variables):
    """把三种受支持的 ``variables`` 形态统一成集合（``None`` → 不检查）。"""
    if variables is None:
        return None
    if isinstance(variables, dict):
        names = []
        for key in ("ivars", "dvars"):
            names.extend(_as_str_list(variables.get(key)))
        if not names:
            for value in variables.values():
                names.extend(_as_str_list(value))
        return frozenset(names)
    if isinstance(variables, (list, tuple, set, frozenset)):
        return frozenset(_as_str_list(variables))
    if isinstance(variables, str):
        return frozenset(_as_str_list(variables))
    try:
        return frozenset(_as_str_list(list(variables)))
    except TypeError:
        return frozenset()


def expression_variable_refs(expr):
    """从表达式里反推它引用了哪些**数据集变量名**（方括号形态）。

    ``dB(S(2,1))`` → ``["S[2,1]"]``；``freq`` → ``["freq"]``；
    函数名（``dB``/``mag``/…）不算变量引用。
    """
    if not isinstance(expr, str):
        return []
    refs = []
    for match in _INDEXED_CALL_RE.finditer(expr):
        refs.append("%s[%s]" % (match.group(1), _index_text(match.group(2))))
    masked = _INDEXED_CALL_RE.sub(" ", expr)
    for match in _BARE_IDENT_RE.finditer(masked):
        word = match.group(1)
        if word.lower() in _NON_VARIABLE_WORDS:
            continue
        refs.append(word)
    # 去重但保序（同一变量在一条表达式里出现两次只报一次）
    return list(dict.fromkeys(refs))


def _variable_is_known(var, known):
    """表达式里的变量名能否对上数据集变量（``known`` 是方括号形态的集合）。

    ``IC.i`` / ``HB.Zload[0]`` 现在被 ``_BARE_IDENT_RE`` 整段吃下，走逐字比对。
    这里只额外照顾一种情形：表达式写标量名、数据集里是它的带下标版本
    （``Vout`` vs ``Vout[2]``）。反过来**不**放宽 —— 带点号或方括号的名字
    必须逐字相同，否则 V6 那条"``S(3,1)`` 引用的 ``S[3,1]`` 不存在"就判不出来了。
    """
    if var in known:
        return True
    if "[" in var or "." in var:
        return False
    suffix = (var + "[", var + ".")
    for name in known:
        if name.startswith(suffix):
            return True
    return False


def check_spec_feasible(spec, variables=None):
    """渲染前的静态可行性检查（不读数据集、不 import DDS）。

    返回 ``{"ok": bool, "problems": [中文], "suggestions": [中文改写建议]}``。
    检查三件事：

    1. 表达式引用的数据集变量是否存在（``variables=None`` 时跳过）；
    2. ``rect`` / ``stacked`` 是否被喂了复数量（DDS 会直接抛错，
       这里提前拦下来并给 dB()/mag() 改写样例）；
    3. 输出目录不存在 —— **不算 problem**，只在 suggestions 里提一句
       （渲染器会自己 mkdir）。
    """
    try:
        norm = normalize_spec(spec)
    except SpecError as exc:
        # 形状都不合法时也用同一种返回形态，调用方不必分两条路径
        return {"ok": False, "problems": [str(exc)], "suggestions": []}

    problems = []
    suggestions = []
    known = _coerce_variables(variables)

    for index, plot in enumerate(norm["plots"]):
        label = plot["title"] or ("图 #%d" % (index + 1))
        for expr in plot["expressions"]:
            if known is None:
                continue
            for var in expression_variable_refs(expr):
                if not _variable_is_known(var, known):
                    problems.append(
                        "表达式 %s 引用的变量 %s 在数据集中不存在" % (expr, var))
        if plot["kind"] in REAL_ONLY_KINDS:
            for expr in plot["expressions"]:
                if is_real_valued(expr):
                    continue
                problems.append(
                    "图「%s」是 %s 类型，但表达式 %s 是复数量；"
                    "请用 dB()/mag()/phase() 包裹" % (label, plot["kind"], expr))
                suggestions.append(
                    "把 %s 改成 dB(%s)（对数幅度）或 mag(%s)（线性幅度）"
                    % (expr, expr, expr))
        for bad_index in plot.get("_marker_overflow") or []:
            problems.append(
                "markers 里有 plot=%s 的 marker，但这份规格只有 %d 张图"
                "（图的下标从 0 开始）" % (bad_index, len(norm["plots"])))
            suggestions.append(
                "把该 marker 的 plot 改成 0~%d 之间的下标，或删掉它"
                % (len(norm["plots"]) - 1))

    out_dir = norm["output"]["dir"]
    if out_dir and not os.path.isdir(out_dir):
        suggestions.append("输出目录 %s 目前不存在，渲染时会自动创建" % out_dir)

    return {"ok": not problems, "problems": problems, "suggestions": suggestions}


# ---------------------------------------------------------------------------
# 模板路径解析（契约 §3.2 步骤 5）
# ---------------------------------------------------------------------------
def _template_dirs():
    """候选模板目录：``ADS_DDS_TEMPLATE_DIR``（可多路径）→ ``HPEESOF_DIR``。"""
    dirs = []
    env_value = os.environ.get(TEMPLATE_DIR_ENV, "")
    for part in env_value.split(os.pathsep):
        part = part.strip()
        if part:
            dirs.append(part)
    huber = os.environ.get("HPEESOF_DIR", "").strip()
    if huber:
        dirs.append(os.path.join(huber, "circuit", "templates"))
    return dirs


def _resolve_template_path(template):
    """把模板名解析成绝对路径；绝对路径原样用（缺 ``.ddt`` 自动补）。"""
    raw = os.path.expandvars(os.path.expanduser(str(template).strip()))
    if not raw.lower().endswith(".ddt"):
        raw += ".ddt"
    if os.path.isabs(raw):
        return raw
    dirs = _template_dirs()
    for root in dirs:
        candidate = os.path.join(root, raw)
        if os.path.isfile(candidate):
            return candidate
    # 都没命中就把第一个候选目录拼出来交给 DDS —— 它抛的错才是真失败
    return os.path.join(dirs[0], raw) if dirs else raw


# ---------------------------------------------------------------------------
# DDS 侧的小工具（都需要 ``dds`` 模块对象，所以由调用方传进来）
# ---------------------------------------------------------------------------
def _is_plot(obj, dds):
    try:
        return isinstance(obj, dds.Plot)
    except Exception:  # pragma: no cover - 旧版没有 Plot 时退化成属性判断
        return hasattr(obj, "add_trace")


def _page_plots(page, dds):
    """页面上所有图对象（``Box``/``Text`` 等装饰对象不算）。"""
    try:
        objects = list(page.objects)
    except Exception:
        return []
    return [obj for obj in objects if _is_plot(obj, dds)]


def _plot_kind_of(plot, dds):
    """现有图对象的类型（模板图用）。"""
    for attr, kind in (("SmithChart", "smith"), ("PolarPlot", "polar"),
                       ("StackedPlot", "stacked"), ("Listing", "list"),
                       ("RectPlot", "rect")):
        cls = getattr(dds, attr, None)
        if cls is None:
            continue
        try:
            if isinstance(plot, cls):
                return kind
        except Exception:  # pragma: no cover
            continue
    return type(plot).__name__.lower()


def _plot_accepts(plot, spec_plot, dds):
    """模板图能不能直接承载这份表达式（复数喂 rect/stacked 会当场抛错）。"""
    kind = _plot_kind_of(plot, dds)
    if kind in REAL_ONLY_KINDS:
        return all(is_real_valued(expr) for expr in spec_plot["expressions"])
    return True


def _add_plot(page, kind, title):
    """按类型新建一张空图（曲线稍后统一写，便于逐条容错）。"""
    title = title or None
    if kind == "rect":
        return page.add_plot(title=title)
    if kind == "stacked":
        return page.add_stacked_plot(title=title)
    if kind == "smith":
        return page.add_smith_chart(title=title)
    if kind == "polar":
        return page.add_polar_plot(title=title)
    if kind == "list":
        return page.add_list(title=title)
    raise SpecError("不支持的图类型 %r" % (kind,))


def _first_page(dds_file):
    try:
        pages = dds_file.pages
    except Exception:
        return None
    try:
        return pages[0] if len(pages) else None
    except Exception:  # pragma: no cover
        return None


def _delete_object(obj):
    """删图/删曲线/删 marker —— 一律 ``delete_object()``（没有 ``remove()``）。"""
    try:
        obj.delete_object()
        return True
    except Exception:
        return False


# ---------------------------------------------------------------------------
# 契约 §3.2 —— 渲染主流程
# ---------------------------------------------------------------------------
def _apply_plot(plot, spec_plot, dds, result, plot_index):
    """把一份 plot 规格落到图上：标题、曲线条数对齐、逐条写表达式。

    返回 ``(traces, trace_write_errors)``。写失败不抛 —— 复核阶段会数出来。
    """
    label = "第 %d 张图" % (plot_index + 1)
    title = spec_plot.get("title") or ""
    if title:
        try:
            plot.title = title
        except Exception as exc:
            _note(result, "%s标题写入失败：%s" % (label, _short_exc(exc)))

    try:
        traces = list(plot.traces)
    except Exception as exc:
        _note(result, "%s读不出曲线列表：%s" % (label, _short_exc(exc)), priority=True)
        traces = []

    expressions = list(spec_plot["expressions"])

    # 多了就裁（从尾部删），少了就补 —— 模板图的曲线条数不一定跟规格一致
    while len(traces) > len(expressions):
        extra = traces.pop()
        if not _delete_object(extra):
            _note(result, "%s多余的曲线删不掉（不影响其它图）" % label)
    while len(traces) < len(expressions):
        expr = expressions[len(traces)]
        try:
            traces.append(plot.add_trace(expr))
        except Exception as exc:
            _note(result, "%s追加曲线 %s 失败：%s" % (label, expr, _short_exc(exc)),
                  priority=True)
            break

    errors = 0
    for trace_index, (trace, expr) in enumerate(zip(traces, expressions)):
        try:
            trace.expression = expr
        except Exception as exc:
            errors += 1
            _note(result, "%s第 %d 条曲线写入 %s 失败：%s"
                  % (label, trace_index + 1, expr, _short_exc(exc)), priority=True)
    return traces, errors


def _apply_markers(plot_index, traces, spec_plot, dds, result):
    """加 marker；返回需要在复核阶段读 ``indep_value`` 的目标列表。

    ``list`` 图的 trace 是 ``TextTrace``，没有 marker API —— 这类失败必须
    记 ``marker_unresolved``，绝不假装"已经定位到某频点"。
    """
    label = "第 %d 张图" % (plot_index + 1)
    targets = []

    # 模板自带的 marker 指向的是旧表达式，留着只会显示无效值，先清掉
    removed = 0
    for trace in traces:
        try:
            existing = list(trace.markers)
        except Exception:
            existing = []
        for marker in existing:
            if _delete_object(marker):
                removed += 1
    if removed:
        _note(result, "已清除模板自带的 %d 个 marker" % removed)

    for spec_marker in spec_plot.get("markers") or []:
        record = {
            "plot": plot_index,
            "trace": int(spec_marker.get("trace", 0) or 0),
            "name": spec_marker["name"],
            "ok": False,
            "indep": "",
        }
        result["markers"].append(record)
        trace_index = record["trace"]
        if trace_index < 0 or trace_index >= len(traces):
            _degrade(result, "marker_unresolved",
                     "%s 没有第 %d 条曲线，marker %s 无法挂接"
                     % (label, trace_index + 1, record["name"]))
            _note(result, "%s只有 %d 条曲线，marker %s 未添加"
                  % (label, len(traces), record["name"]), priority=True)
            continue
        marker_type = getattr(dds.MarkerType, spec_marker["type"], None)
        if marker_type is None:  # pragma: no cover - 规范化已挡住非法类型
            _degrade(result, "marker_unresolved",
                     "未知 marker 类型 %s" % spec_marker["type"])
            continue
        try:
            traces[trace_index].add_marker(
                record["name"], spec_marker.get("at") or "", marker_type)
        except Exception as exc:
            _degrade(result, "marker_unresolved",
                     "%s marker %s: %s" % (label, record["name"], _short_exc(exc)))
            _note(result, "%s的 marker %s 添加失败：%s"
                  % (label, record["name"], _short_exc(exc)), priority=True)
            continue
        targets.append({"record": record, "plot_pos": plot_index,
                        "trace_index": trace_index})
    return targets


def _build_skeleton(dds_file, page, spec, dds, result):
    """按 ``skeleton.kind`` 建版式（契约步骤 5）。

    返回 ``(页面上的图列表, 这些图是否真的来自模板)``。插入失败时列表是空的，
    并且第二个值是 False —— 否则后面配对时会误报"模板只有 0 张图，已追加 N 张"
    这种听着像模板太小的假信息，实际原因是模板根本没插进来。
    """
    kind = spec["skeleton"]["kind"]
    if kind == "template":
        name = spec["skeleton"]["template"]
        path = _resolve_template_path(name)
        shown = os.path.basename(path or name)
        try:
            dds_file.insert_template(path)
            _note(result, "模板 %s 已作为版式骨架使用" % shown)
        except Exception as exc:
            # 触发模板插入时 stdout 打印的 "The DDS file failed to load
            # correctly:" 是噪音；**抛异常**才是真失败（实测 4/79）
            _degrade(result, "template_insert_failed",
                     "%s: %s" % (shown, _short_exc(exc)))
            _note(result, "模板 %s 插入失败，已降级为空白版式" % shown, priority=True)
            for leftover in _page_plots(page, dds):
                _delete_object(leftover)  # 失败可能留下半套对象，清干净再重来
            return [], False
    plots = _page_plots(page, dds)
    return plots, kind == "template"


def _pair_plots(page, template_plots, from_template, spec, dds, result):
    """模板图与 spec 图顺序配对，返回 ``[(图对象, 该图是否来自模板)]``。"""
    spec_plots = spec["plots"]
    ordered = []
    grew = 0
    replaced = 0

    for index, spec_plot in enumerate(spec_plots):
        if index < len(template_plots):
            template = template_plots[index]
            if _plot_accepts(template, spec_plot, dds):
                ordered.append((template, True))
                continue
            # 模板图类型吃不下这份表达式（rect/stacked 遇复数）→ 换新图
            _delete_object(template)
            replaced += 1
        try:
            new_plot = _add_plot(page, spec_plot["kind"], spec_plot.get("title"))
        except Exception as exc:
            _note(result, "第 %d 张图（%s）新建失败：%s"
                  % (index + 1, spec_plot["kind"], _short_exc(exc)), priority=True)
            continue
        ordered.append((new_plot, False))
        grew += 1

    if from_template and grew:
        detail = "模板只有 %d 张图，已追加 %d 张" % (len(template_plots), grew)
        if replaced:
            detail += "（其中 %d 张因图类型承载不了表达式被替换）" % replaced
        _degrade(result, "template_grew", detail)
        _note(result, detail)

    extras = template_plots[len(spec_plots):]
    if extras:
        if spec["skeleton"]["trim_extra_plots"]:
            trimmed = sum(1 for obj in extras if _delete_object(obj))
            if trimmed:
                detail = "模板图多于需要，已裁掉 %d 张多余图" % trimmed
                _degrade(result, "template_trimmed", detail)
                _note(result, detail)
        else:
            _note(result, "模板还有 %d 张未配对的图已原样保留（trim_extra_plots=false）"
                  % len(extras))
    return ordered


def _layout_grid(page, ordered_objects, spec, result):
    """``blank`` / ``generic-grid`` 的网格排版（``grid`` 缺省则留给 DDS 自动摆）。"""
    grid = spec.get("grid")
    if not grid or len(ordered_objects) < 2:
        return
    rows = _positive_int(grid.get("rows"), 1)
    columns = _positive_int(grid.get("cols"), len(ordered_objects))
    if rows * columns < len(ordered_objects):
        _note(result, "grid %d×%d 放不下 %d 张图，已跳过自动排版"
              % (rows, columns, len(ordered_objects)), priority=True)
        return
    try:
        # 第三个参数名是 columns，写 cols= 会 TypeError（契约步骤 5）
        page.align_grid(ordered_objects, rows, columns)
        _note(result, "已按 %d×%d 网格排版" % (rows, columns))
    except Exception as exc:
        _note(result, "自动排版失败（不影响图的内容）：%s" % _short_exc(exc))


def _base_name(name):
    """``x.dds`` / ``x`` → ``x``（最终文件名统一由我们补 ``.dds``）。"""
    base = str(name or "").strip()
    if base.lower().endswith(".dds"):
        base = base[:-4]
    return base or "display"


def _verify_markers(reopened_plots, targets, result):
    """复核 marker 是否真的落到了某个频点上（``'<invalid>'`` 一律算失败）。"""
    for target in targets:
        record = target["record"]
        position = target["plot_pos"]
        trace_index = target["trace_index"]
        indep = ""
        failure = ""
        try:
            plot = reopened_plots[position]
            trace = plot.traces[trace_index]
            marker = trace.markers[record["name"]]
            indep = str(marker.indep_value or "")
        except Exception as exc:
            failure = _short_exc(exc)
        ok = bool(indep.strip()) and indep.strip().lower() != "<invalid>"
        record["ok"] = ok
        record["indep"] = indep if ok else ""
        if not ok:
            _degrade(result, "marker_unresolved",
                     "第 %d 张图 marker %s: indep=%r%s"
                     % (position + 1, record["name"], indep,
                        ("; " + failure) if failure else ""))
            _note(result, "第 %d 张图的 marker %s 复核时取不到有效频点，已标记未解析"
                  % (position + 1, record["name"]), priority=True)


def render_display(spec, out_dir=None):
    """把规格渲染成 ``.dds`` 文件，返回契约 §2 的结果 dict。

    :raises SpecError: 规格本身不合法（CLI 据此返回退出码 2）。
        其它一切故障（没有 keysight、DDS 抛错、存盘失败）都转成
        ``ok=False`` + 中文 ``reason``，不往外抛异常。

    ``out_dir`` 给了就覆盖 ``spec["output"]["dir"]``；文件名仍用
    ``spec["output"]["name"]``。
    """
    spec = normalize_spec(spec)  # SpecError 直接上抛（退出码 2）
    result = _empty_result()
    dataset = spec["dataset"]

    # ---- 步骤 1：输出目录 --------------------------------------------------
    target_dir = out_dir or spec["output"]["dir"] or os.path.dirname(dataset)
    target_dir = os.path.abspath(str(target_dir))
    try:
        os.makedirs(target_dir, exist_ok=True)
        # DDS 的 data_path 是 ``<path>/data``，先建好免得它打 ERROR 噪音
        os.makedirs(os.path.join(target_dir, "data"), exist_ok=True)
    except OSError as exc:
        result["reason"] = "无法创建输出目录 %s：%s" % (target_dir, _short_exc(exc))
        return result

    # ---- 步骤 2：静态可行性（不做变量检查，DDS 自己会判）------------------
    feasible = check_spec_feasible(spec)
    if not feasible["ok"]:
        result["reason"] = "规格在渲染前就被拒绝：%s" % "；".join(feasible["problems"])
        for suggestion in feasible["suggestions"]:
            _note(result, "建议：" + suggestion)
        return result

    # ---- 步骤 3：延迟导入 DDS（铁律 1）------------------------------------
    try:
        import keysight.ads.dds as dds  # noqa: F401  (延迟导入,勿上提)
    except Exception as exc:
        result["reason"] = "%s：%s" % (ENV_UNAVAILABLE_PREFIX, _short_exc(exc))
        return result

    base = _base_name(spec["output"]["name"])
    final_path = os.path.join(target_dir, base + ".dds")
    # DDSFile.save 会给不带扩展名的名字自动补 ".dds"，所以临时名写 .partial
    # 落盘就是 <base>.partial.dds —— 带 .dds 才能被 open_dds_file 复核。
    tmp_name = base + ".partial"
    tmp_path = os.path.join(target_dir, tmp_name + ".dds")
    for stale in (tmp_path,):
        try:
            if os.path.exists(stale):
                os.remove(stale)  # 别复核到上一次跑剩的旧文件
        except OSError:
            pass

    dds_file = None
    marker_targets = []
    ordered = []
    expected_traces = sum(len(p["expressions"]) for p in spec["plots"])
    failures = []
    try:
        # ---- 步骤 4：新建 DDSFile -------------------------------------
        dds_file = dds.new_dds_file(dataset, target_dir)

        data_path = str(getattr(dds_file, "data_path", "") or "")
        if data_path and not os.path.isdir(data_path):
            try:
                os.makedirs(data_path, exist_ok=True)
            except OSError as exc:
                _degrade(result, "dataset_default_dir_failed",
                         "%s: %s" % (data_path, _short_exc(exc)))

        page = _first_page(dds_file)
        if page is None:
            raise RuntimeError("new_dds_file 没有给出任何页面")

        try:
            page.name = spec["page"]  # 中文页名写进文件是对的（读回乱码而已）
        except Exception as exc:
            _note(result, "页名设置失败（不影响图的内容）：%s" % _short_exc(exc))

        # ---- 步骤 5 / 6：版式 + 配对 ----------------------------------
        template_plots, from_template = _build_skeleton(
            dds_file, page, spec, dds, result)
        ordered = _pair_plots(page, template_plots, from_template, spec, dds, result)
        if not ordered:
            raise RuntimeError("没有任何图被创建出来（spec 里的图都建失败了）")

        # ---- 步骤 7：标题 / 曲线 / marker ------------------------------
        traces_per_plot = []
        for position, (plot, _from_template) in enumerate(ordered):
            spec_plot = spec["plots"][position] if position < len(spec["plots"]) else None
            if spec_plot is None:  # pragma: no cover - 防御
                continue
            traces, _errors = _apply_plot(plot, spec_plot, dds, result, position)
            traces_per_plot.append(traces)
            marker_targets.extend(
                _apply_markers(position, traces, spec_plot, dds, result))

        if spec["skeleton"]["kind"] in ("blank", "generic-grid"):
            _layout_grid(page, [obj for obj, _from_tpl in ordered], spec, result)

        # ---- 步骤 8：存临时文件 ---------------------------------------
        dds_file.save(tmp_name, target_dir)
        if not os.path.isfile(tmp_path):
            raise RuntimeError("保存后没有找到临时文件 %s" % tmp_path)

        # ---- 步骤 11：不裸 close（有未保存修改会抛错）------------------
        try:
            dds_file.close(True)
        except Exception:
            pass
        dds_file = None

        # ---- 步骤 9：重新打开复核 -------------------------------------
        reopened = dds.open_dds_file(tmp_path)
        try:
            reopened_page = _first_page(reopened)
            reopened_plots = _page_plots(reopened_page, dds) if reopened_page else []
            result["plots"] = len(reopened_plots)
            if len(reopened_plots) != len(ordered):
                _note(result, "复核时读到 %d 张图（预期 %d 张），请打开文件确认"
                      % (len(reopened_plots), len(ordered)), priority=True)
            for position, plot in enumerate(reopened_plots):
                try:
                    traces = list(plot.traces)
                except Exception as exc:
                    _note(result, "复核第 %d 张图时读不出曲线：%s"
                          % (position + 1, _short_exc(exc)), priority=True)
                    continue
                for trace_index, trace in enumerate(traces):
                    result["traces"] += 1
                    try:
                        variable = trace.variable
                    except Exception as exc:
                        result["invalid"] += 1
                        expr = ""
                        try:
                            expr = str(trace.expression)
                        except Exception:
                            pass
                        failures.append((position, trace_index, expr,
                                         _short_exc(exc)))
                        continue
                    if variable is None:
                        result["invalid"] += 1
                        failures.append((position, trace_index, "", "变量为空（没有数据）"))
                    else:
                        result["valid"] += 1

            _verify_markers(reopened_plots, marker_targets, result)
        finally:
            try:
                reopened.close(True)
            except Exception:
                pass
    except Exception as exc:
        result["ok"] = False
        result["reason"] = "生成 DDS 展示文件时出错：%s" % _short_exc(exc)
        result["dds_path"] = None
        return result
    finally:
        if dds_file is not None:
            try:
                dds_file.close(True)
            except Exception:
                pass

    # ---- 步骤 9 的结论写进 notes --------------------------------------
    if failures:
        described = []
        for position, trace_index, expr, why in failures[:3]:
            label = "第 %d 张图第 %d 条" % (position + 1, trace_index + 1)
            if expr:
                label += "（%s）" % expr
            described.append("%s %s" % (label, why))
        _note(result, "复核有 %d 条曲线没通过：%s" % (len(failures), "；".join(described)),
              priority=True)

    # ---- 步骤 10：交付判定 -------------------------------------------
    if result["invalid"] == 0:
        try:
            os.replace(tmp_path, final_path)
        except OSError as exc:
            result["ok"] = False
            result["reason"] = "复核通过但改名到最终路径失败：%s" % _short_exc(exc)
            result["dds_path"] = tmp_path
            return result
        result["dds_path"] = final_path
        result["ok"] = True
        if result["traces"] < expected_traces:
            _note(result, "规格里有 %d 条表达式，文件里只有 %d 条曲线"
                  % (expected_traces, result["traces"]), priority=True)
        return result

    # 部分成功：契约 §3.2 步骤 10 —— 保留 .partial 供排查，但 ok 仍可为 true
    if result["valid"] > 0:
        result["ok"] = True
        result["dds_path"] = tmp_path
        _note(result, "有 %d 条曲线复核未通过，成品保留在 %s（未落到最终路径 %s）"
              % (result["invalid"], os.path.basename(tmp_path),
                 os.path.basename(final_path)), priority=True)
        return result

    # 一条都没成：没有任何可用展示，别谎报成功
    result["ok"] = False
    result["dds_path"] = None
    if expected_traces and result["traces"] == 0:
        result["reason"] = ("没能把任何曲线加到图上，未产出可用的展示文件"
                            "（数据 %s）" % dataset)
    else:
        result["reason"] = ("所有曲线都无法在数据集 %s 上解析，未产出可用的展示文件"
                            % dataset)
    if failures:
        result["reason"] += "；首个原因：" + failures[0][3]
    _note(result, "半成品保留在 %s 供排查" % os.path.basename(tmp_path), priority=True)
    return result


# ---------------------------------------------------------------------------
# 契约 §3.3 —— CLI
# ---------------------------------------------------------------------------
def _load_spec(path):
    """读规格 JSON（容忍 BOM）；读不了或不是对象都算 SpecError。"""
    try:
        with open(path, "r", encoding="utf-8-sig") as handle:
            data = json.load(handle)
    except OSError as exc:
        raise SpecError("无法读取规格文件 %s：%s" % (path, exc))
    except ValueError as exc:
        raise SpecError("规格文件 %s 不是合法 JSON：%s" % (path, exc))
    if not isinstance(data, dict):
        raise SpecError("规格文件 %s 必须是一个 JSON 对象" % path)
    return data


def _write_result(path, result):
    """结果只认文件（契约 §2）：先写临时文件再替换，避免写出半个 JSON。"""
    path = os.path.abspath(path)
    parent = os.path.dirname(path)
    if parent:
        try:
            os.makedirs(parent, exist_ok=True)
        except OSError:
            pass
    tmp_path = path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8", newline="\n") as handle:
        json.dump(result, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    os.replace(tmp_path, path)


def _build_parser():
    parser = argparse.ArgumentParser(
        prog="dds_display.py",
        description="按 DisplaySpec 生成 ADS Data Display（.dds）文件；"
                    "结果只写 --result 指向的文件，不读 stdout。")
    parser.add_argument("--spec", required=True,
                        help="输入规格 JSON 路径（契约 §1）")
    parser.add_argument("--result", required=True,
                        help="输出结果 JSON 路径（契约 §2）")
    return parser


def main(argv=None):
    """CLI 入口，返回退出码（契约 §3.3）。

    0 = 流程跑完（成败看结果文件）；2 = 规格非法；3 = 环境不可用
    （keysight 导入失败）；1 = 其它异常。**无论哪种，结果文件都会写。**
    """
    args = _build_parser().parse_args(argv)
    result = _empty_result()
    exit_code = EXIT_OK
    try:
        spec = _load_spec(args.spec)
        result = render_display(spec)
        if not result["ok"] and str(result.get("reason", "")).startswith(ENV_UNAVAILABLE_PREFIX):
            exit_code = EXIT_ENV_UNAVAILABLE
    except SpecError as exc:
        result = _empty_result()
        result["reason"] = "规格不合法：%s" % _short_exc(exc)
        exit_code = EXIT_SPEC_ERROR
    except Exception as exc:  # noqa: BLE001 - CLI 兜底：任何异常都要落到结果文件
        result = _empty_result()
        result["reason"] = "生成 DDS 展示文件时出现未预期错误：%s" % _short_exc(exc)
        exit_code = EXIT_ERROR

    if not result["ok"] and not str(result.get("reason", "")).strip():
        result["reason"] = "生成失败（渲染器未给出具体原因）"

    try:
        _write_result(args.result, result)
    except Exception as exc:  # noqa: BLE001 - 写不出结果只能把原因打到 stderr
        sys.stderr.write("[dds_display] 无法写出结果文件 %s：%s\n"
                         % (args.result, _short_exc(exc)))
        return EXIT_ERROR if exit_code == EXIT_OK else exit_code

    sys.stdout.write("[dds_display] ok=%s plots=%s traces=%s valid=%s invalid=%s"
                     " -> %s\n"
                     % (result["ok"], result["plots"], result["traces"],
                        result["valid"], result["invalid"],
                        result["dds_path"] or result["reason"][:120]))
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
