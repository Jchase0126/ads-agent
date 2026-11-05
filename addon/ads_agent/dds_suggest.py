"""DDS 展示规格建议 —— 版式模板推荐 / 候选表达式 / 一键规格（纯逻辑）。

契约：``docs/数据展示窗口生成_接口契约_2026-11-05.md`` §11。

领域事实（均在契约 §1.3 记着实测结论，本模块不重复验证）：

* 数据集变量用方括号 ``S[1,1]``，DDS 表达式用圆括号 ``S(1,1)``；
  转换一律走 :func:`dds_display.dataset_var_to_expression`，不自己写替换。
* ``rect`` / ``stacked`` 只吃实数量（``REAL_ONLY_KINDS``），因此这两类图
  只给 dB/mag/phase/real/imag 包裹后的候选；``smith`` / ``polar`` / ``list``
  额外给裸复数候选（``S(1,1)``）。
* 模板注册表里的 trace 表达式多半是某个 testbench 的变量名（``Vout`` /
  ``IC.i`` / ``Spectrum`` …），**不能直接套用**。推荐模板时只看
  ``insert_ok``、``valid/traces`` 比例与版式形状，表达式一律按真实变量重填。

顶层只依赖标准库与 :mod:`dds_display`（契约 §11：不得 import keysight、不得 import Qt）。

对外四个函数::

    classify_variables(variables) -> dict
    candidate_expressions(variables, kind) -> list
    recommend_skeleton(classified, registry=None) -> dict
    suggest_spec(dataset, variables, *, registry=None, max_plots=4) -> dict
"""

import json
import os
import re

if __package__:
    from . import dds_display as dd
else:  # 测试把 addon/ads_agent 直接放进 sys.path，此时按顶层模块导入
    import dds_display as dd


# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------
#: 模板注册表路径覆盖。同 ``dds_display.TEMPLATE_DIR_ENV`` 的"环境变量优先、
#: 包里兜底"思路：不设该变量时读本模块同目录的 ``dds_templates.json``。
REGISTRY_ENV = "ADS_DDS_REGISTRY"

#: 注册表默认文件名（与 ``tools/gen_dds_templates.py --out`` 的产物同名）。
REGISTRY_FILENAME = "dds_templates.json"

#: ``suggest_spec`` 默认图数 / 上限（契约 §11）。
DEFAULT_MAX_PLOTS = 4
MAX_PLOTS_LIMIT = 8

#: 模板可用判据：该模板自带曲线在数据集上可解析的比例下限。
MIN_VALID_RATIO = 0.5

#: ``candidate_expressions`` 返回条数上限（16 端口数据集也不至于刷屏）。
CANDIDATE_LIMIT = 64

#: 直流扫描的版式骨架（契约 §11 指定）。
DC_TEMPLATE = "GS_DC.ddt"

#: ``rect`` / ``stacked`` 用的实量化包裹函数（顺序即候选顺序）。
REAL_WRAPPER_ORDER = ("dB", "mag", "phase", "real", "imag")

#: 每个包裹函数的中文说明（写进候选的 ``note``）。
_WRAPPER_NOTES = {
    "dB": "对数幅度 20lg|·|，rect 画传输/回波损耗最常用",
    "mag": "线性幅度 |·|",
    "phase": "相位（度）",
    "real": "实部",
    "imag": "虚部",
}

#: ``classify_variables`` 的固定输出键（契约 §11）。
_BUCKETS = ("s_params", "y_params", "z_params", "dc", "time", "other")

#: 复数参数族（数据集里 S/Y/Z 三族的变量都带两个下标）。
_PARAM_BASES = ("S", "Y", "Z")

#: 带下标的参数变量：``S[1,1]`` / ``S(1,1)`` / ``Y[2,1]``。
_INDEXED_VAR_RE = re.compile(
    r"^\s*([A-Za-z][A-Za-z_0-9]*)\s*[\[(]\s*([0-9]+)\s*,\s*([0-9]+)\s*[\])]\s*$")

#: 常见直流扫描自变量名（ADS 数据集不标注分析类型，只能靠名字启发式）。
_DC_SCAN_NAMES = frozenset({
    "vce", "vbe", "vcb", "vds", "vgs", "vgb", "vbs", "vsb",
    "vd", "vg", "vs", "vb", "vdc", "idc", "ib", "ic", "ie",
    "vbias", "ibias", "dcv", "dci",
})

