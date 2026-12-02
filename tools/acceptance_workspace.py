#!/usr/bin/env python3
"""隔离验收工程构建器 —— 优化回路实机验收（第三波 B 路）。

为 ``run_optimization`` 生成一份**完全机读**的建图/优化计划：
独立的 ADS workspace + 参数化 RC 低通 cell（S 参数仿真）+ 与
``backend/design_metrics`` 指标口径对齐的 objectives/constraints。

用法
----
  python tools/acceptance_workspace.py --plan            # 计划 JSON -> stdout
  python tools/acceptance_workspace.py --plan --out p.json
  python tools/acceptance_workspace.py --apply --yes     # 经 toolserver 真建
                                                         # （ADS 就绪后由 lead 执行）
  可选 --workspace PATH 覆盖默认验收工作区路径（仍受隔离检查约束）。

设计依据（数值可由本文件 ``rc_lowpass_sparams`` 复算，零第三方依赖）
------------------------------------------------------------------
电路：50 Ohm 端口系统中单级 RC 低通（PORT1 - 串联 R1 - 节点 - 并联 C1 - PORT2，
C1 对地）。二端口 ABCD 级联（串联 R、并联 Zc）：

    S21 = 2 / (A + B/Z0 + C*Z0 + D),  S11 = (A + B/Z0 - C*Z0 - D) / 同分母
    A = 1 + R/Zc, B = R, C = 1/Zc, D = 1, Zc = 1/(j*2*pi*f*C)

名义点 R1=10 Ohm、C1=2 pF 时带内(0.1-0.5 GHz) S11 最大约 -16.8 dB（满足
<= -15 dB 约束，可行点实证），S21 带内最差约 -0.95 dB；S21 最大化与平坦度
目标把 R1/C1 推向减小（最优趋变量下界角），R1/C1 同增大时带内 S11 急剧恶化
—— 约束逐点评估、能区分可行/不可行。变量范围 R1∈[1,200] Ohm、
C1∈[0.5,100] pF 覆盖可行区两翼。

变量名 R1/C1 挂在 VAR1 上，元件实例名 Rser/Csh 与变量名刻意区分（沿用
tests/fm_sc_case.py 的命名惯例，避免实例名与表达式变量同名带来的歧义）。

纪律：本文件只生成/校验/执行计划，绝不创建真实 ADS workspace 目录（目录由
step 1 ``create_workspace`` 在 --apply 经 toolserver 执行时创建）。模块顶层
零第三方依赖、零后端 import；后端仅在 ``--apply`` 路径内懒加载。
"""
from __future__ import annotations

import argparse
import cmath
import json
import math
import os
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]

# ---------------------------------------------------------------------------
# 计划常量（单一事实来源；plan JSON 全部由此构造）
# ---------------------------------------------------------------------------

PLAN_VERSION = 1

# 验收工作区：独立目录，绝不指向用户工程（见 check_workspace_isolation）。
DEFAULT_WORKSPACE_PATH = r"E:\ADS\Work\ads_agent_acc"
LIBRARY = "acc_lib"
CELL = "acc_rc_lowpass"
VIEW = "schematic"

# 目标频段（objectives/constraints 共用）。design_job.normalize_band 接受该格式。
BAND_GHZ = {"start": 0.1, "stop": 0.5, "unit": "GHz"}

# S 参数仿真控制器：0.1-2 GHz、精确 201 点（(2.0-0.1)/0.0095 + 1 = 201）。
SCAN_START = "0.1 GHz"
SCAN_STOP = "2 GHz"
SCAN_STEP = "0.0095 GHz"
SCAN_POINTS = 201

# 参数空间（连续变量，键 = VAR1 变量名 = run_optimization.parameter_space 键）。
PARAM_SPACE = {
    "R1": {"min": 1.0, "max": 200.0, "unit": "Ohm"},
    "C1": {"min": 0.5, "max": 100.0, "unit": "pF"},
}
VAR_NAME = "VAR1"
VAR_VALUES = {"R1": "10 Ohm", "C1": "2 pF"}

