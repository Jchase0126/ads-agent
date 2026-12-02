"""优化作业编排器（backend/opt_orchestrator.py）。

批量两段式循环（契约《docs/specs/优化回路接口契约.md》§1.3，在**后端
进程**线程里跑，模式抄 design_service；GP/策略步在 compute 子进程跑，因为
compute worker 访问不了 ADS）：

  每批：
    ① 策略步 —— 已评估点（可行 + 违约，复用行不算）< GP_MIN(8) 或
       method != bayes 或 GP 不可用：
       按 spec.method 做无 ML 选点（sweep=网格/LHS 均匀、random=随机均匀；
       log=True 的维在**策略空间**用 log10 值采样）。否则向 compute_manager
       提交内嵌 GP 选点代码（worker 侧 import gp_surrogate.next_batch，
       gp_surrogate.py 由队友 C 开发，本模块只提供调用模板，不做 import 测试）。
       GP 训练集 = 全部已评估点：可行点用分数，违约点用"基准 + 与违约量
       成比例的罚分"（见 _Ctx.penalized_objectives）—— 违约点既进训练集
       也就天然成为禁忌点，GP 才学得到可行域边界在哪。
    ② 执行步 —— 逐点：design_fingerprint（首点登记基线，之后每点核对，
       不一致 → 立即停 design_changed；**结构指纹**——请求带
       exclude_var_values=True，VAR 值归一化后才哈希，参数值变化不触发
       design_changed，结构/控制器/模型变化才触发）→ set_design_variables →
       run_simulation → sim_records 三账登记 → read_traces →
       design_metrics.evaluate（指标求值**只**走它，与 design_service 同一
       表达式契约）→ opt_train_table.append_point → job.points 追加 + save。
    ③ 终止判定 —— cancel_event → cancelled；fingerprint 变 →
       stopped(design_changed)；sims_done ≥ max_sims → done(budget_sims)；
       墙钟超 → timed_out(budget_wall)；连续 stale_batches 批无改进 →
       done(converged)；单批失败率 > 0.5 → stopped(failure_rate)。

单位与编码纪律（契约 §1.3）：
  参数统一内部纯数值 + log 标志。log=True 的维：策略空间 = log10(自然值)，
  采样与 GP 全在 log10 空间做，执行前还原 10^x；带 unit 的参数在调
  set_design_variables 时拼成 "数值 单位" 表达式字符串（如 "2.2 nH"）。

目标分数口径（全模块统一，越小越好）：
  score = Σ_i weight_i * actual_i * s_i，s_i = +1(minimize) / -1(maximize)。
  job.progress.best_objective 与各点的 objective 字段存的都是这个分数。
  任一 objective 的 actual 拿不到（evaluate 判 unknown）→ 该点 objective=None，
  不参与最优比较 —— 宁可没有分数，也不给一个偏的分数。

依赖注入（离线测试的关键，契约允许、任务书要求）：
  * executor    执行步工具封装，默认 ToolExecutor（tools_mod.call）；
  * train_table 训练表模块（append_point），默认延迟 import opt_train_table
    （队友 B 并行开发，可能尚不存在；测试注入假表）；
  * provenance  sim_records 模块（begin/complete/fail/get），默认延迟 import；
  * compute     ComputeManager 实例（GP 选点子进程），默认延迟构造。
  测试通过关键字参数注入替身，**绝不触真实 ADS，也不依赖 B/C 的模块存在**。
"""

from __future__ import annotations

import copy
import math
import os
import random
import threading
import time
import uuid
from contextlib import contextmanager

import design_job
import design_metrics
import optimization_job as oj

#: GP 冷启动门槛：已评估点（可行 + 违约）≤ 8 时不用 GP（契约 §1.3）。
GP_MIN = 8

#: 违约点进 GP 训练集时的罚分口径（见 _Ctx.penalized_objectives）：
#: y = 基准 + 跨度 × (1 + 系数 × 归一化违约量)。
_PENALTY_PER_VIOLATION = 10.0
#: 约束无法判定（曲线缺失/评估 unknown）的等效违约量 —— 比常见违约都大。
_UNVERIFIABLE_VIOLATION = 10.0
#: 不可行点违约量的正下限（严格不等号在边界上越界量为 0 的情形）。
_MIN_VIOLATION = 1e-6

#: 墙钟预算硬上限（契约 §1.6）。
MAX_WALL_CLOCK_S = oj.MAX_WALL_CLOCK_S  # 单一来源：契约 §2 墙钟硬上限

#: GP 选点子进程的超时（提交与等待各用一档，选点本身是纯数值计算，很快）。
GP_TIMEOUT_S = 180

#: batch_k 的合法区间（契约 §1.6：3~8）。
BATCH_K_MIN, BATCH_K_MAX = 3, 8

#: [optimization] 配置默认值（契约 §1.6；真实读取在 D 的 optimization_cfg）。
CONFIG_DEFAULTS = {
    "max_sims": 40,
    "batch_k": 4,
    "wall_clock_s": 3600,
    "stale_batches": 3,
    "enable_bayes": True,
}

_STOP_KIND_STATE = {
    oj.STOP_DESIGN_CHANGED: oj.STATE_STOPPED,
    oj.STOP_FAILURE_RATE: oj.STATE_STOPPED,
    oj.STOP_WORKSPACE_MISMATCH: oj.STATE_STOPPED,
    oj.STOP_USER_CANCEL: oj.STATE_CANCELLED,
    oj.STOP_BUDGET_WALL: oj.STATE_TIMED_OUT,
    oj.STOP_BUDGET_SIMS: oj.STATE_DONE,
    oj.STOP_CONVERGED: oj.STATE_DONE,
    oj.STOP_PLAN_EXHAUSTED: oj.STATE_DONE,
}


class OptOrchestrationError(ValueError):
    """编排入参不合法（缺 executor 所需 cfg、parameter_space 为空等）。"""


class OptPersistenceError(RuntimeError):
    """优化作业状态未能落盘。"""


_active_designs: set[tuple[str, str, str, str]] = set()
_active_designs_lock = threading.Lock()


class _JobStop(Exception):
    """内部控制流：执行步里触发批间终止时抛出，由主循环统一收尾。

    kind 是 oj.STOP_* 词表里的值；message 是给人看的现场说明。
    """

    def __init__(self, kind: str, message: str = ""):
        super().__init__(message or kind)
        self.kind = kind
        self.message = message


# ---------------------------------------------------------------------------
# 配置解析
# ---------------------------------------------------------------------------

def resolve_config(config: dict | None) -> dict:
    """合并 [optimization] 配置与默认值；越界值夹回合法区间。

    config 键与契约 §1.6 一致：max_sims / batch_k / wall_clock_s /
    stale_batches / enable_bayes。真实作业预算以 spec.budget 为准
    （提交时已按配置冻结），这里的值只做兜底。
    """
    raw = dict(config or {})
    try:
        max_sims = max(1, int(raw.get("max_sims") or CONFIG_DEFAULTS["max_sims"]))
    except (TypeError, ValueError):
        max_sims = CONFIG_DEFAULTS["max_sims"]
    try:
        batch_k = int(raw.get("batch_k") or CONFIG_DEFAULTS["batch_k"])
    except (TypeError, ValueError):
        batch_k = CONFIG_DEFAULTS["batch_k"]
    batch_k = max(BATCH_K_MIN, min(BATCH_K_MAX, batch_k))
    try:
        wall = float(raw.get("wall_clock_s") or CONFIG_DEFAULTS["wall_clock_s"])
    except (TypeError, ValueError):
        wall = float(CONFIG_DEFAULTS["wall_clock_s"])
    wall = min(max(wall, 1.0), float(MAX_WALL_CLOCK_S))
    try:
        stale = max(1, int(raw.get("stale_batches") or CONFIG_DEFAULTS["stale_batches"]))
    except (TypeError, ValueError):
        stale = CONFIG_DEFAULTS["stale_batches"]
    enable = raw.get("enable_bayes", CONFIG_DEFAULTS["enable_bayes"])
    if isinstance(enable, str):
        enable = enable.strip().lower() not in ("false", "0", "no", "off", "")
    return {
        "max_sims": max_sims,
        "batch_k": batch_k,
        "wall_clock_s": wall,
        "stale_batches": stale,
        "enable_bayes": bool(enable),
    }


def _job_budget(spec: dict, opts: dict) -> tuple[int, float]:
    """作业预算：spec.budget 优先（提交时冻结），配置只做兜底。"""
    budget = (spec or {}).get("budget") or {}
    try:
        max_sims = int(budget.get("max_sims") or opts["max_sims"])
    except (TypeError, ValueError):
        max_sims = opts["max_sims"]
    try:
        wall = float(budget.get("wall_clock_s") or opts["wall_clock_s"])
    except (TypeError, ValueError):
        wall = opts["wall_clock_s"]
    return max(1, max_sims), min(max(wall, 1.0), float(MAX_WALL_CLOCK_S))


# ---------------------------------------------------------------------------
# 策略空间（log 维在策略空间用 log10 值；执行前还原 10^x）
# ---------------------------------------------------------------------------

def _param_names(spec: dict) -> list[str]:
    """参数名固定按字典序 —— 选点向量、GP 矩阵、日志可复现全靠顺序稳定。"""
    return sorted((spec.get("parameter_space") or {}).keys())


def _strategy_bounds(spec: dict, names: list[str]) -> list[tuple[float, float]]:
    """每维 (lo, hi)，log 维取 log10(min/max)；非法区间直接拒绝。"""
    pspace = spec.get("parameter_space") or {}
    bounds = []
    for name in names:
        entry = pspace[name] or {}
        lo, hi = float(entry.get("min")), float(entry.get("max"))
        if not (math.isfinite(lo) and math.isfinite(hi)) or not lo < hi:
            raise OptOrchestrationError(
                f"参数 {name} 的取值区间非法：[{entry.get('min')}, {entry.get('max')}]")
        if entry.get("log"):
            if lo <= 0 or hi <= 0:
                raise OptOrchestrationError(
                    f"参数 {name} 声明 log=True 但区间含非正值，无法取对数")
            lo, hi = math.log10(lo), math.log10(hi)
        bounds.append((lo, hi))
    return bounds


def _to_strategy(value: float, is_log: bool) -> float:
    """自然值 → 策略空间值（log 维取 log10）。"""
    return math.log10(float(value)) if is_log else float(value)


def _from_strategy(value: float, is_log: bool) -> float:
    """策略空间值 → 自然值（log 维还原 10^x）。"""
    return 10.0 ** float(value) if is_log else float(value)


def _clip(vec: list[float], bounds: list[tuple[float, float]]) -> list[float]:
    """向量逐维夹回界内 —— GP/随机数再多边界情况也不许越界执行。"""
    return [min(max(float(v), lo), hi) for v, (lo, hi) in zip(vec, bounds)]


def _fmt_value(value: float) -> str:
    """数值 → VAR 表达式字符串；.12g 避免二进制尾数（0.30000000000000004）。"""
    return format(float(value), ".12g")