#: 非数值（字符串类）变量名族：``PortName[1]`` 这类端口名不是曲线数据，
#: 交给渲染器必然 invalid。实测 ``is_real_valued("PortName(1)")`` 为 False，
#: 且它在数据集里是字符串，所以只能排除 —— classify 归到 ``other``，
#: ``candidate_expressions`` / ``suggest_spec`` 一律跳过并写进 warnings。
_NON_NUMERIC_RE = re.compile(r"^(?:port|net)_?names?$")


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------
def _as_int(value, default=0):
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return number if number > 0 else default


def _chunked(items, size):
    """把列表切成若干段（``size`` 至少 1）。"""
    step = max(1, int(size))
    return [list(items[index:index + step]) for index in range(0, len(items), step)]


def _variable_names(variables):
    """把三种变量形态（dict / 扁平列表 / 单个字符串）统一成**保序去重**的名字表。"""
    if variables is None:
        return []
    raw = []
    if isinstance(variables, str):
        raw = [variables]
    elif isinstance(variables, dict):
        for key in ("ivars", "dvars"):
            value = variables.get(key)
            if isinstance(value, str):
                raw.append(value)
            elif isinstance(value, (list, tuple, set, frozenset)):
                raw.extend(value)
        if not raw:  # 非标准 dict：把值都当名字来源
            for value in variables.values():
                if isinstance(value, str):
                    raw.append(value)
                elif isinstance(value, (list, tuple, set, frozenset)):
                    raw.extend(value)
    elif isinstance(variables, (list, tuple, set, frozenset)):
        raw = list(variables)
    else:
        try:
            raw = list(variables)
        except TypeError:
            return []
    names = []
    seen = set()
    for item in raw:
        text = str(item if item is not None else "").strip()
        if not text or text in seen:
            continue
        seen.add(text)
        names.append(text)
    return names


def _param_base(name):
    """``S[1,1]`` → ``"S"``；不是带下标的 S/Y/Z 参数返回 ``""``。"""
    match = _INDEXED_VAR_RE.match(str(name if name is not None else ""))
    if not match:
        return ""
    base = match.group(1).upper()
    return base if base in _PARAM_BASES else ""


def _is_diagonal(name):
    """反射参数（``S[1,1]``）为真，传输参数（``S[2,1]``）为假。"""
    match = _INDEXED_VAR_RE.match(str(name if name is not None else ""))
    return bool(match) and match.group(2) == match.group(3)


def _short_label(name):
    """``S[1,1]`` → ``S11``（只用于图标题，不参与表达式）。"""
    match = _INDEXED_VAR_RE.match(str(name if name is not None else ""))
    if not match:
        return str(name if name is not None else "").strip()
    return "%s%s%s" % (match.group(1).upper(), match.group(2), match.group(3))


def _name_tokens(low_name):
    return [token for token in re.split(r"[^a-z0-9]+", low_name) if token]


def _is_time_name(name):
    low = str(name if name is not None else "").strip().lower()
    if not low:
        return False
    return low.startswith("time") or "time" in _name_tokens(low)


def _is_dc_name(name):
    low = str(name if name is not None else "").strip().lower()
    if not low:
        return False
    if low in _DC_SCAN_NAMES:
        return True
    return "dc" in _name_tokens(low)


def _is_non_numeric(name):
    """字符串类变量（``PortName[1]`` / ``NetName[2]``）：DDS 画不出曲线。

    去掉 ``[…]`` / ``(…)`` 下标后按名字族判断；这类变量进不了任何表达式，
    否则弹窗里会出现"选了就必然失败"的候选。
    """
    text = str(name if name is not None else "").strip()
    if not text:
        return False
    base = re.split(r"[\[(]", text, 1)[0].strip().lower()
    return bool(_NON_NUMERIC_RE.match(base))


def _expression_refs(expr):
    return dd.expression_variable_refs(expr)


def _refs_known(expr, known):
    return all(ref in known for ref in _expression_refs(expr))