# 目标/约束（expr 与 read_traces 的表达式精确一致；band/kind 为
# opt_orchestrator._METRIC_HINT_KEYS 提示键，由 _metric_spec 翻译）。
OBJECTIVES = [
    {
        "expr": "dB(S(2,1))",
        "direction": "maximize",
        "weight": 1.0,
        "band": dict(BAND_GHZ),
    },
    {
        "expr": "dB(S(2,1))",
        "direction": "minimize",
        "weight": 0.5,
        "kind": "flatness_in_band",
        "band": dict(BAND_GHZ),
    },
]
CONSTRAINTS = [
    {
        "expr": "dB(S(1,1))",
        "op": "<=",
        "value": -15.0,
        "band": dict(BAND_GHZ),
    },
]
METHOD = "bayes"
BUDGET = {"max_sims": 24, "wall_clock_s": 3600}
SEED = 2026

# 镜像 backend/tools.py 的规则常量（测试会与源码对拍抓漂移）。
_CONSTRAINT_OPS = (">=", "<=", ">", "<", "==")
_WALL_CLOCK_MAX_S = 14400

# 真实 master 名（权威样例 tests/fm_sc_case.py 已验证）。
M_TERM = "ads_simulation:TermG"
M_R = "ads_rflib:R"
M_C = "ads_rflib:C"
M_SP = "ads_simulation:S_Param"
M_GND = "ads_rflib:GROUND"
VERIFIED_MASTERS = {M_TERM, M_R, M_C, M_SP, M_GND}

# 引脚白名单（fm_sc_case 实测：TermG 单脚 "1" 地隐含；R/C 为 1/2；GROUND 脚 "1"；
# S_Param 无引脚不得进 connections）。
PIN_WHITELIST = {
    M_TERM: {"1"},
    M_R: {"1", "2"},
    M_C: {"1", "2"},
    M_GND: {"1"},
    M_SP: set(),
}

# build_schematic 的 metric 翻译规则里可能出现的 kind 全集（与
# backend/design_metrics.KINDS 对齐；测试会拿源码 KINDS 对拍抓漂移）。
KNOWN_METRIC_KINDS = (
    "min_in_band",
    "max_in_band",
    "mean_in_band",
    "flatness_in_band",
    "bandwidth_above",
    "value_at",
)


# ---------------------------------------------------------------------------
# 电路数学模型（零依赖，计划数字与测试共用同一实现）
# ---------------------------------------------------------------------------

def rc_lowpass_sparams(freq_hz: float, r_ohm: float, c_farad: float,
                       z0: float = 50.0) -> tuple[float, float]:
    """50 Ohm 系统中 RC 低通二端口的 (S11_dB, S21_dB)。

    ABCD 级联：串联电阻 R 后接并联电容 C（对地）。端口 Term1/Term2 均为
    50 Ohm TermG。freq_hz 必须 > 0。
    """
    if freq_hz <= 0 or r_ohm < 0 or c_farad <= 0:
        raise ValueError("freq_hz>0, r_ohm>=0, c_farad>0 required")
    zc = 1.0 / (2j * math.pi * freq_hz * c_farad)
    a = 1.0 + r_ohm / zc
    b = r_ohm + 0.0j
    c = 1.0 / zc + 0.0j
    d = 1.0 + 0.0j
    den = a + b / z0 + c * z0 + d
    s21 = 2.0 / den
    s11 = (a + b / z0 - c * z0 - d) / den
    return 20.0 * math.log10(abs(s11)), 20.0 * math.log10(abs(s21))


def scan_freqs_hz() -> list[float]:
    """SP1 扫描的 201 个频点（Hz），与 SCAN_START/STOP/STEP 一致。"""
    f0 = 0.1e9
    f1 = 2.0e9
    step = 0.0095e9
    return [f0 + k * step for k in range(SCAN_POINTS)]