def _format_value(natural: float, unit) -> str:
    """自然值 + 单位 → set_design_variables 的 VAR 表达式。

    带 unit 的拼成 "数值 单位"（如 "2.2 nH"），不带 unit 的就是纯数值
    字符串 —— 与 design_service 的 values 口径一致。
    """
    unit = str(unit or "").strip()
    text = _fmt_value(natural)
    return f"{text} {unit}" if unit else text


def _expr_strings(spec: dict, names: list[str], vec: list[float]) -> dict:
    """策略向量 → set_design_variables 的 values 字典。

    log 维先还原 10^x；带 unit 的参数拼成 "数值 单位"（如 "2.2 nH"），
    不带 unit 的就是纯数值字符串 —— 与 design_service 的 values 口径一致。
    """
    pspace = spec.get("parameter_space") or {}
    values: dict[str, str] = {}
    for name, sv in zip(names, vec):
        entry = pspace[name] or {}
        natural = _from_strategy(sv, bool(entry.get("log")))
        values[name] = _format_value(natural, entry.get("unit"))
    return values


# ---------------------------------------------------------------------------
# 无 ML 选点（sweep=网格/LHS 均匀、random=随机均匀；log 维在对数空间采样）
# ---------------------------------------------------------------------------

def _dim_values(lo: float, hi: float, step: float, cap: int = 200) -> list[float]:
    """一维网格值（含两端点）；step<=0 或步数过大时退化为均匀 cap 段。"""
    step = float(step)
    if step <= 0 or (hi - lo) / step > cap:
        return [lo + i / cap * (hi - lo) for i in range(cap)] + [hi]
    n = int(math.floor((hi - lo) / step + 1e-9)) + 1
    vals = [lo + i * step for i in range(n)]
    if n > 1 and math.isclose(vals[-1], hi, rel_tol=1e-12):
        vals[-1] = hi
    else:
        vals.append(hi)
    return vals


def _lhs_unit(total: int, dims: int, rng: random.Random) -> list[list[float]]:
    """拉丁超立方：每维把 [0,1] 均分 total 层，层内随机 + 层序随机置换。"""
    columns = []
    for _ in range(dims):
        strata = [(i + rng.random()) / total for i in range(total)]
        rng.shuffle(strata)
        columns.append(strata)
    return [[columns[j][i] for j in range(dims)] for i in range(total)]


def _scale_unit(plan: list[list[float]], bounds: list[tuple[float, float]]) -> list[list[float]]:
    return [[lo + u * (hi - lo) for u, (lo, hi) in zip(row, bounds)]
            for row in plan]