def _round_trips(name):
    """变量名能否被 ``expression_variable_refs`` 原样反推回来。

    ``IC.i`` 这类带点的名字会被拆成 ``IC`` / ``i`` 两个标识符，静态可行性
    检查随即误报"变量不存在"，所以这类变量不放进自动生成的图里。
    """
    return _expression_refs(dd.dataset_var_to_expression(name)) == [name]


def _admit_names(names):
    """拆成（可用, 反推不回来, 非数值）三组。"""
    keep, dropped, non_numeric = [], [], []
    for name in names:
        if _is_non_numeric(name):
            non_numeric.append(name)
        elif _round_trips(name):
            keep.append(name)
        else:
            dropped.append(name)
    return keep, dropped, non_numeric


# ---------------------------------------------------------------------------
# 契约 §11 —— 变量分类
# ---------------------------------------------------------------------------
def classify_variables(variables):
    """把数据集变量分成 S/Y/Z 参数、直流、时域、其它五类。

    参数：``variables`` 支持契约 §1.4 的三种形态（``{"ivars":…,"dvars":…}`` /
    扁平列表 / ``None``）。

    返回 ``{"s_params": [...], "y_params": [...], "z_params": [...],
    "dc": [...], "time": [...], "other": [...]}`` —— 每个名字只出现一次，
    顺序保持输入顺序。``freq`` 这类独立变量归到 ``other``。

    注意：ADS 数据集不标注分析类型，"直流"与"时域"只能靠变量名启发式识别
    （``dc`` 词元、``VCE``/``VDS`` 等常见扫描自变量、``time`` 前缀）。
    ``PortName[1]`` 这类**非数值**（字符串类）变量归到 ``other``：契约把键固定
    为六类，所以不单列 ``non_numeric``；它们不会进候选表达式与自动生成的图。
    """
    buckets = {key: [] for key in _BUCKETS}
    for name in _variable_names(variables):
        base = _param_base(name)
        if base == "S":
            buckets["s_params"].append(name)
        elif base == "Y":
            buckets["y_params"].append(name)
        elif base == "Z":
            buckets["z_params"].append(name)
        elif _is_time_name(name):
            buckets["time"].append(name)
        elif _is_dc_name(name):
            buckets["dc"].append(name)
        else:
            buckets["other"].append(name)
    return buckets


def _as_classified(value):
    """``recommend_skeleton`` 既吃分类结果，也容忍直接丢进来的原始变量表。"""
    if isinstance(value, dict) and any(key in value for key in _BUCKETS):
        return {key: _variable_names(value.get(key)) for key in _BUCKETS}
    return classify_variables(value)


# ---------------------------------------------------------------------------
# 契约 §11 —— 候选表达式
# ---------------------------------------------------------------------------
def candidate_expressions(variables, kind):
    """给出某种图类型下可用的表达式候选（带 ``valid`` 静态判定）。

    参数：``variables`` 同 :func:`classify_variables`；``kind`` 取
    ``rect|stacked|smith|polar|list``（非法值返回空列表，不抛）。

    返回 ``[{"expr": "dB(S(2,1))", "valid": True, "note": "中文说明"}, …]``。

    * ``rect`` / ``stacked``：**只出实数量**（dB/mag/phase/real/imag 包裹），
      绝不产裸复数 —— 实测这两类图对复数直接抛
      ``Complex data is not supported on this plot type.``。
    * ``smith`` / ``polar`` / ``list``：先给裸复数 ``S(1,1)``，再给包裹后的
      实数量。

    ``valid`` = 表达式引用的变量都在 ``variables`` 里，且（对 rect/stacked）
    表达式确实是实数量。``valid=False`` 的候选仅作提示，不要直接交给
    ``check_spec_feasible``。
    """
    kind_text = str(kind if kind is not None else "").strip().lower()
    if kind_text not in dd.PLOT_KINDS:
        return []
    names = [name for name in _variable_names(variables) if not _is_non_numeric(name)]
    known = frozenset(names)
    real_only = kind_text in dd.REAL_ONLY_KINDS
    params = [name for name in names if _param_base(name)]
    scalars = [name for name in names if not _param_base(name)]
    real_scalars = [name for name in scalars if dd.is_real_valued(dd.dataset_var_to_expression(name))]
    complex_scalars = [name for name in scalars if name not in real_scalars]
    candidates = []
    seen = set()

    def _add(expr, note):
        if expr in seen or len(candidates) >= CANDIDATE_LIMIT:
            return
        seen.add(expr)
        valid = _refs_known(expr, known) and (not real_only or dd.is_real_valued(expr))
        candidates.append({"expr": expr, "valid": bool(valid), "note": note})

    bare_note = "裸复数原始值：smith/polar/list 可用，rect/stacked 会抛 Complex data is not supported"
    if not real_only:
        for name in params:
            _add(dd.dataset_var_to_expression(name), bare_note)
    for wrapper in REAL_WRAPPER_ORDER:
        for name in params:
            _add("%s(%s)" % (wrapper, dd.dataset_var_to_expression(name)),
                 _WRAPPER_NOTES[wrapper])
    for name in real_scalars:
        _add(dd.dataset_var_to_expression(name),
             "独立变量/实数量，可直接画")
    for name in complex_scalars:
        for wrapper in REAL_WRAPPER_ORDER:
            _add("%s(%s)" % (wrapper, dd.dataset_var_to_expression(name)),
                 _WRAPPER_NOTES[wrapper])
    return candidates