def band_freqs_hz(n: int = 17) -> list[float]:
    """目标频段 [0.1, 0.5] GHz 内的采样点（含端点），供可行域自查。"""
    return [0.1e9 + (0.4e9) * k / (n - 1) for k in range(n)]


def nominal_band_stats(r_ohm: float = 10.0, c_pf: float = 2.0) -> dict:
    """名义点带内统计（S21 最差/最好 dB、S11 最差 dB）——写进 plan 的依据数字。"""
    ys21 = []
    ys11 = []
    for f in band_freqs_hz():
        s11_db, s21_db = rc_lowpass_sparams(f, r_ohm, c_pf * 1e-12)
        ys21.append(s21_db)
        ys11.append(s11_db)
    return {
        "r_ohm": r_ohm,
        "c_pf": c_pf,
        "s21_min_in_band_db": round(min(ys21), 2),
        "s21_max_in_band_db": round(max(ys21), 2),
        "s11_max_in_band_db": round(max(ys11), 2),
        "constraint_value_db": CONSTRAINTS[0]["value"],
    }


# ---------------------------------------------------------------------------
# 计划构造（纯函数；不触文件系统、不 import 后端）
# ---------------------------------------------------------------------------

def _metric_plan() -> dict:
    """静态写出 _metric_spec 的翻译结果；tests 用 opt_orchestrator 真跑对拍。"""
    return {
        "band": dict(BAND_GHZ),
        "objectives": [
            {"id": "obj0", "expr": "dB(S(2,1))", "kind": "min_in_band",
             "band": dict(BAND_GHZ)},
            {"id": "obj1", "expr": "dB(S(2,1))", "kind": "flatness_in_band",
             "band": dict(BAND_GHZ)},
        ],
        "constraints": [
            {"id": "con0", "expr": "dB(S(1,1))", "kind": "max_in_band",
             "band": dict(BAND_GHZ)},
        ],
        "translation_rule": (
            "opt_orchestrator._metric_spec：显式 kind 照用；给 band 时按方向"
            "翻译（maximize→min_in_band，constraint minimize→max_in_band）；"
            "score=Σ weight*actual*(+1 minimize/-1 maximize)；约束不满足→该点"
            " infeasible。"
        ),
    }


def create_workspace_args(workspace_path: str) -> dict:
    """backend/tools.py create_workspace 的完整参数。

    不带 force：目标已存在时工具拒绝（reason=exists）—— 防止误清已有目录。
    """
    return {"path": workspace_path, "library": LIBRARY, "open": True}


def build_schematic_args() -> dict:
    """addon/ads_agent/ads_ops.build_schematic 的完整参数（真实 schema）。

    - master 名全部取自 tests/fm_sc_case.py 验证过的白名单。
    - VAR1 变量名（R1/C1）与 parameter_space 键一致；元件参数以表达式引用。
    - layout="auto" 需空设计或 recreate=True（R-20）—— 此处 recreate=True，
      步骤可重复执行。
    - netlist 门禁（netlist_check）由 build_schematic 保存后自动执行，
      无引脚实例（S_Param/VAR）与 GROUND 自动处理，计划内无需单独步骤。
    """
    return {
        "library": LIBRARY,
        "cell": CELL,
        "view": VIEW,
        "recreate": True,
        "layout": "auto",
        "instances": [
            {"master": M_TERM, "name": "PORT1",
             "params": {"Num": "1", "Z": "50 Ohm", "Noise": "Yes"}},
            {"master": M_R, "name": "Rser",
             "params": {"R": "R1", "Noise": "Yes"}},
            {"master": M_C, "name": "Csh", "params": {"C": "C1"}},
            {"master": M_TERM, "name": "PORT2",
             "params": {"Num": "2", "Z": "50 Ohm", "Noise": "Yes"}},
            {"master": M_SP, "name": "SP1",
             "params": {"CalcS": "yes", "Start": SCAN_START, "Stop": SCAN_STOP,
                        "Step": SCAN_STEP}},
            {"master": M_GND, "name": "G1"},
        ],
        "var": {"name": VAR_NAME, "values": dict(VAR_VALUES)},
        "connections": [
            {"a": ["PORT1", "1"], "b": ["Rser", "1"]},
            {"a": ["Rser", "2"], "b": ["Csh", "1"]},
            {"a": ["Csh", "1"], "b": ["PORT2", "1"]},
            {"a": ["Csh", "2"], "b": ["G1", "1"]},
        ],
    }