def build_sweep_plan(spec: dict, names: list[str],
                     bounds: list[tuple[float, float]],
                     total: int, rng: random.Random) -> list[list[float]]:
    """method=sweep 的整场计划：有 step 逐维给网格 → 笛卡尔积；否则 LHS 均匀。

    网格点数超预算时按**等距下标**均匀抽（保持铺排顺序，两端必含）；
    log 维的网格/抽样全部发生在 log10 空间。
    """
    pspace = spec.get("parameter_space") or {}
    steps = [float((pspace[n] or {}).get("step") or 0.0) for n in names]
    if steps and all(s > 0 for s in steps):
        per_dim = [_dim_values(lo, hi, s) for (lo, hi), s in zip(bounds, steps)]

        # 仅计算预算内的下标，再从最右维反解坐标。
        size = math.prod(len(values) for values in per_dim)
        count = min(size, total)
        denominator = max(1, count - 1)
        plan = []
        for i in range(count):
            index = (i * (size - 1) + denominator // 2) // denominator
            row = []
            for values in reversed(per_dim):
                index, offset = divmod(index, len(values))
                row.append(values[offset])
            plan.append(list(reversed(row)))
        return plan
    # 无 step：LHS 均匀铺 total 个点（确定性：种子来自 spec.seed）
    return _scale_unit(_lhs_unit(total, len(names), rng), bounds)


def build_random_batch(bounds: list[tuple[float, float]],
                       k: int, rng: random.Random) -> list[list[float]]:
    """method=random（以及 GP 失败时的降级）：均匀随机 k 个点（策略空间）。"""
    out = []
    for _ in range(k):
        out.append([lo + rng.random() * (hi - lo) for (lo, hi) in bounds])
    return out


# ---------------------------------------------------------------------------
# GP 选点（worker 侧代码模板；gp_surrogate 只在 compute 子进程里 import）
# ---------------------------------------------------------------------------

#: 提交给 compute_manager 的 GP 选点代码。compute_worker 会把请求里的 inputs、
#: check_cancel 等注入执行命名空间，并读取结果变量 ``result``（见
#: compute_worker.py 的 exec 约定）。gp_surrogate.py 由队友 C 并行开发，
#: 缺失时 worker 返回 {"error": ...}，编排器降级为无 ML 选点 —— 本模块**不**
#: import 它，测试也不依赖它存在。
GP_WORKER_CODE = r'''
# 优化回路 · GP 选点（契约 §1.4）：入参 inputs = next_batch 的完整 payload。
import json as _json

try:
    import gp_surrogate as _gp
except Exception as _exc:  # 模块缺失 / 依赖缺失 —— 如实带回，由编排器降级
    result = {"error": "gp_surrogate 不可用: %s: %s" % (type(_exc).__name__, _exc)}
else:
    try:
        result = _gp.next_batch(dict(inputs))
    except Exception as _exc:
        result = {"error": "next_batch 失败: %s: %s" % (type(_exc).__name__, _exc)}
'''


class _GpUnavailable(Exception):
    """GP 选点本次不可用（环境缺失 / worker 失败 / 返回畸形）→ 降级无 ML。"""


# ---------------------------------------------------------------------------
# 执行步的默认工具封装（模式抄 design_service：tools_mod.call）
# ---------------------------------------------------------------------------

class ToolExecutor:
    """执行步默认实现：把四个既有工具包成 executor 协议。

    executor 协议（鸭子类型，测试用假件实现同样四个方法）：
      fingerprint(spec) -> dict           design_fingerprint 结果
      set_variables(spec, values, structure_sha) -> dict  写后网表指纹证据
      simulate(spec, netlist_sha) -> dict  run_simulation 结果（含网表指纹）
      read_traces(dataset_path, expressions) -> dict   read_traces 结果
    """

    def __init__(self, cfg: dict, job_id: str = ""):
        import tools as tools_mod  # 延迟 import：只有默认执行器才需要 tools
        self._cfg = cfg
        self._job_id = job_id
        self._tools = tools_mod

    def _call(self, name: str, args: dict) -> dict:
        return self._tools.call(self._cfg, name, args, job_id=self._job_id)

    def fingerprint(self, spec: dict) -> dict:
        # 结构指纹模式：VAR 值归一化 —— 参数值变化不触发 design_changed
        #（ADS 侧 design_fingerprint 的 exclude_var_values 语义，见其 docstring）
        return self._call("design_fingerprint", {
            "library": spec.get("library"),
            "cell": spec.get("cell"),
            "view": spec.get("view") or "schematic",
            # The structural check reads only the workspace and netlist hash.
            # run_simulation inventories model dependencies for the actual run.
            "include_models": False,
            "exclude_var_values": True,
        })

    def set_variables(self, spec: dict, values: dict, structure_sha: str) -> dict:
        return self._call("set_design_variables", {
            "library": spec.get("library"),
            "cell": spec.get("cell"),
            "view": spec.get("view") or "schematic",
            "values": values,
            "expected_workspace": spec.get("workspace"),
            "expected_structure_sha": structure_sha,
        })

    def simulate(self, spec: dict, netlist_sha: str) -> dict:
        return self._call("run_simulation", {
            "library": spec.get("library"),
            "cell": spec.get("cell"),
            "view": spec.get("view") or "schematic",
            "expected_workspace": spec.get("workspace"),
            "expected_netlist_sha": netlist_sha,
        })

    def read_traces(self, dataset_path: str, expressions: list[str]) -> dict:
        # max_points=0：设计闭环专用完整读取（与 design_service 同口径）
        return self._call("read_traces", {
            "path": dataset_path,
            "expressions": list(expressions or []),
            "max_points": 0,
        })


def _default_executor(job, config: dict) -> ToolExecutor:
    """默认执行器：需要 tools 配置（config["cfg"]）。缺了就给出可操作错误。"""
    cfg = (config or {}).get("cfg")
    if not cfg:
        raise OptOrchestrationError(
            "使用默认 executor 需要 config['cfg']（tools 配置）；"
            "离线测试请显式注入 executor 替身")
    return ToolExecutor(cfg, job_id=job.job_id)


def _default_train_table():
    """训练表模块（队友 B）：延迟 import，缺文件时报错清晰。"""
    import opt_train_table  # noqa: F401  契约 §1.1 签名
    return opt_train_table


def _default_provenance():
    """provenance 模块：sim_records（begin/complete/fail/get）。"""
    import sim_records
    return sim_records


def _default_compute():
    """GP 选点子进程管理器。环境缺 numpy/scipy 时 submit 会抛
    ComputeEnvError，编排器按"GP 不可用"降级，不炸作业。"""
    import compute_manager
    return compute_manager.ComputeManager()


# ---------------------------------------------------------------------------
# 指标规格构造：objectives/constraints → design_metrics.evaluate 的 specs
# ---------------------------------------------------------------------------

#: objective/constraint 条目允许携带的"指标提示"键（超出契约最低字段时的
#: 精确化通道；契约 §1.5 的最低字段是 expr/direction/weight 与 expr/op/value）。
#: 单一来源是 optimization_job.METRIC_HINT_KEYS（入口校验、spec 形状校验同用一份）。
_METRIC_HINT_KEYS = oj.METRIC_HINT_KEYS


def _needs_band(kind: str) -> bool:
    return kind in ("min_in_band", "max_in_band", "mean_in_band",
                    "flatness_in_band")


def _metric_spec(tag: str, index: int, entry: dict, direction: str) -> dict:
    """把一条 objective/constraint 翻成 design_metrics 指标规格。

    规则（v1，均走 evaluate，不发明第二套表达式契约）：
      * 显式 kind → 照用；
      * 给了 at/at_hz → value_at；
      * 给了 band → 方向感知的最坏值口径：minimize 用 max_in_band（压带内
        最坏值）、maximize 用 min_in_band（抬带内最坏值）；
      * 都没给 → mean_in_band + **全数据范围频段**（频段由该表达式自己的
        曲线横轴范围换算成 Hz，见 _full_range_band）—— 对 min/max 方向都是
        中性默认，且实际取值仍然完全出自 evaluate。
    """
    spec = {"id": f"{tag}{index}", "expr": str(entry.get("expr") or "")}
    for key in _METRIC_HINT_KEYS:
        if key in entry and entry.get(key) is not None:
            spec[key] = entry.get(key)
    kind = spec.get("kind")
    if not kind:
        if spec.get("at") is not None or spec.get("at_hz") is not None:
            kind = "value_at"
        elif spec.get("band"):
            kind = "max_in_band" if direction == "minimize" else "min_in_band"
        else:
            kind = "mean_in_band"
    spec["kind"] = str(kind)
    return spec


def _constraint_direction(op) -> str:
    """约束未显式给 kind 且带 band 时的默认口径：按 op 取**最坏值**。

    _metric_spec 把方向翻成 kind：maximize → min_in_band、minimize →
    max_in_band。约束要的是"带内最差点也得过线"：>= / > 看带内最低点
    （min_in_band），<= / < / == 看带内最高点（max_in_band）。以前约束一律
    按 minimize 翻成 max_in_band —— "S21 >= -10 dB 带内"会被按带内最高点
    判可行，把不可行点放过去（2026-11-29 地基修复 A1，band 接通后才有
    实际影响；显式给了 kind 时以 kind 为准，不经这里）。
    """
    return "maximize" if str(op or "").strip() in (">=", ">") else "minimize"


def _full_range_band(trace: dict | None) -> dict | None:
    """由曲线横轴范围换算出覆盖全数据的频段（Hz）。

    用 design_metrics 自己的 infer_x_scale_ex 推横轴刻度（Hz/kHz/MHz/GHz），
    不重新发明单位换算；推不出来或曲线为空 → None（evaluate 会如实判 unknown）。
    """
    if not trace:
        return None
    x = [v for v in (trace.get("x") or []) if isinstance(v, (int, float))]
    if not x:
        return None
    try:
        scale, _unit, _note, _certain = design_metrics.infer_x_scale_ex(
            x, {}, trace.get("x_unit", "") or "")
    except Exception:  # noqa: BLE001 —— 刻度推不出来就不给 band
        return None
    lo, hi = min(x) * scale, max(x) * scale
    if not (math.isfinite(lo) and math.isfinite(hi)):
        return None
    if lo == hi:  # 单点曲线：给一个极窄频段把该点包住
        hi = lo + max(abs(lo), 1.0) * 1e-6
    return {"start_hz": lo, "stop_hz": hi}


def _constraint_ok(actual, op: str, value: float) -> bool:
    """约束判定（契约 §1.5：v1 仅作可行域过滤）。未知 op 一律不满足。"""
    if actual is None:
        return False
    op = str(op or "").strip()
    if op == ">=":
        return actual >= value
    if op == "<=":
        return actual <= value
    if op == ">":
        return actual > value
    if op == "<":
        return actual < value
    if op in ("==", "="):
        tol = 1e-9 * max(1.0, abs(value))
        return abs(actual - value) <= tol
    return False


def _violation(actual, op, value: float) -> float | None:
    """单条约束的归一化违约量（越小越接近可行）：0 = 满足。

    违约量 = 越界幅度 / max(|阈值|, 1)。阈值按绝对值归一，dB 类指标
    （如 S21 >= -10 dB 实测 -20 dB → 违约 1.0）与 O(1) 量级的比值类指标
    都落在差不多的尺度上，罚分才不至于被某一个约束的量纲主导。
    无法判定（actual 拿不到 / op 不认识）返回 None —— 由调用方按最坏处理。
    """
    if actual is None:
        return None
    scale = max(abs(float(value)), 1.0)
    op = str(op or "").strip()
    if op in (">=", ">"):
        return max(0.0, (float(value) - actual) / scale)
    if op in ("<=", "<"):
        return max(0.0, (actual - float(value)) / scale)
    if op in ("==", "="):
        return abs(actual - float(value)) / scale
    return None


# ---------------------------------------------------------------------------
# 执行上下文：把一次 run_opt_job 的可注入件与派生量收拢
# ---------------------------------------------------------------------------

class _Ctx:
    """run_opt_job 的私有运行上下文（可注入件 + 派生量 + 生命周期）。"""

    def __init__(self, job, spec, config, cancel_event, *, executor=None,
                 train_table=None, provenance=None, compute=None, on_step=None):
        self.job = job
        self.spec = spec
        self.opts = resolve_config(config)
        self.max_sims, self.wall_clock_s = _job_budget(self.spec, self.opts)
        self.cancel_event = cancel_event or threading.Event()
        self.step = on_step
        self.executor = executor
        self.train_table = train_table
        self.provenance = provenance
        self.compute = compute

        self.names = _param_names(self.spec)
        if not self.names:
            raise OptOrchestrationError("spec.parameter_space 为空：没有可优化的参数")
        self.bounds = _strategy_bounds(self.spec, self.names)
        self.is_log = [bool(((self.spec.get("parameter_space") or {})[n] or {}).get("log"))
                       for n in self.names]
        self.dims = len(self.names)
        self.pspace = self.spec.get("parameter_space") or {}

        self.objectives = [dict(o) for o in (self.spec.get("objectives") or [])]
        if not self.objectives:
            raise OptOrchestrationError("spec.objectives 为空：优化必须有目标")
        self.constraints = [dict(c) for c in (self.spec.get("constraints") or [])]

        # 分数方向：minimize 取 +actual，maximize 取 -actual → 分数越小越好
        self.signs = []
        for obj in self.objectives:
            direction = str(obj.get("direction") or "minimize").strip().lower()
            if direction not in ("minimize", "maximize"):
                raise OptOrchestrationError(
                    f"objective 方向必须是 minimize/maximize，得到 {direction!r}")
            self.signs.append(1.0 if direction == "minimize" else -1.0)
        self.weights = [float(o.get("weight", 1.0)) for o in self.objectives]

        # method：enable_bayes=False 时 bayes 降级 random（契约 §1.6 同款规则）
        method = str(self.spec.get("method") or "bayes").strip().lower()
        if method not in ("sweep", "random", "bayes"):
            raise OptOrchestrationError(
                f"spec.method 只能是 sweep/random/bayes，得到 {method!r}")
        if method == "bayes" and not self.opts["enable_bayes"]:
            method = "random"
        self.method = method

        # 随机种子：入口（tools.py handler / start_job）没给 seed 时已经生成
        # 并写进冻结 spec；直接调 run_opt_job 的内部调用方可能仍不带 seed，
        # 这里兜底生成一个非常量种子 —— 绝不再默认 0（同一份 spec 轨迹完全
        # 确定，盘上多个作业的点逐一相同，2026-11-29 地基修复 A4）。
        seed = self.spec.get("seed")
        try:
            self.seed = int(seed) if seed is not None else oj.new_seed()
        except (TypeError, ValueError):
            self.seed = oj.new_seed()
        self.rng = random.Random(self.seed)

        self.deadline = time.monotonic() + self.wall_clock_s
        self.sweep_plan: list[list[float]] | None = None
        self.sweep_cursor = 0
        self.stale_batches = 0
        # 目前见过的最小违约量（还没有可行点时，"离可行域更近"也算进展，
        # 见主循环的收敛判定）；inf = 尚无可比的违约量。
        self.best_violation_seen = math.inf
        self.exprs: list[str] = []   # 需要读取的曲线表达式（去重保序）

    # -- 小工具 ------------------------------------------------------------

    def emit(self, stage: str, text: str) -> None:
        if self.step:
            try:
                self.step(stage, text)
            except Exception:  # noqa: BLE001 —— 进度回调绝不影响主流程
                pass

    def cancelled(self) -> bool:
        return self.cancel_event.is_set()

    def wall_exceeded(self) -> bool:
        return time.monotonic() >= self.deadline

    def check_running(self) -> None:
        if self.cancelled():
            raise _JobStop(oj.STOP_USER_CANCEL)
        if self.wall_exceeded():
            raise _JobStop(oj.STOP_BUDGET_WALL)

    def save(self, *, bak: bool = True, compact: bool = False) -> None:
        # 2026-11-27 F3：bak/compact 透传 optimization_job.save（中间保存降频，
        # 跳过 .bak 轮换 + 紧凑写；终态保存保持默认全量 + .bak）。
        try:
            if bak and not compact:
                self.job.save()   # 默认路径：不传新关键字，兼容自定义 job.save()
            else:
                self.job.save(bak=bak, compact=compact)
        except Exception as exc:
            raise OptPersistenceError(f"作业落盘失败：{type(exc).__name__}: {exc}") from exc

    # -- 训练点 / 禁忌点的派生 ----------------------------------------------

    def evaluated_rows(self) -> list[dict]:
        """已评估点：仿真与指标求值成功（state=done）且分数有限，可行与违约都算。

        复用行（reused_from）是对已评估点的引用，不重复计。GP 训练集与
        GP_MIN 门槛统一用这个口径（2026-11-29 地基修复 A2）：以前只收可行
        点，约束越紧训练集越小，bayes 越退化成随机采样。
        """
        out = []
        for p in self.job.points:
            if p.get("state") != "done" or p.get("reused_from"):
                continue
            score = p.get("objective")
            if isinstance(score, bool) or not isinstance(score, (int, float)) \
                    or not math.isfinite(float(score)):
                continue
            out.append(p)
        return out

    def history_rows(self) -> list[dict]:
        """可进 GP 训练的点 —— 即 evaluated_rows（保留旧名，语义见那里）。"""
        return self.evaluated_rows()

    def penalized_objectives(self) -> tuple[list[dict], list[float]]:
        """evaluated_rows 对应的 GP 目标值（越小越好），与行一一对应。

        可行点（无违约）直接用分数；违约点用罚分：

            y = 基准 + 跨度 × (1 + 系数 × 归一化违约量)

        基准 = 当前最优可行分数；一个可行点都没有时取已评估点的最低分
        （此时全部是违约点，EI 照样能在罚分目标上找"违约最小"的方向）。
        跨度 ≥ 已评估分数的极差，所以任何违约点的罚分都严格劣于所有可行
        点，且违约越大越差。约束无法判定（曲线缺失/评估 unknown）的点是
        违约点里最坏的一档。
        """
        rows = self.evaluated_rows()
        raw = [float(p["objective"]) for p in rows]
        if not raw:
            return rows, []
        # 约束无法判定的点分数没有参考意义：基准与跨度都只在"判得出可行性"的点上取
        known = [r for p, r in zip(rows, raw) if _row_violation(p) is not None]
        base = known if known else raw
        feasible = [r for p, r in zip(rows, raw) if _row_violation(p) == 0.0]
        anchor = min(feasible) if feasible else min(base)
        spread = max(max(base) - min(base), abs(anchor) * 1e-3, 1e-9)
        out = []
        for p, score in zip(rows, raw):
            v = _row_violation(p)
            if v == 0.0:
                out.append(score)
                continue
            v_eff = _UNVERIFIABLE_VIOLATION if v is None else v
            out.append(anchor + spread * (1.0 + _PENALTY_PER_VIOLATION * v_eff))
        return rows, out

    def min_violation(self) -> float:
        """已评估点里最小的归一化违约量；没有可比的违约量（全是无法判定
        或还没有点）时为 inf。可行点的违约量是 0。"""
        values = [v for v in (_row_violation(p) for p in self.evaluated_rows())
                  if v is not None]
        return min(values) if values else math.inf

    def forbidden_rows(self) -> list[list[float]]:
        """执行失败点的邻域禁忌源（策略空间坐标，契约 §1.4 forbidden）。"""
        out = []
        for p in self.job.points:
            if p.get("state") != "done" and p.get("params"):
                out.append(self._strategy_coords(p["params"]))
        return out

    def _strategy_coords(self, params: dict) -> list[float]:
        return [_to_strategy(float(params[n]), self.is_log[i])
                for i, n in enumerate(self.names)]

    def design_key(self, vec: list[float]) -> tuple:
        """选点向量 → "要写进 ADS 的 VAR 表达式"元组（完全同参的判据）。"""
        return tuple(_expr_strings(self.spec, self.names, vec).items())

    def find_simulated(self, vec: list[float]) -> dict | None:
        """与该选点向量**完全同参**（VAR 表达式逐字相同）的已评估点。

        同一作业内完全相同的参数向量不重复仿真，直接复用它记录的结果
        （2026-11-29 地基修复 A4）。只认 state=done 的点：失败点（仿真没
        出数据）没有可复用的结论，照常重试。
        """
        key = self.design_key(vec)
        for p in self.job.points:
            if p.get("state") != "done" or not p.get("params"):
                continue
            params = p["params"]
            try:
                row_key = tuple(
                    (name, _format_value(float(params[name]),
                                         (self.pspace.get(name) or {}).get("unit")))
                    for name in self.names)
            except (KeyError, TypeError, ValueError):
                continue
            if row_key == key:
                return p
        return None


def _row_violation(point: dict) -> float | None:
    """点行的归一化违约量：0 = 无违约；>0 = 违约；None = 约束无法判定。

    constraint_violation 是执行步落行时算好的；没有这个键的旧行退回按
    feasible 标志判断（可行 → 0，不可行 → 无法判定）。
    """
    v = point.get("constraint_violation")
    if v is None:
        return 0.0 if point.get("feasible") is True else None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# 执行步：单点流水
# ---------------------------------------------------------------------------

def _new_point_row(vec: list[float], out_of_envelope: bool, ts: str) -> dict:
    """契约 §1.2 点行 + 补充键。

    补充键：feasible / failure_kind / design_fingerprint / ts，以及
    2026-11-29 新增的两个 —— metric_values（逐条指标取值，见 _record_metric）
    与 constraint_violation（归一化违约量：0=无违约，>0=违约，None=约束
    无法判定；失败点恒为 None）。
    """
    return {
        "point_id": uuid.uuid4().hex[:12],
        "params": list(vec),
        "objective": None,
        "metrics": {},
        "metric_values": [],
        "state": "failed",
        "simulation_id": "",
        "error": "",
        "out_of_envelope": bool(out_of_envelope),
        "feasible": False,
        "failure_kind": "",
        "constraint_violation": None,
        "design_fingerprint": "",
        "ts": ts,
    }


def _fingerprint_failed_row(ctx: _Ctx, vec: list[float], ts: str,
                            error: str) -> dict:
    """批首指纹核对失败的失败行（2026-11-27 F4）。

    口径与 _run_single_point 的 _FingerprintUnavailable 早退一致：记
    fingerprint_unavailable，不影响作业继续（下批批首会重新核对）。
    """
    row = _new_point_row(vec, False, ts)
    values_expr = _expr_strings(ctx.spec, ctx.names, vec)
    row["params"] = {name: float(expr.split(maxsplit=1)[0])
                     for name, expr in values_expr.items()}
    row["error"] = error
    row["failure_kind"] = "fingerprint_unavailable"
    return row


def _check_fingerprint(ctx: _Ctx) -> str:
    """核对设计指纹：首点登记基线；之后不一致 → _JobStop(design_changed)。

    指纹**拿不到**不算"没变"（契约 §0.4 的诚实原则）：该点按执行失败记，
    不假装一致继续跑。工作区对不上则立刻安全停止 —— 宁可停错也不跨工作区
    改同名设计。
    """
    try:
        fp = ctx.executor.fingerprint(ctx.spec) or {}
    except Exception as exc:  # noqa: BLE001
        raise _FingerprintUnavailable(
            f"design_fingerprint 调用失败：{type(exc).__name__}: {exc}")
    sha = str(((fp.get("design_version") or {}).get("netlist_sha")) or "")
    if not sha:
        raise _FingerprintUnavailable("design_fingerprint 未返回网表指纹"
                                      + (f"（{fp.get('error')}）" if fp.get("error") else ""))
    ws_path = str(((fp.get("workspace") or {}).get("path")) or "")
    spec_ws = str(ctx.spec.get("workspace") or "")
    if ws_path and spec_ws and oj_os_norm(ws_path) != oj_os_norm(spec_ws):
        raise _JobStop(oj.STOP_WORKSPACE_MISMATCH,
                       f"design_fingerprint 带回的工作区是 {ws_path!r}，"
                       f"与 spec.workspace {spec_ws!r} 不一致 —— 立即停止，"
                       "不跨工作区改同名设计")
    baseline = ctx.job.design_fingerprint
    if not baseline:
        ctx.job.design_fingerprint = sha   # 首点登记基线
    elif sha != baseline:
        raise _JobStop(oj.STOP_DESIGN_CHANGED,
                       f"design_fingerprint 变化（{baseline} → {sha}）—— "
                       "设计已被修改，旧指纹的结果不能继续外推")
    return sha


def oj_os_norm(path: str) -> str:
    """归一工作区路径，避免同一路径的别名绕过互斥。"""
    return os.path.normcase(os.path.realpath(path)) if path else ""


@contextmanager
def optimization_design_lease(workspace, library, cell, view="schematic"):
    """同一后端进程内的优化入口共用。已被占用时立即返回 False。"""
    key = (oj_os_norm(str(workspace or "")),
           str(library or "").casefold(),
           str(cell or "").casefold(),
           str(view or "schematic").casefold())
    with _active_designs_lock:
        acquired = key not in _active_designs
        if acquired:
            _active_designs.add(key)
    try:
        yield acquired
    finally:
        if acquired:
            with _active_designs_lock:
                _active_designs.remove(key)


class _FingerprintUnavailable(Exception):
    """指纹拿不到（ADS 离线/网表生成失败）→ 该点按失败记，继续跑。"""


def _run_single_point(ctx: _Ctx, vec: list[float],
                      out_of_envelope: bool, ts: str,
                      *, batch_sha: str | None = None) -> dict:
    """执行步单点流水：指纹 → 改参 → 仿真+三账 → 读数 → 评估 → 训练表。

    任何失败都以"失败点"收尾（feasible=False + failure_kind + error），
    **绝不抛出** —— 单点失败只影响失败率统计，不炸作业（契约 §1.3）。

    2026-11-27 F4：batch_sha 非空时（批首已核对过指纹）直接复用，跳过
    本点核对 —— 纯 VAR 改值不改结构 sha（exclude_var_values=True），
    批内重复核对是纯 ADS HTTP 开销；批内结构变化由 set_variables/
    simulate 的双重绑定防线（netlist_sha 比对）兜底。为空时保留原
    逐点核对路径（独立单点调用，如 snap 验证轮）。
    """
    row = _new_point_row(vec, out_of_envelope, ts)
    values_expr = _expr_strings(ctx.spec, ctx.names, vec)
    params_natural = {name: float(expr.split(maxsplit=1)[0])
                      for name, expr in values_expr.items()}
    row["params"] = params_natural

    # ---- 1) 设计指纹核对（写入前必须做，契约 §0.4）-----------------------
    if batch_sha:
        # 批首已核对（2026-11-27 F4 批级复用）；双重绑定兜底批内变化。
        sha = batch_sha
    else:
        try:
            sha = _check_fingerprint(ctx)
        except _JobStop:
            raise  # 设计变了/换工作区了：作业级停止，原样上抛
        except _FingerprintUnavailable as exc:
            row["error"] = str(exc)
            row["failure_kind"] = "fingerprint_unavailable"
            return row
    row["design_fingerprint"] = sha

    # ---- 2) 改参 ----------------------------------------------------------
    ctx.check_running()
    try:
        written = ctx.executor.set_variables(ctx.spec, values_expr, sha)
        netlist_sha = str(((written.get("design_version") or {}).get("netlist_sha")) or "")
        if not netlist_sha:
            raise ValueError(written.get("error") or "缺少写后网表指纹")
    except Exception as exc:  # noqa: BLE001
        row["error"] = f"set_design_variables 失败：{type(exc).__name__}: {exc}"
        row["failure_kind"] = "set_variables_failed"
        return row
    row["netlist_sha"] = netlist_sha

    # ---- 3) 仿真 + provenance 三账（契约 §0.3：优化点照常走 begin/end）----
    ctx.check_running()
    sim_id = ""
    try:
        sim_id = ctx.provenance.begin({
            "workspace": ctx.spec.get("workspace") or "",
            "library": ctx.spec.get("library"),
            "cell": ctx.spec.get("cell"),
            "view": ctx.spec.get("view") or "schematic",
            "build_fingerprint": None,
            "model_spec_fingerprint": None,
            "netlist_sha": netlist_sha,
            "scan": {},
        })
        row["simulation_id"] = sim_id
    except Exception as exc:  # noqa: BLE001
        # 记录启动失败不拦仿真 —— 但没有 sim_id，训练表门禁天然会拒
        row["error"] = f"sim_records.begin 失败：{type(exc).__name__}: {exc}"

    result: dict = {}
    try:
        result = ctx.executor.simulate(ctx.spec, netlist_sha) or {}
    except Exception as exc:  # noqa: BLE001
        if sim_id:
            try:
                ctx.provenance.fail(sim_id, f"{type(exc).__name__}: {exc}")
            except Exception:  # noqa: BLE001
                pass
        row["error"] = f"run_simulation 失败：{type(exc).__name__}: {exc}"
        row["failure_kind"] = "simulation_failed"
        return row

    dataset_path = str(result.get("dataset_path") or "")
    status = str(result.get("status") or "")
    actual_sha = str(((result.get("design_version") or {}).get("netlist_sha")) or "")
    actual_ws = str(((result.get("workspace") or {}).get("path")) or "")
    expected_ws = str(ctx.spec.get("workspace") or "")
    binding_failed = (actual_sha != netlist_sha
                      or oj_os_norm(actual_ws) != oj_os_norm(expected_ws))
    if not dataset_path or status != "done" or binding_failed:
        reason = (result.get("error") or result.get("hint")
                  or f"status={status or '(空)'}，dataset_path={dataset_path or '(无)'}")
        if dataset_path and status == "done" and binding_failed:
            reason = "仿真网表指纹或工作区与写入候选点不一致"
        if sim_id:
            try:
                ctx.provenance.fail(sim_id, str(reason))
            except Exception:  # noqa: BLE001
                pass
        row["error"] = f"仿真未产出可用数据集：{reason}"
        row["failure_kind"] = ("simulation_binding_mismatch"
                               if dataset_path and status == "done" and binding_failed
                               else "simulation_failed")
        return row

    if sim_id:
        exit_state = result.get("process_exit")
        if exit_state is None:
            exit_state = result.get("exit_code", 0)
        try:
            ctx.provenance.complete(
                sim_id,
                dataset_path=dataset_path,
                netlist_sha=actual_sha,
                process_exit=exit_state,
                dataset_ok=bool(dataset_path),
                controller_trace_ok=(status == "done"),
                workspace=actual_ws,
            )
        except Exception as exc:  # noqa: BLE001
            # 三账没记全 → provenance 不完整，训练表门禁会拒收（如实处理）
            row["error"] = f"sim_records.complete 失败：{type(exc).__name__}: {exc}"

    # ---- 4) 读曲线 --------------------------------------------------------
    expressions = list(ctx.exprs)
    try:
        payload = ctx.executor.read_traces(dataset_path, expressions) or {}
    except Exception as exc:  # noqa: BLE001
        row["error"] = f"read_traces 失败：{type(exc).__name__}: {exc}"
        row["failure_kind"] = "read_traces_failed"
        return row
    raw_traces = payload.get("traces") or {}
    traces = design_metrics.normalize_traces(raw_traces, max_points=0)

    # ---- 5) 指标求值：只走 design_metrics.evaluate（契约 §2）--------------
    metrics: dict[str, float] = {}
    metric_values: list[dict] = []   # 逐条指标取值，与 objectives+constraints 顺序对应
    expr_counts: dict[str, int] = {}  # 同一表达式已出现过几次（metrics 键消歧用）
    objective_score: float | None = None
    actuals: list = []
    for i, obj in enumerate(ctx.objectives):
        spec_i = _metric_spec("obj", i, obj, _direction(ctx, i))
        actual = _actual_of(_evaluate_one(ctx, traces, spec_i))
        actuals.append(actual)
        _record_metric(metrics, metric_values, expr_counts, spec_i,
                       "objective", actual)

    # 约束逐条全部评估（不在第一条违约处中断）：违约量要累加，罚分与
    # "离可行域多远"的进展判定都用它。
    feasible = True
    violated = unverifiable = False
    violation = 0.0
    for j, con in enumerate(ctx.constraints):
        spec_j = _metric_spec("con", j, con, _constraint_direction(con.get("op")))
        actual = _actual_of(_evaluate_one(ctx, traces, spec_j))
        _record_metric(metrics, metric_values, expr_counts, spec_j,
                       "constraint", actual)
        key = str(con.get("expr") or spec_j["id"])
        try:
            value_j = float(con.get("value"))
        except (TypeError, ValueError):
            feasible, unverifiable = False, True
            row["error"] = f"约束 {key!r} 的 value 不是数值"
            break
        ok_j = actual is not None and _constraint_ok(actual, con.get("op"), value_j)
        v_j = _violation(actual, con.get("op"), value_j)
        if not ok_j:
            feasible = False
            if v_j is None:
                unverifiable = True   # 判不了 ≠ 违约，但同样不能声称可行
            else:
                violated = True
        if v_j is not None:
            violation += v_j
    if feasible:
        row_violation = 0.0
    elif unverifiable:
        row_violation = None   # 有一条约束判不了：整体违约量未知，按最坏处理
    else:
        # 严格不等号（> / <）恰在边界上时越界量是 0，但点确实不可行：违约量
        # 取正的下限，罚分才严格劣于所有可行点。
        row_violation = max(violation, _MIN_VIOLATION)
    failure_kind = ("" if feasible else
                    "constraint_unverifiable" if unverifiable else
                    "constraint_violated")

    if all(a is not None for a in actuals):
        objective_score = sum(
            w * s * a for w, s, a in zip(ctx.weights, ctx.signs, actuals))

    row["metrics"] = metrics
    row["metric_values"] = metric_values
    row["objective"] = objective_score
    row["state"] = "done"
    row["feasible"] = feasible
    row["failure_kind"] = failure_kind
    row["constraint_violation"] = row_violation
    if failure_kind == "constraint_unverifiable" and not row["error"]:
        row["error"] = "约束指标无法判定（曲线缺失/评估 unknown）→ 不可声称为可行点"
    try:
        payload_params = {
            name: {"value": float(params_natural[name]),
                   "unit": (ctx.pspace.get(name) or {}).get("unit"),
                   "log": bool((ctx.pspace.get(name) or {}).get("log"))}
            for name in ctx.names
        }
        ctx.train_table.append_point({
            "simulation_id": sim_id,
            "workspace": ctx.spec.get("workspace") or "",
            "library": ctx.spec.get("library"),
            "cell": ctx.spec.get("cell"),
            "view": ctx.spec.get("view") or "schematic",
            "design_fingerprint": sha,
            "netlist_sha": netlist_sha,
            "params": payload_params,
            "metrics": dict(metrics),
            "objective": objective_score,
            "feasible": bool(feasible),
            "failure_kind": failure_kind or None,
            "ts": ts,
        })
    except Exception as exc:  # noqa: BLE001
        # 训练表拒收（如 provenance 不完整）→ 该点不进表，但仿真结论仍有效
        row["feasible"] = False
        row["failure_kind"] = "train_table_rejected"
        row["error"] = (row["error"] + "；" if row["error"] else "") + \
            f"opt_train_table 拒收：{type(exc).__name__}: {exc}"
    return row


def _direction(ctx: _Ctx, index: int) -> str:
    return "minimize" if ctx.signs[index] > 0 else "maximize"


def _actual_of(result: dict) -> float | None:
    """evaluate 的单条结果里取实测值；拿不到（unknown/blocked）→ None。"""
    actual = (result or {}).get("actual")
    if isinstance(actual, bool) or not isinstance(actual, (int, float)):
        return None
    return float(actual)


def _metric_key(expr: str, metric_id: str, metrics: dict,
                expr_counts: dict) -> str:
    """点行 metrics 字典里该条指标的键（向后兼容的消歧规则）。

    同一表达式**第一次**出现用表达式本身（旧消费方按表达式取值不变）；
    之后再用到该表达式（不同 band/kind 的另一个目标或约束）追加 [id]，
    如 "dB(S(2,1))[obj1]" —— 各留各的取值，不再互相覆盖（2026-11-29
    地基修复 A5）。万一表达式本身就长得像消歧键，再追加序号避免撞键。
    """
    seen = expr_counts.get(expr, 0)
    expr_counts[expr] = seen + 1
    if seen == 0:
        return expr
    key = f"{expr}[{metric_id}]"
    n = 2
    while key in metrics:
        key = f"{expr}[{metric_id}#{n}]"
        n += 1
    return key


def _record_metric(metrics: dict, metric_values: list, expr_counts: dict,
                   metric_spec: dict, role: str, actual: float | None) -> None:
    """把一条指标的取值落进点行：metrics（表达式为键，兼容旧消费方）+
    metric_values（逐条、带 id/kind/band 的自描述列表）。"""
    expr = str(metric_spec.get("expr") or "")
    key = _metric_key(expr, str(metric_spec.get("id") or ""), metrics, expr_counts)
    if actual is not None:
        metrics[key] = actual
    metric_values.append({
        "id": metric_spec.get("id"),
        "role": role,                       # objective / constraint
        "expr": expr,
        "kind": metric_spec.get("kind"),
        "band": metric_spec.get("band"),    # None = 全扫频范围（未给 band）
        "key": key,                         # 在 metrics 字典里的键
        "value": actual,
    })


def _evaluate_one(ctx: _Ctx, traces: dict, metric_spec: dict) -> dict:
    """单条指标走一次 evaluate；band 先过 design_job.normalize_band。

    入口处（tools.py handler）已把 band 规范成 {start_hz, stop_hz}；这里
    再规范一次是防御：evaluate 只认带 start_hz/stop_hz 的形状，直接把
    {start, stop, unit} 透传过去会判 band_not_specified（全 unknown），
    而不是带内指标。未给 band 的频段类指标取全数据范围频段（见
    _full_range_band）。
    """
    band = design_job.normalize_band(metric_spec.get("band"))
    if not band and _needs_band(str(metric_spec.get("kind"))):
        band = _full_range_band(traces.get(str(metric_spec.get("expr") or "")))
    return design_metrics.evaluate(
        traces, [metric_spec], band=band or None,
        available=sorted(traces.keys()), options={}).get("results", [{}])[0]


# ---------------------------------------------------------------------------
# 策略步：选下一批点
# ---------------------------------------------------------------------------

def _ensure_sweep_plan(ctx: _Ctx, total: int) -> list[list[float]]:
    """sweep 的整场计划懒构造（确定性，种子来自 spec.seed）。"""
    if ctx.sweep_plan is None:
        ctx.sweep_plan = build_sweep_plan(
            ctx.spec, ctx.names, ctx.bounds, total, ctx.rng)
    return ctx.sweep_plan


def _take_plan_slice(ctx: _Ctx, k: int) -> list[list[float]]:
    """从当前计划里顺序取下一批；取完为止。"""
    plan = ctx.sweep_plan or []
    chunk = plan[ctx.sweep_cursor:ctx.sweep_cursor + k]
    ctx.sweep_cursor += len(chunk)
    return [_clip(row, ctx.bounds) for row in chunk]


def _gp_payload(ctx: _Ctx, k: int, batch_index: int) -> dict:
    """契约 §1.4 next_batch 的 payload：X/y 全部是策略空间坐标。

    X/y 收全部已评估点（可行 + 违约）：可行点用分数，违约点用带罚分的
    目标值（_Ctx.penalized_objectives），所以 y_best = min(y) 在一个可行点
    都没有时也成立（指向违约最小的点），EI 照常工作。
    forbidden = 执行失败点（邻域禁忌）；违约点已进训练集，天然不会再选。
    """
    rows, y = ctx.penalized_objectives()
    X = [ctx._strategy_coords(p["params"]) for p in rows]
    y_best = min(y) if y else None
    return {
        "X": X,
        "y": y,
        "bounds": [list(b) for b in ctx.bounds],
        "k": int(k),
        "acq": "ei",  # v1 固定 EI（契约 §1.4 默认）
        "y_best": y_best,
        "rng_seed": ctx.seed + batch_index,
        "forbidden": ctx.forbidden_rows(),
        "log_dims": [i for i, lg in enumerate(ctx.is_log) if lg],
    }


def _gp_select(ctx: _Ctx, k: int, batch_index: int) -> list[list[float]]:
    """向 compute 子进程提交 GP 选点并等待结果；失败抛 _GpUnavailable。"""
    payload = _gp_payload(ctx, k, batch_index)
    submit_id = f"{ctx.job.job_id}_gp{batch_index}"
    submitted = False
    record = {}
    try:
        ctx.check_running()
        ctx.compute.submit(submit_id, GP_WORKER_CODE, inputs=payload,
                           timeout_s=GP_TIMEOUT_S, label="opt_gp_select")
        submitted = True
        remaining = max(0, ctx.deadline - time.monotonic())
        record = ctx.compute.wait(
            submit_id, timeout_s=min(GP_TIMEOUT_S + 30, remaining),
            cancel_check=ctx.cancel_event.is_set) or {}
    except _JobStop:
        raise
    except Exception as exc:
        raise _GpUnavailable(
            f"GP 选点子进程调用失败：{type(exc).__name__}: {exc}")
    finally:
        if submitted and record.get("state") not in ("succeeded", "failed", "cancelled", "timed_out"):
            try:
                ctx.compute.cancel(submit_id)
            except Exception as exc:
                ctx.emit("optimizing", f"无法取消 GP 选点子进程 {submit_id}：{exc}")
    state = str(record.get("state") or "")
    if state != "succeeded":
        raise _GpUnavailable(
            f"GP 选点子进程未成功（state={state}，"
            f"error={str(record.get('error') or '')[:200]}）")
    result = record.get("result") or {}
    if result.get("error"):
        raise _GpUnavailable(str(result["error"]))
    points = result.get("points")
    if not isinstance(points, list) or not points:
        raise _GpUnavailable("GP 选点结果没有 points")
    clean = []
    for row in points:
        if not isinstance(row, (list, tuple)) or len(row) != ctx.dims:
            raise _GpUnavailable("GP 选点结果维度与 parameter_space 不一致")
        try:
            clean.append(_clip([float(v) for v in row], ctx.bounds))
        except (TypeError, ValueError) as exc:
            raise _GpUnavailable(f"GP 选点结果含非数值：{exc}")
    # 包络外标记逐点对齐（缺/短补 False）
    flags_raw = result.get("out_of_envelope") or []
    flags = [bool(flags_raw[i]) if i < len(flags_raw) else False
             for i in range(len(clean))]
    return clean, flags


def _select_batch(ctx: _Ctx, k: int, batch_index: int) -> tuple[list[list[float]], list[bool]]:
    """策略步：返回本批 (策略空间点, out_of_envelope 标记)。

    分派顺序（契约 §1.3）：
      1. 已评估点（可行 + 违约）< GP_MIN(8) 或 method != bayes → 无 ML 选点；
      2. method=bayes 且已评估点够了 → GP（compute 子进程）；不可用 → 降级无 ML。
    out_of_envelope 只有 GP 会标（无 ML 选点天生在界内）。
    """
    if ctx.method != "bayes" or len(ctx.evaluated_rows()) < GP_MIN:
        if ctx.method == "sweep":
            _ensure_sweep_plan(ctx, ctx.max_sims)
            pts = _take_plan_slice(ctx, k)
            if not pts:
                raise _JobStop(oj.STOP_PLAN_EXHAUSTED, "sweep 计划点已全部跑完")
            return pts, [False] * len(pts)
        # random 与 bayes 的冷启动：随机均匀（确定性）
        return build_random_batch(ctx.bounds, k, ctx.rng), [False] * k
    try:
        pts, flags = _gp_select(ctx, k, batch_index)
        return pts, flags
    except _GpUnavailable as exc:
        ctx.emit("optimizing", f"GP 不可用，本批降级随机选点：{exc}")
        return build_random_batch(ctx.bounds, k, ctx.rng), [False] * k


# ---------------------------------------------------------------------------
# 主入口（契约 §1.3 签名；注入参数全部关键字可选）
# ---------------------------------------------------------------------------

def _require_verified_spec(spec: dict) -> None:
    try:
        verified = oj.verify_spec(spec)
    except (TypeError, ValueError) as exc:
        raise OptOrchestrationError(f"优化作业 spec 校验失败：{exc}") from exc
    if not verified:
        raise OptOrchestrationError("优化作业 spec_sha256 缺失或不匹配，请重新提交")


def run_opt_job(job, config=None, cancel_event=None, *,
                executor=None, train_table=None, provenance=None,
                compute=None, on_step=None) -> None:
    """批量两段式循环。终态后返回；job 留在盘上（data_root/optimization_jobs）。

    注入参数（离线测试/接线层替换用）：
      executor    执行步工具封装（默认 ToolExecutor，需要 config["cfg"]）
      train_table 训练表模块（默认延迟 import opt_train_table）
      provenance  sim_records 模块（默认延迟 import）
      compute     ComputeManager 实例（默认延迟构造）
      on_step(stage, text) 进度回调（异常全吞，模式同 design_service）
    """
    spec = copy.deepcopy(job.spec)
    _require_verified_spec(spec)
    ctx = _Ctx(job, spec, config, cancel_event, executor=executor,
               train_table=train_table, provenance=provenance,
               compute=compute, on_step=on_step)
    with optimization_design_lease(ctx.spec.get("workspace"), ctx.spec.get("library"),
                                   ctx.spec.get("cell"), ctx.spec.get("view")) as acquired:
        _execute_opt_job(ctx, config, acquired)


def _execute_opt_job(ctx: _Ctx, config: dict | None, acquired: bool) -> None:
    job = ctx.job
    try:
        if job.state == oj.STATE_PLANNED:
            job.mark_running()
        if not acquired:
            job.mark_stopped(oj.STOP_DESIGN_BUSY)
            job.error = "同一设计已有优化作业运行，请等待该作业结束。"
            ctx.save()
            return
        ctx.save()
        _run_opt_job_locked(ctx, config)
    except Exception as exc:
        job.error = (str(exc) if isinstance(exc, OptPersistenceError)
                     else f"{type(exc).__name__}: {exc}")
        if not job.is_finished():
            job.mark_failed(job.error)
            try:
                ctx.save()
            except OptPersistenceError as save_error:
                if not isinstance(exc, OptPersistenceError):
                    job.error += f"；{save_error}"
        elif isinstance(exc, OptPersistenceError):
            job.partial = True
        raise


# ---------------------------------------------------------------------------
# E 系列吸附验证（2026-11-27 F5；2026-11-29 地基修复 A3 接线）
# ---------------------------------------------------------------------------

#: snap 验证只在"预算内正常收尾"的作业上做（取消/超时/安全停止不吸附）
_SNAP_ELIGIBLE_STOPS = (oj.STOP_BUDGET_SIMS, oj.STOP_CONVERGED,
                        oj.STOP_PLAN_EXHAUSTED)
#: E 系列 → rfcalc.standard_value 的容差档。映射依据 rfcalc._e_series_table
#: （容差 ≤7% → E24，≤15% → E12）：各取该档的标称容差 10% / 5%。
_SNAP_TOLERANCE_PCT = {"E12": 10.0, "E24": 5.0}

#: 电阻 / 电容 / 电感三族的基础单位（casefold 后）。只有这些单位的参数才
#: 吸附：频率、长度等没有"常用值"可对，E 系列对它们没有意义。
_RCL_BASE_UNITS = {
    "ohm": "R", "ohms": "R", "ω": "R",           # Ω / Ω casefold 后都是 ω
    "f": "C", "farad": "C", "farads": "C",
    "h": "L", "henry": "L", "henries": "L", "henrys": "L",
}
#: 单位前可能带的 SI 前缀（按原字符判断：m/M、u/µ/μ 不折叠大小写）。
_SI_PREFIX_CHARS = set("fpnuµμmkKMGT")


def rcl_unit_kind(unit) -> str | None:
    """单位文本（可带 SI 前缀，如 "nH" / "pF" / "kOhm"）→ "R" / "C" / "L"。

    不属于电阻/电容/电感族一律返回 None —— 频率（GHz）、长度（mm/um）、
    电流电压、增益、角度、无量纲等参数原样保留，绝不吸附。
    """
    text = str(unit or "").strip()
    if not text:
        return None
    low = text.casefold()
    if low in _RCL_BASE_UNITS:            # 裸基础单位："Ohm" / "F" / "H"
        return _RCL_BASE_UNITS[low]
    if low.startswith("meg"):             # "megOhm"：ADS 的兆欧写法
        base = low[3:]
    elif text[:1] in _SI_PREFIX_CHARS:
        base = low[1:]
    else:
        return None
    return _RCL_BASE_UNITS.get(base.strip())


def _rcl_params(ctx: _Ctx) -> tuple[list[str], dict]:
    """可吸附的参数名（单位属于 R/C/L 族）+ 不吸附的 {参数名: 原因}。"""
    names: list[str] = []
    skipped: dict = {}
    for name in ctx.names:
        unit = (ctx.pspace.get(name) or {}).get("unit")
        if rcl_unit_kind(unit):
            names.append(name)
        else:
            skipped[name] = f"非电阻/电容/电感单位（{unit or '无单位'}），不吸附"
    return names, skipped


def _snap_values(ctx: _Ctx, series: str, raw_params: dict,
                 rcl_names: list[str]) -> tuple[dict, dict, dict]:
    """把 RCL 参数吸附到指定 E 系列；返回 (吸附后的全部参数值, 明细, 失败原因)。

    非吸附参数与吸附失败的参数都保留连续值。最近的 E 系列值落在参数区间
    之外时也保留连续值（夹回边界就不再是可采购值了）。
    """
    import rfcalc  # 延迟 import：吸附关闭/离线环境都不影响主流程
    tolerance = _SNAP_TOLERANCE_PCT[series]
    snapped = dict(raw_params)
    infos: dict = {}
    failed: dict = {}
    for name in rcl_names:
        raw = raw_params[name]
        # @_safe 包裹：出错返回 {"ok": False, "error": ...} 而不抛
        res = rfcalc.standard_value(raw, tolerance)
        std = res.get("std") if isinstance(res, dict) else None
        if isinstance(std, bool) or not isinstance(std, (int, float)) \
                or not std or not math.isfinite(float(std)):
            failed[name] = str((res or {}).get("error") or "standard_value 失败")
            continue
        std = float(std)
        entry = ctx.pspace.get(name) or {}
        lo, hi = float(entry.get("min")), float(entry.get("max"))
        if not lo <= std <= hi:
            failed[name] = (f"最近的 {series} 值 {_fmt_value(std)} 超出参数区间 "
                            f"[{_fmt_value(lo)}, {_fmt_value(hi)}]")
            continue
        snapped[name] = std
        infos[name] = {
            "raw": raw, "std": std,
            "pct_err": res.get("pct_err"), "series": res.get("series"),
        }
    return snapped, infos, failed


def _reused_row(source: dict, out_of_envelope: bool, ts: str) -> dict:
    """复用行：与 source 完全同参 → 不仿真，整行结论照抄并如实标注来源。"""
    row = copy.deepcopy(source)
    for key in ("purpose", "snap_series", "provenance"):
        row.pop(key, None)
    row["point_id"] = uuid.uuid4().hex[:12]
    row["ts"] = ts
    row["out_of_envelope"] = bool(out_of_envelope)
    row["reused_from"] = str(source.get("point_id") or "")
    row["provenance"] = {
        "reused": True,                      # 本点没有仿真：结论复用自 source
        "source_point_id": row["reused_from"],
        "simulation_id": str(source.get("simulation_id") or ""),
    }
    return row


def _write_back_best(ctx: _Ctx, best_row: dict, *, required: bool = True) -> dict:
    """把连续最优点的参数值回写工作区（写入前照常核对指纹）。

    两种用途：required=True —— 吸附验证不达标后把工作区从（未采用的）吸附
    值恢复成连续最优；required=False —— 吸附无需改值时的一致性回写（作业
    跑完后工作区停的是最后一个评估点，不一定是最优点）。
    回写的是本作业里真实仿真过的那一组值，不补跑仿真 —— 它的数据集就是
    证据（point_id / simulation_id 一并记下）。回写后的网表指纹应与最优点
    当初的 netlist_sha 一致，netlist_sha_match 如实记录是否一致。
    """
    info: dict = {
        "attempted": True, "ok": False, "required": bool(required),
        "point_id": best_row.get("point_id"),
        "simulation_id": str(best_row.get("simulation_id") or ""),
        "simulated": False,                  # 回写不产生新的仿真结果
        "netlist_sha": "", "netlist_sha_match": None, "error": "",
    }
    try:
        sha = _check_fingerprint(ctx)
        values = _expr_strings(ctx.spec, ctx.names,
                               ctx._strategy_coords(best_row["params"]))
        written = ctx.executor.set_variables(ctx.spec, values, sha)
        netlist_sha = str(((written.get("design_version") or {}).get("netlist_sha")) or "")
        if not netlist_sha:
            raise ValueError(written.get("error") or "缺少写后网表指纹")
        info["netlist_sha"] = netlist_sha
        expected = str(best_row.get("netlist_sha") or "")
        info["netlist_sha_match"] = (netlist_sha == expected) if expected else None
        info["ok"] = info["netlist_sha_match"] is not False
    except _JobStop as stop:
        info["error"] = f"作业已停止（{stop.kind}），未回写"
    except Exception as exc:  # noqa: BLE001
        info["error"] = f"{type(exc).__name__}: {exc}"
    return info


def _snap_verify_best(ctx: _Ctx) -> dict:
    """达标最优点的 E 系列吸附 + 补跑仿真验证（2026-11-27 F5；A3 接线）。

    只吸附单位属于电阻/电容/电感族的参数（频率、长度等一律不动），系列
    取 spec.snap_series（默认 E12）。吸附值与连续值不同才补跑验证：验证
    仍达标（state=done 且 feasible）→ 采用吸附值（kept=snapped，工作区此时
    持有的就是可采购值）；不达标 → 按"先 E12，恶化才退 E24"退到 E24 再验
    一次；仍不达标 → 把连续最优值回写工作区，使工作区与报告一致（见
    writeback）。每次验证仿真都是预算之外的额外仿真，逐次计入
    progress.snap_verify_sims，并以 purpose=snap_verify 的点行落在 points
    里（吸附值恰与本作业已评估点同参时直接复用，不补跑）。任何意外
    （rfcalc 缺失/作业停止）都以 reason 记录并保留连续值，绝不炸作业 ——
    吸附是增强步骤，不改变原优化结论。
    """
    requested = str(ctx.spec.get("snap_series") or "E12").strip().upper()
    rec: dict = {
        "enabled": True,
        "requested_series": requested,
        "series": requested,       # 最后一次尝试的系列
        "tolerance_pct": _SNAP_TOLERANCE_PCT.get(requested),
        "applied": False,          # 吸附值最终被采用（kept=snapped）才为 True
        "params": {},              # {name: {raw, std, pct_err, series}}
        "skipped": {},             # {name: 原因}（该参数保留连续值）
        "attempts": [],            # 每次验证一条：{series, verify_point_id, ...}
        "verify_point_id": None,
        "verify_feasible": None,
        "verify_objective": None,
        "final_point_id": None,    # 最终留在工作区里的设计对应的点
        "kept": "continuous",
        "reason": "",
        "writeback": None,         # 连续最优回写记录（仅不达标时出现）
    }
    best_id = ctx.job.progress.get("best_point_id")
    best_row = next((p for p in ctx.job.points
                     if p.get("point_id") == best_id), None)
    if (not best_row or best_row.get("state") != "done"
            or not best_row.get("feasible")
            or best_row.get("objective") is None):
        rec["reason"] = "无可吸附的最优点（没有 feasible 且有分数的 done 点）"
        return rec

    try:
        raw_params = {name: float(best_row["params"][name]) for name in ctx.names}
    except (KeyError, TypeError, ValueError) as exc:
        rec["reason"] = f"最优点参数不可解析：{type(exc).__name__}: {exc}"
        return rec
    rcl_names, skipped = _rcl_params(ctx)
    rec["skipped"] = dict(skipped)
    rec["final_point_id"] = best_id
    if not rcl_names:
        rec["reason"] = "最优点没有电阻/电容/电感类参数，无可吸附项，保留连续值"
        return rec
    try:
        import rfcalc  # 延迟 import：吸附关闭/离线环境都不影响主流程
    except Exception as exc:  # noqa: BLE001
        rec["reason"] = f"rfcalc 不可用：{type(exc).__name__}: {exc}"
        return rec

    # 系列链：E12 起步时才允许退到 E24（更细的一档）；E24 是终点。
    chain = list(oj.SNAP_SERIES) if requested == "E12" else [requested]
    failures: list[str] = []
    for series in chain:
        rec["series"] = series
        rec["tolerance_pct"] = _SNAP_TOLERANCE_PCT[series]
        snapped, infos, failed = _snap_values(ctx, series, raw_params, rcl_names)
        for name, why in failed.items():
            rec["skipped"][name] = f"{series}：{why}"
        rec["params"] = infos
        changed = [n for n in rcl_names if snapped[n] != raw_params[n]]
        if not changed:
            # 没有需要改的值：不补跑仿真。但作业跑完后工作区停的是最后一个
            # 评估点（不一定是最优点）—— 仍把最优点写回，使工作区与报告
            # 一致（一致性回写，required=False）。
            writeback = _write_back_best(ctx, best_row, required=False)
            rec.update(writeback=writeback,
                       verify_point_id=best_row.get("point_id"),
                       verify_feasible=True,
                       verify_objective=best_row.get("objective"),
                       final_point_id=best_row.get("point_id"))
            if failed:
                # 最近 E 值超出参数区间 / standard_value 失败：值没变，不是
                # "已在系列上"，如实按连续值报告。
                rec.update(applied=False, kept="continuous",
                           reason=f"可吸附参数的最近 {series} 值不可用（见 skipped），"
                                  "保留连续值")
            else:
                # 全部 RCL 参数本就在该系列上：最优点本身已是可采购值。
                rec.update(applied=True, kept="snapped",
                           reason=f"最优点 RCL 参数已在 {series} 上，无需吸附与补跑")
            return rec

        # 补跑验证：吸附值 → 策略坐标 → 夹回边界 → 复用单点流水
        # （batch_sha 不传 → 独立核对一次指纹，符合"写入前必须核对"契约）。
        vec = _clip(ctx._strategy_coords(snapped), ctx.bounds)
        source = ctx.find_simulated(vec)
        ts = oj.utc_now()
        if source is not None:
            row = _reused_row(source, False, ts)
            reused = True
        else:
            reused = False
            ctx.job.progress["sims_requested"] += 1
            ctx.emit("optimizing", f"达标后吸附 E 系列（{series}）并补跑验证："
                     + ", ".join(f"{n}={snapped[n]:.12g}" for n in ctx.names))
            try:
                row = _run_single_point(ctx, vec, False, ts)
            except _JobStop as stop:
                # 取消/墙钟/设计变更打断验证：不落行不计数（回滚请求计数），
                # 结果保留连续值 —— set_variables 若已执行，工作区可能停在
                # 吸附值上；作业正在停止，不再追加 ADS 写入，如实报告。
                ctx.job.progress["sims_requested"] -= 1
                rec["writeback"] = {
                    "attempted": False, "ok": False, "required": True,
                    "point_id": best_id,
                    "error": f"作业已停止（{stop.kind}）"}
                rec["reason"] = (f"吸附验证（{series}）被作业停止打断（{stop.kind}），"
                                 "保留连续值；工作区可能停在吸附验证值上，"
                                 "请按 best_point 参数核对后再下结论")
                return rec
        row["purpose"] = "snap_verify"     # 预算之外的额外验证仿真，显式可查
        row["snap_series"] = series
        ctx.job.add_point(row)
        if not reused:
            ctx.job.progress["sims_done"] += 1   # 诚实计数：验证轮占一个仿真点
            ctx.job.progress["snap_verify_sims"] = \
                ctx.job.progress.get("snap_verify_sims", 0) + 1
        attempt = {
            "series": series,
            "verify_point_id": row.get("point_id"),
            "verify_feasible": bool(row.get("feasible")),
            "verify_objective": row.get("objective"),
            "reused": reused,
            "state": row.get("state"),
            "failure_kind": row.get("failure_kind") or "",
        }
        rec["attempts"].append(attempt)
        rec["verify_point_id"] = row.get("point_id")
        rec["verify_feasible"] = bool(row.get("feasible"))
        rec["verify_objective"] = row.get("objective")
        if row.get("state") == "done" and row.get("feasible") \
                and row.get("objective") is not None:
            improved = (False if reused
                        else ctx.job.note_best(row["point_id"], float(row["objective"])))
            rec["applied"] = True
            rec["kept"] = "snapped"
            rec["final_point_id"] = row.get("point_id")
            rec["reason"] = (
                f"吸附到 {series} 后仍达标"
                + ("且刷新最优，吸附值即最终结果" if improved
                   else "（分数略逊连续最优）；工作区已持有可采购的吸附值，"
                        "指标见 verify_point_id 对应的点")
                + (f"；此前 {('、'.join(failures))}" if failures else ""))
            return rec
        failures.append(f"{series} 吸附后不达标（{row.get('failure_kind') or row.get('state')}）")

    # 全部系列都不达标：回写连续最优，工作区与报告一致。
    rec["kept"] = "continuous"
    rec["final_point_id"] = best_id
    rec["writeback"] = _write_back_best(ctx, best_row)
    detail = "；".join(failures)
    if rec["writeback"].get("ok"):
        rec["reason"] = (f"{detail}；已把连续最优值（{best_id}）回写工作区，"
                         "结果与工作区一致")
    else:
        rec["reason"] = (
            f"{detail}；连续最优值（{best_id}）回写工作区失败"
            f"（{rec['writeback'].get('error')}）—— 工作区当前停在吸附验证值上，"
            "请按 best_point 参数手动回写后再下结论")
    return rec


def _run_opt_job_locked(ctx: _Ctx, config: dict | None) -> None:
    job = ctx.job

    # 依赖缺省值（_Ctx 里没给默认工厂 —— 只有真跑才需要它们）
    if ctx.executor is None:
        ctx.executor = _default_executor(job, config or {})
    if ctx.train_table is None:
        ctx.train_table = _default_train_table()
    if ctx.provenance is None:
        ctx.provenance = _default_provenance()
    if ctx.compute is None and ctx.method == "bayes":
        ctx.compute = _default_compute()

    # 目标/约束表达式集合（read_traces 一次性读齐）
    seen = set()
    exprs = []
    for entry in ctx.objectives + ctx.constraints:
        expr = str(entry.get("expr") or "")
        if expr and expr not in seen:
            seen.add(expr)
            exprs.append(expr)
    ctx.exprs = exprs

    final: tuple[str, str | None] | None = None  # (stop_kind or None, ...)
    try:
        ctx.emit("optimizing", f"优化作业 {job.job_id} 开始"
                 f"（method={ctx.method}, 预算 {ctx.max_sims} 点 / "
                 f"{int(ctx.wall_clock_s)}s）")
        batch_index = 0
        while final is None:
            # ---- 批间终止检查（顺序：取消 → 墙钟 → 预算）-------------------
            if ctx.cancelled():
                final = (oj.STOP_USER_CANCEL, None)
                break
            if ctx.wall_exceeded():
                final = (oj.STOP_BUDGET_WALL, None)
                break
            if job.progress["sims_done"] >= ctx.max_sims:
                final = (oj.STOP_BUDGET_SIMS, None)
                break

            k = min(ctx.opts["batch_k"], ctx.max_sims - job.progress["sims_done"])
            if k <= 0:
                final = (oj.STOP_BUDGET_SIMS, None)
                break
            try:
                pts, ooe_flags = _select_batch(ctx, k, batch_index)
            except _JobStop as stop:
                final = (stop.kind, stop.message)
                break
            batch_index += 1
            ooe_flags = ooe_flags if ooe_flags is not None else [False] * len(pts)

            # ---- ①′ 批首指纹核对（2026-11-27 F4）：每批开头核对一次，批内
            # 各点复用。指纹 exclude_var_values=True（纯 VAR 改值不改结构
            # sha），逐点核对只是重复 ADS HTTP；批间重新核对保证外部改动
            # 仍会在下一批开头被发现。不匹配 → 作业级停止（下文统一落账）；
            # 拿不到 → 整批按失败行落账（口径同旧逐点 _FingerprintUnavailable），
            # 作业继续、下批再试。租约互斥下只有本作业在写，批级核对仍安全。
            batch_sha = ""
            batch_fp_error = ""
            try:
                batch_sha = _check_fingerprint(ctx)
            except _JobStop as stop:
                final = (stop.kind, stop.message)
                break
            except _FingerprintUnavailable as exc:
                batch_fp_error = str(exc)

            # ---- ② 执行步：逐点 ------------------------------------------
            batch_rows = 0
            batch_reused = 0        # 本批与已评估点完全同参、直接复用的点数
            batch_failed = 0
            improved = False
            points_since_save = 0   # 2026-11-27 F3：每 5 点落盘一次的计数器
            for vec, ooe in zip(pts, ooe_flags):
                if ctx.cancelled():
                    final = (oj.STOP_USER_CANCEL, None)
                    break
                if ctx.wall_exceeded():
                    final = (oj.STOP_BUDGET_WALL, None)
                    break
                if job.progress["sims_done"] >= ctx.max_sims:
                    final = (oj.STOP_BUDGET_SIMS, None)
                    break
                # 完全同参的已评估点：复用结论、不重复仿真（A4）。不占仿真
                # 预算（sims_done/sims_requested 都不动），单独计数。批首
                # 指纹拿不到时不复用 —— 结构没法确认，照旧按失败行落账。
                source = None if batch_fp_error else ctx.find_simulated(vec)
                if source is not None:
                    row = _reused_row(source, ooe, oj.utc_now())
                    job.add_point(row)
                    job.progress["points_reused"] = \
                        job.progress.get("points_reused", 0) + 1
                    batch_reused += 1
                    ctx.emit("optimizing",
                             f"第 {batch_index} 批第 {batch_reused}/{len(pts)} 点："
                             f"与已评估点 {row['reused_from']} 完全同参，"
                             "复用其结果（不重复仿真）")
                    continue
                job.progress["sims_requested"] += 1
                ctx.emit("optimizing",
                         f"第 {batch_index} 批第 {batch_rows + 1}/{len(pts)} 点："
                         + ", ".join(f"{n}={v}" for n, v in
                                     _expr_strings(ctx.spec, ctx.names, vec).items()))
                try:
                    if batch_fp_error:
                        # 批首指纹拿不到：整批按失败行落账（2026-11-27 F4）
                        row = _fingerprint_failed_row(ctx, vec, oj.utc_now(),
                                                      batch_fp_error)
                    else:
                        row = _run_single_point(ctx, vec, ooe, oj.utc_now(),
                                                batch_sha=batch_sha)
                except _JobStop as stop:
                    # 设计变了/换工作区：本点不执行，直接作业级停止
                    final = (stop.kind, stop.message)
                    break
                job.add_point(row)
                job.progress["sims_done"] += 1
                batch_rows += 1
                if row.get("state") == "done":
                    # 最优只看可行点：违约/拒收点的分数不是合法设计的分数
                    if row.get("feasible") and row.get("objective") is not None:
                        improved = bool(job.note_best(
                            row["point_id"], float(row["objective"]))) or improved
                else:
                    batch_failed += 1
                # 2026-11-27 F3：从"每点全量重写+.bak"降为每 5 点一存
                # （紧凑写、不轮换 .bak）；批末/终态必存兜底，中途断电最多
                # 丢最近 4 个已完成点的盘上可见性（内存不丢，终态会全量落）。
                points_since_save += 1
                if points_since_save >= 5:
                    ctx.save(bak=False, compact=True)
                    points_since_save = 0

            if final is not None:
                break
            if not batch_rows:
                if batch_reused:
                    # 整批都是已评估点的重复：选点策略拿不出新点，再循环也
                    # 不会有新信息 —— 按收敛收尾（结果完整，不算 partial）。
                    final = (oj.STOP_CONVERGED,
                             f"第 {batch_index} 批选点全部与已评估点重复，"
                             "没有可新评估的点")
                    break
                # 一批一个点都没执行成（理论上只在计划耗尽/预算夹缝发生）
                final = (oj.STOP_BUDGET_SIMS if job.progress["sims_done"] >= ctx.max_sims
                         else oj.STOP_PLAN_EXHAUSTED, None)
                break

            job.progress["batches"] = batch_index
            # 2026-11-27 F3：批末必存（紧凑写、不轮换 .bak）——批级停止检查
            # 之前先把整批结果钉在盘上，取消/失败也走终态全量保存。
            ctx.save(bak=False, compact=True)

            # ---- ③ 批级终止：失败率 → 收敛 --------------------------------
            ctx.check_running()
            if batch_failed / batch_rows > 0.5:
                final = (oj.STOP_FAILURE_RATE,
                         f"第 {batch_index} 批失败率 {batch_failed}/{batch_rows} 超过 0.5")
                break
            if improved:
                ctx.stale_batches = 0
            else:
                # 还没有可行点时，"离可行域更近"也算进展（最小归一化违约量
                # 下降）。否则默认配置（batch_k=4、GP_MIN=8、stale_batches=3）
                # 下 GP 刚接手第一批就会以"连续无改进"收尾，约束一紧就永远
                # 找不到可行解（A2）。
                closest = ctx.min_violation()
                approaching = (job.progress.get("best_point_id") is None
                               and closest < ctx.best_violation_seen)
                ctx.best_violation_seen = min(ctx.best_violation_seen, closest)
                if approaching:
                    ctx.stale_batches = 0
                    ctx.emit("optimizing",
                             f"尚无可行点；最小归一化违约量降到 {closest:.4g}，"
                             "继续逼近可行域")
                else:
                    ctx.stale_batches += 1
                    if ctx.stale_batches >= ctx.opts["stale_batches"]:
                        final = (oj.STOP_CONVERGED,
                                 f"连续 {ctx.stale_batches} 批无改进")
                        break
    except _JobStop as stop:
        final = (stop.kind, stop.message)

    # ---- E 系列吸附验证（2026-11-27 F5；A3 接线）：仅预算内正常收尾 + 开关开启 -----
    # 开关默认关闭（spec.snap_standard_values 不为真 → 行为与旧版完全一致）。
    if (final is not None and final[0] in _SNAP_ELIGIBLE_STOPS
            and bool((ctx.spec or {}).get("snap_standard_values"))
            and not ctx.cancelled() and not ctx.wall_exceeded()):
        try:
            job.snap = _snap_verify_best(ctx)
            writeback = job.snap.get("writeback") or {}
            if writeback.get("attempted") and writeback.get("required", True) \
                    and not writeback.get("ok"):
                # 工作区被留在（未采用的）吸附值上且没能恢复 = 工作区与报告
                # 不一致，是真问题：done 作业也要显式报错（否则模型会把
                # best_point 当成工作区现状）。一致性回写失败不算 —— 那时
                # 工作区只是停在最后评估点上，与不开吸附时一样。
                job.error = ("吸附验证不达标，且连续最优值回写工作区失败："
                             "工作区当前停在吸附验证值上，请按 best_point "
                             f"参数手动回写（{writeback.get('error')}）")
            ctx.emit("optimizing",
                     f"E 系列吸附：kept={job.snap.get('kept')} "
                     f"（{job.snap.get('reason')}）")
        except Exception as exc:  # noqa: BLE001
            # 吸附验证是增强步骤：任何意外都不改变作业结论，只留记录。
            job.snap = {"enabled": True, "applied": False,
                        "kept": "continuous",
                        "reason": f"吸附验证异常：{type(exc).__name__}: {exc}"}

    # ---- 终态落账 ----------------------------------------------------------
    kind, message = final
    state = _STOP_KIND_STATE.get(kind, oj.STATE_DONE)
    try:
        if state == oj.STATE_DONE:
            # R5：done 的停止详情走 stop_detail 通道，绝不进 error——
            # 否则 converged 这类成功作业会被验收闸门（见 error 即判失败）
            # 误判成失败。
            job.mark_done(kind, stop_detail=message or "")
        elif state == oj.STATE_STOPPED:
            job.mark_stopped(kind)
        elif state == oj.STATE_CANCELLED:
            job.mark_cancelled()
        elif state == oj.STATE_TIMED_OUT:
            job.mark_timed_out()
        else:  # pragma: no cover — 词表封闭，防御性兜底
            job.mark_done(kind)
    except oj.IllegalTransition:
        pass  # 已是终态（例如异常路径先标了 failed）—— 如实保留
    if message and state != oj.STATE_DONE:
        # R5：非 done 终态维持现状——message 是真异常/中断详情，照旧进 error；
        # done 的详情已随 mark_done 落 stop_detail，不再无差别写 error。
        job.error = message if not job.error else job.error
    ctx.save()
    ctx.emit("optimizing",
             f"优化作业 {job.job_id} 结束：state={job.state} "
             f"stop={job.stop_reason} 完成 {job.progress['sims_done']} 点"
             + (f"（{message}）" if message else ""))


def start_job(spec: dict, config: dict | None = None,
              cancel_event: threading.Event | None = None,
              **injections) -> oj.OptimizationJob:
    """冻结 spec → 建作业 → 落盘 → 后端线程起跑（契约 §1.5 的 handler 入口）。

    返回作业对象供调用方轮询 state；取消事件由调用方持有并传播（契约 §3：
    job_id 派发前登记本轮 turn 由接线层负责）。注入参数原样转发 run_opt_job。

    spec 没给 seed 时先生成非常量种子再冻结（A4：同一份 spec 多次提交轨迹
    不同，且种子随冻结 spec 落盘、事后可复现）。
    """
    if spec.get("seed") is None:
        spec = dict(spec, seed=oj.new_seed())
    frozen = oj.freeze_spec(spec)
    _require_verified_spec(frozen)
    job = oj.OptimizationJob(spec=frozen)
    job.save()
    thread = threading.Thread(
        target=run_opt_job,
        args=(job, config, cancel_event or threading.Event()),
        kwargs=dict(injections),
        name=f"opt-{job.job_id}", daemon=True)
    thread.start()
    return job