# ---------------------------------------------------------------------------
# 契约 §11 —— 版式骨架推荐
# ---------------------------------------------------------------------------
def _load_registry():
    """读模板注册表；文件缺失/损坏/结构不对一律返回 ``{}``（**绝不抛**）。"""
    path = os.environ.get(REGISTRY_ENV, "").strip()
    if path:
        path = os.path.expandvars(os.path.expanduser(path))
    else:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), REGISTRY_FILENAME)
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _templates_of(registry):
    """兼容"整个注册表 JSON"与"只有 templates 子表"两种输入。"""
    if not isinstance(registry, dict):
        return {}
    inner = registry.get("templates")
    if isinstance(inner, dict):
        return inner
    return registry


def _entry_stats(entry):
    traces = _as_int(entry.get("traces"))
    valid = _as_int(entry.get("valid"))
    ratio = (float(valid) / traces) if traces else 0.0
    return traces, valid, ratio


def _entry_kinds(entry):
    kinds = []
    for plot in entry.get("plots") or []:
        if isinstance(plot, dict):
            kinds.append(str(plot.get("kind") or "").strip().lower())
    return kinds


def _is_s_template_name(name):
    upper = str(name or "").upper()
    return upper.startswith("SP_") or upper.startswith("S_PARAMS")


def _layout_text(entry, limit=4):
    """把模板版式压成一句话：``Smith(S11)、rect(dB(S21)) …``。"""
    plots = [plot for plot in (entry.get("plots") or []) if isinstance(plot, dict)]
    parts = []
    for plot in plots[:limit]:
        traces = plot.get("traces") or []
        first = str(traces[0]) if traces else "?"
        parts.append("%s(%s)" % (plot.get("kind") or "?", first))
    text = "、".join(parts)
    if len(plots) > limit:
        text += " 等 %d 张图" % len(plots)
    return text or "无图"


def _template_score(name, entry):
    """模板打分：**越大越好**（全部是可比较的数字，名字在外部单独决胜）。

    取值顺序：可解析比例 → 有 Smith 图 → 有矩形图 → 名字带 ``NWA``（网络
    分析仪标准视图）→ 装饰件少 → 名字短。
    """
    _traces, _valid, ratio = _entry_stats(entry)
    kinds = _entry_kinds(entry)
    return (
        round(ratio, 6),
        1 if "smith" in kinds else 0,
        1 if "rect" in kinds else 0,
        1 if "NWA" in str(name or "").upper() else 0,
        -_as_int(entry.get("decorations")),
        -len(str(name or "")),
    )


def _pick_best(candidates):
    """按 :func:`_template_score` 取最优；同分时按文件名升序（保证确定性）。"""
    if not candidates:
        return "", {}
    best_key = max(key for key, _name, _entry in candidates)
    tied = sorted(name for key, name, _entry in candidates if key == best_key)
    best_name = tied[0]
    for _key, name, entry in candidates:
        if name == best_name:
            return best_name, entry
    return best_name, {}