def run_optimization_args(workspace_path: str) -> dict:
    """backend/tools.py run_optimization 的 args 全文。"""
    return {
        "workspace": workspace_path,
        "library": LIBRARY,
        "cell": CELL,
        "view": VIEW,
        "parameter_space": {
            k: dict(v) for k, v in PARAM_SPACE.items()
        },
        "objectives": [dict(o) for o in OBJECTIVES],
        "constraints": [dict(c) for c in CONSTRAINTS],
        "method": METHOD,
        "budget": dict(BUDGET),
        "seed": SEED,
    }


def build_plan(workspace_path: str = DEFAULT_WORKSPACE_PATH) -> dict:
    """组装完整验收计划（纯函数）。"""
    nominal = nominal_band_stats()
    steps = [
        {"step": 1, "tool": "create_workspace",
         "args": create_workspace_args(workspace_path)},
        {"step": 2, "tool": "build_schematic", "args": build_schematic_args()},
        {"step": 3, "tool": "run_optimization",
         "args": run_optimization_args(workspace_path)},
    ]
    return {
        "plan_version": PLAN_VERSION,
        "generator": "tools/acceptance_workspace.py",
        "description": (
            "优化回路实机验收 B 路：独立 workspace acc_lib/acc_rc_lowpass，"
            "参数化 RC 低通 + S 参数仿真（0.1-2 GHz、201 点），bayes 优化在"
            " S11<=-15dB(带内) 约束下最大化带内 S21 并压平带内起伏。"
        ),
        "workspace": {
            "path": workspace_path,
            "library": LIBRARY,
            "cell": CELL,
            "view": VIEW,
        },
        "circuit": {
            "topology": "PORT1(TermG,#1) - Rser(R=R1,串联) - 节点n1 - "
                        "PORT2(TermG,#2)；n1 - Csh(C=C1,并联对地) - G1(GROUND)",
            "variables": {k: {"var": VAR_NAME, "nominal": VAR_VALUES[k],
                              "unit": PARAM_SPACE[k]["unit"]}
                          for k in PARAM_SPACE},
            "s_param_scan": {"start": SCAN_START, "stop": SCAN_STOP,
                             "step": SCAN_STEP, "points": SCAN_POINTS},
            "nominal_band_stats": nominal,
            "rationale": [
                "ABCD 级联模型：串联 R + 并联 Zc，S21=2/(A+B/Z0+C*Z0+D)，"
                "S11=(A+B/Z0-C*Z0-D)/同分母（rc_lowpass_sparams 可复算）。",
                "约束可行域非空：名义点 R1=10 Ohm/C1=2 pF 带内 S11 最大 "
                f"{nominal['s11_max_in_band_db']} dB <= "
                f"{nominal['constraint_value_db']} dB（带内 S21 最差 "
                f"{nominal['s21_min_in_band_db']} dB）。",
                "S21 最大化与平坦度把 R1/C1 推向减小（最优趋下界角）；"
                "R1/C1 同增大时带内 S11 急剧恶化 —— 约束逐点评估、能区分"
                "可行/不可行，但不改变最优角。",
                "变量上下限覆盖可行区两翼：R1∈[1,200] Ohm、C1∈[0.5,100] pF。",
            ],
        },
        "metric_plan": _metric_plan(),
        "run_optimization_args": steps[2]["args"],
        "steps": steps,
    }


# ---------------------------------------------------------------------------
# 隔离检查与计划校验
# ---------------------------------------------------------------------------

def check_workspace_isolation(workspace_path: str,
                              project_root: str | None = None) -> None:
    """验收工作区路径隔离性检查；违规抛 ValueError。

    规则：绝对路径且带盘符；不得等于/嵌套于项目根之下；不得包含项目根；
    不得是盘根目录。
    """
    root = os.path.normcase(os.path.abspath(
        project_root or str(PROJECT_ROOT)))
    ws = os.path.normcase(os.path.normpath(str(workspace_path or "")))
    if not os.path.isabs(str(workspace_path or "")):
        raise ValueError(f"workspace 路径必须是绝对路径: {workspace_path!r}")
    drive, _ = os.path.splitdrive(ws)
    if not drive:
        raise ValueError(f"workspace 路径必须带盘符: {workspace_path!r}")
    if ws == drive + os.sep:
        raise ValueError(f"workspace 不得是盘根目录: {workspace_path!r}")
    root_with = root.rstrip(os.sep) + os.sep
    if ws == root or ws.startswith(root_with):
        raise ValueError(
            f"workspace 不得等于/嵌套于项目根 {root!r} 之下: {workspace_path!r}")
    ws_with = ws.rstrip(os.sep) + os.sep
    if root == ws or root.startswith(ws_with):
        raise ValueError(
            f"workspace 不得包含项目根 {root!r}: {workspace_path!r}")


def _check_build_schematic_args(args: dict, errors: list) -> None:
    for key in ("library", "cell", "instances", "var", "connections"):
        if key not in args:
            errors.append(f"build_schematic.args 缺少 {key}")
            return
    if args["library"] != LIBRARY or args["cell"] != CELL:
        errors.append("build_schematic library/cell 与 workspace 不一致")
    inst_names: dict[str, str] = {}
    for inst in args["instances"]:
        name = inst.get("name", "")
        master = inst.get("master", "")
        if master not in VERIFIED_MASTERS:
            errors.append(f"实例 {name!r} master 不在已验证白名单: {master!r}")
        if name in inst_names:
            errors.append(f"实例名重复: {name!r}")
        inst_names[name] = master
        for pin_key in ("x", "y"):
            if pin_key in inst:
                errors.append(f"实例 {name!r} 不应带坐标（layout=auto）")
    var = args["var"]
    values = var.get("values") or {}
    if not values:
        errors.append("var.values 不能为空")
    if sorted(values) != sorted(PARAM_SPACE):
        errors.append(f"var.values 键 {sorted(values)} != parameter_space 键 "
                      f"{sorted(PARAM_SPACE)}")
    # 元件参数引用的表达式 token 必须是 VAR 变量
    referenced = set()
    for inst in args["instances"]:
        for v in (inst.get("params") or {}).values():
            token = str(v).strip()
            if token in values:
                referenced.add(token)
    missing = referenced - set(values)
    if missing:
        errors.append(f"参数引用了未定义的 VAR 变量: {sorted(missing)}")
    unused = set(values) - referenced
    if unused:
        errors.append(f"VAR 变量未被任何元件参数引用: {sorted(unused)}")
    for conn in args["connections"]:
        for side in ("a", "b"):
            name, pin = conn[side][0], str(conn[side][1])
            master = inst_names.get(name)
            if master is None:
                errors.append(f"connection 引用未知实例: {name!r}")
                continue
            allowed = PIN_WHITELIST.get(master)
            if allowed is not None and pin not in allowed:
                errors.append(f"实例 {name!r}({master}) 引脚 {pin!r} 不在白名单")
            if master == M_SP:
                errors.append(f"S_Param 无引脚，不得进 connections: {name!r}")
    # 仿真控制器与目标频段、点数一致性
    sp = next((i for i in args["instances"] if i["master"] == M_SP), None)
    if sp is None:
        errors.append("缺少 S_Param 仿真控制器实例")
    else:
        p = sp["params"]
        if (p.get("Start"), p.get("Stop"), p.get("Step")) != \
                (SCAN_START, SCAN_STOP, SCAN_STEP):
            errors.append("S_Param Start/Stop/Step 与计划常量不一致")