def _names_text(names, limit=4):
    text = "、".join(str(name) for name in names[:limit])
    if len(names) > limit:
        text += " 等 %d 个" % len(names)
    return text


def recommend_skeleton(classified, registry=None):
    """推荐版式骨架：``{"kind", "template", "reason"}``（``reason`` 是中文）。

    判据（契约 §11）：

    * 有 S 参数 → 在 ``insert_ok`` 且 ``valid/traces`` 比例 ≥ 50% 的
      ``SP_*`` / ``S_Params_*`` 模板里挑比例最高、版式最标准的那个；
    * 否则有直流变量 → ``GS_DC.ddt``；
    * 都没有（或注册表缺失/损坏）→ ``blank``。

    参数 ``classified`` 吃 :func:`classify_variables` 的返回值，也容忍直接给
    原始变量表；``registry`` 为 ``dds_templates.json`` 的内容，``None`` 时读
    本模块同目录的注册表（可用 :data:`REGISTRY_ENV` 覆盖路径）。
    """
    buckets = _as_classified(classified)
    templates = _templates_of(registry if registry is not None else _load_registry())
    s_params = buckets["s_params"]
    dc = buckets["dc"]

    if s_params:
        if not templates:
            return {
                "kind": "blank",
                "template": "",
                "reason": ("数据集有 S 参数 %s，但模板注册表缺失或为空"
                           "（dds_templates.json 未生成/已损坏），退回空白页（blank）。"
                           % _names_text(s_params)),
            }
        candidates = []
        for name, entry in templates.items():
            if not isinstance(entry, dict) or not entry.get("insert_ok"):
                continue
            traces, _valid, ratio = _entry_stats(entry)
            if traces <= 0 or ratio < MIN_VALID_RATIO or not _is_s_template_name(name):
                continue
            candidates.append((_template_score(name, entry), name, entry))
        if candidates:
            name, entry = _pick_best(candidates)
            traces, valid, ratio = _entry_stats(entry)
            reason = (
                "数据集有 S 参数 %s；选模板 %s（insert_ok，%d/%d 条自带曲线在该数据集"
                "上可解析、比例 %.0f%%，版式 %s）。模板只提供版式骨架，表达式一律按"
                "你的真实变量重填。"
                % (_names_text(s_params), name, valid, traces, ratio * 100.0,
                   _layout_text(entry)))
            if dc:
                reason += "另有直流变量 %s，已用矩形图承载，不再套 DC 模板。" % _names_text(dc, 2)
            return {"kind": "template", "template": name, "reason": reason}
        return {
            "kind": "blank",
            "template": "",
            "reason": ("数据集有 S 参数 %s，但注册表里没有 insert_ok 且曲线可解析比例"
                       " ≥ %d%% 的 SP_*/S_Params_* 模板（共检查 %d 个模板），"
                       "退回空白页（blank）以免套上全错的版式。"
                       % (_names_text(s_params), int(MIN_VALID_RATIO * 100), len(templates))),
        }

    if dc:
        entry = templates.get(DC_TEMPLATE)
        if isinstance(entry, dict) and entry.get("insert_ok"):
            traces, valid, _ratio = _entry_stats(entry)
            reason = (
                "数据集只有直流变量 %s；选 %s 作版式骨架（%s）。该模板自带表达式是别的 "
                "testbench 的变量名（%d/%d 条可解析），只复用版式，表达式按你的变量重填。"
                % (_names_text(dc), DC_TEMPLATE, _layout_text(entry), valid, traces))
            return {"kind": "template", "template": DC_TEMPLATE, "reason": reason}
        return {
            "kind": "blank",
            "template": "",
            "reason": ("数据集只有直流变量 %s，但注册表里没有可用的 %s，退回空白页"
                       "（blank）由 plots 自己摆图。"
                       % (_names_text(dc), DC_TEMPLATE)),
        }

    return {
        "kind": "blank",
        "template": "",
        "reason": "既没有 S/Y/Z 参数也没有可识别的直流变量，退回空白页（blank），由 plots 自行摆图。",
    }


# ---------------------------------------------------------------------------
# 契约 §11 —— 一键规格
# ---------------------------------------------------------------------------
def _clamp_max_plots(value):
    try:
        number = int(value)
    except (TypeError, ValueError):
        return DEFAULT_MAX_PLOTS
    if number <= 0:
        return DEFAULT_MAX_PLOTS
    return min(number, MAX_PLOTS_LIMIT)