def _check_run_optimization_args(args: dict, errors: list) -> None:
    """镜像 backend/tools.py _validate_run_optimization_args 的硬规则（本地版）。"""
    for key in ("workspace", "library", "cell"):
        if not str(args.get(key) or "").strip():
            errors.append(f"run_optimization 缺少必填 {key}")
    ps = args.get("parameter_space") or {}
    if not ps:
        errors.append("parameter_space 不能为空")
    for name, dim in ps.items():
        lo, hi = dim.get("min"), dim.get("max")
        if not isinstance(lo, (int, float)) or not isinstance(hi, (int, float)):
            errors.append(f"parameter_space.{name} min/max 必须是数值")
        elif not lo < hi:
            errors.append(f"parameter_space.{name} 要求 min<max")
        if dim.get("log") and not (isinstance(lo, (int, float)) and lo > 0):
            errors.append(f"parameter_space.{name} log=True 要求 min>0")
    objs = args.get("objectives") or []
    if not objs:
        errors.append("objectives 不能为空")
    for i, o in enumerate(objs):
        if not str(o.get("expr") or "").strip():
            errors.append(f"objectives[{i}].expr 不能为空")
        if o.get("direction") not in ("minimize", "maximize"):
            errors.append(f"objectives[{i}].direction 非法: {o.get('direction')!r}")
        w = o.get("weight", 1.0)
        if not isinstance(w, (int, float)) or w < 0:
            errors.append(f"objectives[{i}].weight 必须 >= 0")
        band = o.get("band")
        if band is not None and not _band_shape_ok(band):
            errors.append(f"objectives[{i}].band 形状非法")
    for i, c in enumerate(args.get("constraints") or []):
        if not str(c.get("expr") or "").strip():
            errors.append(f"constraints[{i}].expr 不能为空")
        if c.get("op") not in _CONSTRAINT_OPS:
            errors.append(f"constraints[{i}].op 非法: {c.get('op')!r}")
        if not isinstance(c.get("value"), (int, float)):
            errors.append(f"constraints[{i}].value 必须是数值")
        band = c.get("band")
        if band is not None and not _band_shape_ok(band):
            errors.append(f"constraints[{i}].band 形状非法")
    if args.get("method") not in ("sweep", "random", "bayes"):
        errors.append(f"method 非法: {args.get('method')!r}")
    budget = args.get("budget") or {}
    ms = budget.get("max_sims")
    if not isinstance(ms, int) or isinstance(ms, bool) or ms < 2:
        errors.append("budget.max_sims 必须是 int 且 >= 2")
    wc = budget.get("wall_clock_s")
    if not isinstance(wc, (int, float)) or isinstance(wc, bool) \
            or not 0 < wc <= _WALL_CLOCK_MAX_S:
        errors.append(f"budget.wall_clock_s 必须 0<x<={_WALL_CLOCK_MAX_S}")
    seed = args.get("seed")
    if seed is not None and not isinstance(seed, int):
        errors.append("seed 必须是 int")


def _band_shape_ok(band: dict) -> bool:
    return (isinstance(band, dict)
            and isinstance(band.get("start"), (int, float))
            and isinstance(band.get("stop"), (int, float))
            and band["start"] < band["stop"]
            and isinstance(band.get("unit"), str) and bool(band["unit"]))


def validate_plan(plan: dict) -> list[str]:
    """机读计划校验；返回错误清单（空列表 = 通过）。"""
    errors: list[str] = []
    if plan.get("plan_version") != PLAN_VERSION:
        errors.append(f"plan_version 应为 {PLAN_VERSION}")
    ws = plan.get("workspace") or {}
    for key in ("path", "library", "cell", "view"):
        if not str(ws.get(key) or "").strip():
            errors.append(f"workspace.{key} 不能为空")
    try:
        check_workspace_isolation(ws.get("path", ""))
    except ValueError as exc:
        errors.append(str(exc))
    if ws.get("library") != LIBRARY or ws.get("cell") != CELL:
        errors.append("workspace library/cell 与计划常量不一致")

    steps = plan.get("steps") or []
    if [s.get("tool") for s in steps] != \
            ["create_workspace", "build_schematic", "run_optimization"]:
        errors.append("steps 必须依次为 create_workspace/build_schematic/"
                      "run_optimization")
    else:
        if steps[0]["args"].get("path") != ws.get("path"):
            errors.append("create_workspace.path != workspace.path")
        if steps[0]["args"].get("library") != ws.get("library"):
            errors.append("create_workspace.library != workspace.library")
        _check_build_schematic_args(steps[1]["args"], errors)
        if plan.get("run_optimization_args") != steps[2]["args"]:
            errors.append("run_optimization_args 与 steps[run_optimization].args"
                          " 不一致")
        _check_run_optimization_args(steps[2]["args"], errors)

    mp = plan.get("metric_plan") or {}
    for group in ("objectives", "constraints"):
        for m in mp.get(group) or []:
            if m.get("kind") not in KNOWN_METRIC_KINDS:
                errors.append(f"metric_plan.{group} kind 非法: {m.get('kind')!r}")
            if not str(m.get("expr") or "").strip():
                errors.append(f"metric_plan.{group} 条目缺少 expr")
    return errors


# ---------------------------------------------------------------------------
# --apply：经 toolserver 真建（后端懒加载；本会话不执行）
# ---------------------------------------------------------------------------

def _postcondition_failures(name: str, result: dict) -> list[str]:
    """步骤后置条件门；返回不满足项清单（空 = 通过）。

    create_workspace 的"note 型半失败"（工具返回 success 但建库/开库
    实际未发生）必须当场拦下 —— 否则几十秒后才在 build_schematic 炸出
    误导性的 "The library is not open"。
    """
    if name != "create_workspace":
        return []
    failures: list[str] = []
    if result.get("library_created") != LIBRARY:
        failures.append(f"library_created={result.get('library_created')!r}"
                        f"（期望 {LIBRARY!r}）")
    if result.get("workspace_open") is not True:
        failures.append(f"workspace_open={result.get('workspace_open')!r}"
                        "（期望 True）")
    return failures


def _abort(msg: str) -> None:
    print(msg, file=sys.stderr)
    raise SystemExit(1)