def _grid_for(count):
    cols = 2 if count >= 2 else 1
    rows = (count + cols - 1) // cols
    return {"rows": max(1, rows), "cols": max(1, cols)}


def _plan_plots(classified, limit):
    """按重要性排图：S 参数反射（Smith）→ S 参数传输（dB）→ Z/Y → 直流 → 时域 → 其它。"""
    plots = []

    def _add(kind, title, expressions):
        if len(plots) >= limit:
            return
        unique = []
        for expr in expressions:
            if expr and expr not in unique:
                unique.append(expr)
        if unique:
            plots.append({"kind": kind, "title": title, "expressions": unique})

    diagonal = [name for name in classified["s_params"] if _is_diagonal(name)]
    off_diagonal = [name for name in classified["s_params"] if not _is_diagonal(name)]
    for name in diagonal:
        _add("smith", "%s 阻抗轨迹（Smith）" % _short_label(name),
             [dd.dataset_var_to_expression(name)])
    for chunk in _chunked(off_diagonal, 3):
        _add("rect", "%s（dB）" % " / ".join(_short_label(name) for name in chunk),
             ["dB(%s)" % dd.dataset_var_to_expression(name) for name in chunk])
    for key, label in (("z_params", "Z"), ("y_params", "Y")):
        chunks = list(_chunked(classified[key], 3))
        for index, chunk in enumerate(chunks):
            expressions = []
            for name in chunk:
                expr = dd.dataset_var_to_expression(name)
                expressions.append("real(%s)" % expr)
                expressions.append("imag(%s)" % expr)
            title = "%s 参数实部/虚部" % label
            if len(chunks) > 1:
                title += "（%d/%d）" % (index + 1, len(chunks))
            _add("rect", title, expressions)
    for chunk in _chunked(classified["dc"], 4):
        _add("rect", "直流变量", [dd.dataset_var_to_expression(name) for name in chunk])
    for chunk in _chunked(classified["time"], 4):
        _add("rect", "时域波形", [dd.dataset_var_to_expression(name) for name in chunk])
    others = [name for name in classified["other"]
              if name.strip().lower() != "freq" and not _is_non_numeric(name)]
    for chunk in _chunked(others, 4):
        expressions = []
        for name in chunk:
            expr = dd.dataset_var_to_expression(name)
            if not dd.is_real_valued(expr):
                # PortZ[1] 这类"带下标的实数量"会被保守判成复数；包 real() 才画得出来
                expr = "real(%s)" % expr
            expressions.append(expr)
        _add("rect", "其他变量", expressions)
    return plots


def _keep_feasible(plots, dataset, variables):
    """逐图跑一次静态可行性检查，丢掉必然报错的图（正常情况一张都不丢）。"""
    kept, rejected = [], []
    for plot in plots:
        probe = {
            "version": 1,
            "dataset": dataset,
            "skeleton": {"kind": "blank"},
            "plots": [plot],
        }
        verdict = dd.check_spec_feasible(probe, variables)
        if verdict.get("ok"):
            kept.append(plot)
        else:
            rejected.append((plot, verdict.get("problems") or []))
    return kept, rejected