def apply_plan(plan: dict, execute=None) -> list[dict]:
    """按 plan.steps 顺序经 toolserver 执行；返回逐步结果。

    ADS 侧工具走 tools.call()；本地工具（run_optimization）走
    tools.run_optimization_handler()。判据分步（R6）：run_optimization
    以 ok 为唯一成功判据（ok=True 时 error 只作备注展示在 stderr，不
    单独判失败 —— R5：done 作业可能携带非致命备注，如编排器把收敛语
    写进 error）；其余 ADS 侧步骤（create_workspace/build_schematic
    等）以 error 键为失败信号 —— 真实返回体没有 ok 键（ads_ops.py
    :968-980）。任一步失败即中止；create_workspace 成功后还必须通过
    后置条件门（library_created == LIBRARY 且 workspace_open is True），
    否则同样中止 —— 绝不带病进 build_schematic。execute 可注入
    （离线测试用假工具）。
    """
    if execute is None:
        backend_dir = str(PROJECT_ROOT / "backend")
        if backend_dir not in sys.path:
            sys.path.insert(0, backend_dir)
        import config  # noqa: PLC0415 — 懒加载，保持 --plan 零后端依赖
        import tools  # noqa: PLC0415

        cfg = config.load()

        def execute(name, args, _cfg=cfg):
            if tools.is_local(name):
                if name != "run_optimization":
                    raise SystemExit(f"未登记的本地工具: {name}")
                return tools.run_optimization_handler(_cfg, args)
            return tools.call(_cfg, name, args)

    results: list[dict] = []
    for step in plan["steps"]:
        name = step["tool"]
        args = step["args"]
        result = execute(name, args)
        results.append({"step": step["step"], "tool": name, "result": result})
        if not isinstance(result, dict):
            _abort(f"step {step['step']} ({name}) 返回非 dict: {result!r}；"
                   "后续步骤已中止。")
        if name == "run_optimization":
            # ok 是 run_optimization handler summary 的契约字段（R5）：
            # ok=True 即成功，error 只作备注展示不判失败。
            if result.get("ok") is not True:
                reason = (result.get("fail_reason") or result.get("error")
                          or f"ok 缺失或非 True: {result.get('ok')!r}")
                _abort(f"step {step['step']} ({name}) 失败: {reason}；"
                       "后续步骤已中止。")
            if result.get("error"):
                # ok=True 携带的 error 是非致命备注：只展示，不中止。
                print(f"step {step['step']} ({name}) 备注: "
                      f"{result['error']!r}", file=sys.stderr)
        elif result.get("error"):
            # ADS 侧真实工具返回体没有 ok 键（ads_ops.py:968-980），
            # error 才是失败信号（R6）；error 缺失或 None 均视为成功。
            _abort(f"step {step['step']} ({name}) 失败: "
                   f"{result['error']!r}；后续步骤已中止。")
        failures = _postcondition_failures(name, result)
        if failures:
            notes_raw = (result.get("notes", result.get("note"))
                         if isinstance(result, dict) else None)
            _abort(
                f"step {step['step']} ({name}) 后置条件不满足："
                f"{'；'.join(failures)}；该步 notes 原文: "
                f"{json.dumps(notes_raw, ensure_ascii=False)}；后续步骤已中止。")
    return results


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="生成/校验/执行优化回路实机验收的建图计划（JSON）")
    parser.add_argument("--plan", action="store_true",
                        help="打印建图计划 JSON（默认动作）")
    parser.add_argument("--out", metavar="FILE",
                        help="计划写入 FILE 而非 stdout")
    parser.add_argument("--workspace", metavar="PATH",
                        default=DEFAULT_WORKSPACE_PATH,
                        help=f"覆盖验收工作区路径（默认 {DEFAULT_WORKSPACE_PATH}，"
                             "仍受隔离检查约束）")
    parser.add_argument("--apply", action="store_true",
                        help="经 toolserver 真实建图（需要 --yes 确认）")
    parser.add_argument("--yes", action="store_true",
                        help="--apply 的显式确认开关")
    opts = parser.parse_args(argv)

    plan = build_plan(opts.workspace)
    errors = validate_plan(plan)
    if errors:
        for line in errors:
            print(f"[plan-error] {line}", file=sys.stderr)
        return 2

    if opts.apply:
        if not opts.yes:
            print("--apply 会真实创建 ADS workspace 并启动优化回路；"
                  "请加 --yes 显式确认。", file=sys.stderr)
            return 2
        results = apply_plan(plan)
        print(json.dumps({"plan": plan["workspace"], "results": results},
                         ensure_ascii=False, indent=2))
        return 0

    text = json.dumps(plan, ensure_ascii=False, indent=2)
    if opts.out:
        out_path = Path(opts.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(text + "\n", encoding="utf-8")
        print(f"plan written: {out_path} ({len(text)} bytes)", file=sys.stderr)
    else:
        print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