def suggest_spec(dataset, variables, *, registry=None, max_plots=DEFAULT_MAX_PLOTS):
    """按真实变量一键生成可直接渲染的 DisplaySpec。

    返回 ``{"ok": bool, "spec": dict|None, "notes": [...], "warnings": [...],
    "reason": ""}``。成功时 ``spec`` 已过 :func:`dds_display.normalize_spec`
    **且** :func:`dds_display.check_spec_feasible` 为 ``ok``（契约 §11 硬要求）。

    任何输入问题（``variables`` 为空、``dataset`` 缺失/不是绝对路径、
    ``variables`` 里没有可画的因变量…）都转成 ``ok=False`` + 中文 ``reason``，
    **绝不抛异常**。
    """
    result = {"ok": False, "spec": None, "notes": [], "warnings": [], "reason": ""}
    limit = _clamp_max_plots(max_plots)
    names = _variable_names(variables)
    if not names:
        result["reason"] = (
            "数据集中没有可用变量（variables 为空）：无法生成展示规格；"
            "请先 read_dataset / read_traces 拿到真实变量名再画（契约 §12 第 1 条）。")
        return result

    dataset_text = dataset.strip() if isinstance(dataset, str) else ""
    if not dataset_text:
        result["reason"] = "缺少 dataset（数据集绝对路径），无法生成展示规格。"
        return result
    if not os.path.isabs(dataset_text):
        result["reason"] = ("dataset 必须是绝对路径（契约 §1.1），收到 %r；"
                            "无法生成展示规格。" % (dataset_text,))
        return result

    classified = classify_variables(names)
    admitted, dropped, non_numeric = _admit_names(names)
    if non_numeric:
        result["warnings"].append(
            "跳过 %d 个非数值变量（%s）：端口名/字符串类变量 DDS 画不出曲线，"
            "不能进表达式。" % (len(non_numeric), _names_text(non_numeric, 3)))
    if dropped:
        result["warnings"].append(
            "跳过 %d 个变量（%s）：变量名无法被 expression_variable_refs 原样反推，"
            "静态可行性检查会误报“变量不存在”；如需画请显式给出表达式。"
            % (len(dropped), _names_text(dropped, 3)))
    classified = classify_variables(admitted)

    plots = _plan_plots(classified, limit)
    if not plots:
        result["reason"] = (
            "变量 %s 里没有可画的因变量数据（只有 freq 这类独立变量/被跳过的名字）："
            "无法自动生成展示规格，请在 plots 里显式指定表达式。"
            % _names_text(names, 5))
        return result

    plots, rejected = _keep_feasible(plots, dataset_text, variables)
    if rejected:
        result["warnings"].append(
            "已丢弃 %d 张无法通过静态可行性检查的图：%s"
            % (len(rejected), rejected[0][1][0] if rejected[0][1] else ""))
    if not plots:
        result["reason"] = "生成的所有图都未通过静态可行性检查，无法给出展示规格。"
        return result

    skeleton = recommend_skeleton(classified, registry=registry)
    spec_skeleton = {"kind": skeleton["kind"], "trim_extra_plots": True}
    if skeleton.get("template"):
        spec_skeleton["template"] = skeleton["template"]
    spec = {
        "version": 1,
        "dataset": dataset_text,
        "page": dd.DEFAULT_PAGE_NAME,
        "skeleton": spec_skeleton,
        "plots": plots,
    }
    if skeleton["kind"] != "template":
        spec["grid"] = _grid_for(len(plots))

    result["notes"].append(skeleton["reason"])
    result["notes"].append(
        "共 %d 张图：%s" % (len(plots),
                           "、".join("%s（%s）" % (plot["kind"], plot["title"]) for plot in plots)))

    template = skeleton.get("template")
    if template:
        entry = _templates_of(registry if registry is not None else _load_registry()).get(template)
        if isinstance(entry, dict):
            traces, valid, _ratio = _entry_stats(entry)
            if traces and valid < traces:
                result["warnings"].append(
                    "模板 %s 自带曲线在本数据集上只有 %d/%d 条可解析；"
                    "这些表达式不会写进 spec，只复用版式。" % (template, valid, traces))
            if template == DC_TEMPLATE:
                result["warnings"].append(
                    "直流/时域分类靠变量名启发式识别（ADS 数据集不标注分析类型），"
                    "若分错请在 plots 里手工指定。")
    elif classified["s_params"]:
        result["notes"].append(
            "未套模板：注册表缺失或无合适的 S 参数模板，改用空白页 + 网格布局。")

    try:
        norm = dd.normalize_spec(spec)
    except dd.SpecError as exc:
        result["reason"] = "生成的规格未通过 normalize_spec：%s" % (exc,)
        result["warnings"].append(str(exc))
        return result

    verdict = dd.check_spec_feasible(norm, variables)
    if not verdict.get("ok"):
        result["spec"] = norm
        problems = verdict.get("problems") or []
        result["warnings"].extend(str(item) for item in problems)
        result["reason"] = ("生成的规格未通过静态可行性检查：%s"
                            % (problems[0] if problems else "未知原因"))
        return result

    result["ok"] = True
    result["spec"] = norm
    return result
