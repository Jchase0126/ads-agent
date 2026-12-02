"""实机验收驱动 harness：优化回路（run_optimization）直驱验收，不经 LLM / agent。

用法::

    python tools/acceptance_opt.py --config <config.ini> --plan <plan.json> \
        --out <dir> [--job-id LABEL] [--timeout S]

职责（优化回路实机验收第三波 · A 路）：
  * 读 ADS Agent 的 config.ini —— 照 backend/config.py 的 load() 惯例：设
    ADS_AGENT_CONFIG 环境变量后调 config.load()，语义与后端进程完全一致；
  * 读 plan JSON（schema 见下），直调 backend/tools.py 的
    run_optimization_handler(cfg, args, job_id=..., cancel_event=None)
    —— 即 agent 派发 run_optimization 时走的那条真链路，只是绕过 LLM；
  * 若 handler 达到后端等待上限并请求取消（wait_timeout=True），用
    backend/optimization_job.py 的 load_job_ex 等待作业终态落盘
    （上限 --timeout 秒）；
  * 把终态证据写成 JSON 落到 --out 目录，退出码如实反映验收结论。

plan JSON schema（本文件定义；验收计划是输入，不含任何机密）。
支持两种形状，按"顶层是否含对象型 run_optimization_args"识别::

  形状一 · 平铺（本 harness 自造 / 既有用例）::

    {
      "workspace": "D:/ws/demo_wrk",   // 必填，非空字符串；与 ADS 工作区一致
      "library": "AntLib",             // 必填，非空字符串
      "cell": "patch_w4",              // 必填，非空字符串（要优化的设计）
      "view": "schematic",             // 可选，默认 "schematic"
      "parameter_space": {             // 必填，非空；每维 {min, max, unit?, log?, step?}
        "W": {"min": 2.0, "max": 8.0, "unit": "mm"}
      },
      "objectives": [                  // 必填，非空
        {"expr": "S11_dB", "direction": "minimize", "weight": 1.0}
      ],
      "constraints": [                 // 可选；op ∈ >= <= > < ==
        {"expr": "S11_dB", "op": "<=", "value": -10.0}
      ],
      "method": "random",              // 可选 sweep / random / bayes，默认 bayes
      "budget": {"max_sims": 6, "wall_clock_s": 60},
                                       // 必填（验收计划要求显式预算）；
                                       // max_sims >= 2；0 < wall_clock_s <= 14400
      "seed": 7,                       // 可选整数
      "wait_timeout": 20               // 可选秒数：本次运行覆盖后端等待上限
                                       //（tools.TIMEOUTS["run_optimization"]，
                                       // agent 平时用 15000）；缺省不动后端默认
    }

  形状二 · 嵌套（tools/acceptance_workspace.py 的产物，实机 B 路计划）::
    顶层是完整机读计划（plan_version / generator / description / workspace /
    circuit / metric_plan / steps），run_optimization 参数整体收在
    run_optimization_args 块内（键同形状一，含 workspace）::

    {
      "plan_version": 1, "generator": "...", "description": "...",
      "workspace": {"path": "...", "library": "...", "cell": "...", "view": "..."},
      "circuit": {...}, "metric_plan": {...}, "steps": [...],
      "run_optimization_args": { ... 同形状一的 run_optimization 参数 ... },
      "wait_timeout": 20               // 可选；harness 旋钮只认顶层，
                                       // 塞进 run_optimization_args 按未知键拒绝
    }

  两种形状下 library / cell / view / parameter_space / objectives /
  constraints / method / budget / seed 一律从 run_optimization_args（无该
  块则平铺顶层）读；workspace 顶层与块内两处皆可（顶层还接受形状二的
  {"path": ...} 块），同时存在时必须指向同一工作区（os.path 归一化比较），
  不一致拒绝执行。

  校验分两层：本文件先做结构检查（尽早给人话错误，不开作业），再把同一组
  参数交给 handler 自己的 _validate_run_optimization_args 终审 —— 保证
  "验收计划能被接受" 与 "agent 提交能被接受" 永远是同一套标准。

证据 JSON（写 --out/acceptance_<标签>_<时间戳ms>.json，写盘前统一
scrub_secrets）::

    schema / generated_at / plan / requested_job_label
    job{job_id, state, partial, stop_reason, error, handler_error, progress,
        n_points, best_point, spec_sha256, spec_verify_ok, design_fingerprint,
        created_at, updated_at, job_file, job_file_corrupt, recovered_from_backup}
    points[ ...全量点行，每点附 provenance（sim_records 记录 + 数据集 SHA 复核）... ]
    train_table{path, exists, rows_total, rows_this_job, missing_feasible_point_ids}
    recheck{applicable, found, ...最优点复核（同参数复核点 + 数据集 SHA 复核）}
    wait{handler_wait_timeout, handler_note, plan_wait_timeout_s,
         poll_timeout_s, reached_terminal}
    duration_s{handler, poll, total}
    fail_reason / acceptance_pass

  cfg（可能含 llm_api_key / ads_token）从不进证据；任何形如
  token / api_key / secret / password 的键写盘前一律替换为 [REDACTED]。

退出码::

    0  作业完整结束、冻结定义有效，并且可行点的仿真证据通过核对
    1  其他一切（plan/ini 非法、作业被拒、stopped/failed/cancelled/
       timed_out、--timeout 内未到终态）—— stderr 给人话原因，失败如实。

纪律：本 harness 是只读驱动 + 证据落盘，不改 backend/agent 任何文件；
只用标准库；不打印 cfg / 密钥 / 令牌。
"""

import argparse
import hashlib
import json
import os
import sys
import time

# ---------------------------------------------------------------------------
# sys.path：backend/（平铺模块）与 tools/（本文件所在目录）。
# 刻意**不**把项目根加进来 —— 根下的 tools/ 目录会被当成 namespace package
# 遮蔽 backend/tools.py（ToolExecutor 里 `import tools` 必须命中后者）。
# ---------------------------------------------------------------------------
_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
_BACKEND = os.path.join(_ROOT, "backend")
for _p in (_BACKEND, _HERE):
    if _p not in sys.path:
        sys.path.append(_p)

EXIT_OK = 0
EXIT_FAILED = 1

EVIDENCE_SCHEMA = "ads-agent/acceptance_opt.v1"
DEFAULT_POLL_TIMEOUT_S = 600.0
POLL_INTERVAL_S = 0.5

#: 计划允许的键（多余键一律拒绝 —— 拼错字段名应当场暴露，而不是被静默忽略）
_PLAN_ALLOWED_KEYS = ("workspace", "library", "cell", "view", "parameter_space",
                      "objectives", "constraints", "method", "budget", "seed",
                      "wait_timeout")

#: 嵌套形状（tools/acceptance_workspace.py 产物）识别键与顶层允许键：
#: run_optimization 参数整体收在 run_optimization_args 块内，顶层另带
#: 计划元信息（plan_version / generator / description / workspace 块 /
#: circuit / metric_plan / steps）。wait_timeout 是本 harness 的旋钮，
#: 只认顶层 —— 塞进块内按未知键拒绝。
_PLAN_NESTED_BLOCK_KEY = "run_optimization_args"
_PLAN_META_KEYS = ("plan_version", "generator", "description", "workspace",
                   "circuit", "metric_plan", _PLAN_NESTED_BLOCK_KEY, "steps")
_PLAN_NESTED_ALLOWED_KEYS = _PLAN_ALLOWED_KEYS + _PLAN_META_KEYS

#: run_optimization_args 块内允许的键（= handler args 键全集）
_SRC_ALLOWED_KEYS = ("workspace", "library", "cell", "view", "parameter_space",
                     "objectives", "constraints", "method", "budget", "seed")

_PLAN_METHODS = ("sweep", "random", "bayes")
#: 对齐 backend/tools.py 的 _OPT_CONSTRAINT_OPS / _OPT_WALL_CLOCK_MAX_S
_PLAN_CONSTRAINT_OPS = (">=", "<=", ">", "<", "==")
_PLAN_WALL_CLOCK_MAX_S = 14400
_PLAN_WAIT_TIMEOUT_MAX_S = 20000

#: 证据脱敏：这些键名（小写全等）一律 [REDACTED]
_SECRET_KEY_NAMES = frozenset({
    "token", "api_key", "apikey", "access_token", "refresh_token",
    "secret", "password", "passwd", "authorization", "auth",
    "ads_token", "llm_api_key", "upload_token", "feedback_upload_token",
})


class AcceptanceError(Exception):
    """验收驱动自身口径的错误（plan/config 非法等），人话文案。"""


class PlanError(AcceptanceError):
    """plan JSON 非法。"""


class ConfigError(AcceptanceError):
    """配置 ini 非法/缺失。"""


# ---------------------------------------------------------------------------
# plan 载入与校验
# ---------------------------------------------------------------------------

def load_plan(path: str) -> dict:
    """读 plan JSON；不存在 / 非 JSON / 顶层不是对象都给人话错误。"""
    if not os.path.isfile(path):
        raise PlanError(f"plan 文件不存在：{path}")
    try:
        with open(path, encoding="utf-8") as fh:
            plan = json.load(fh)
    except json.JSONDecodeError as exc:
        raise PlanError(f"plan 不是合法 JSON：{exc}") from exc
    except OSError as exc:
        raise PlanError(f"plan 读取失败：{type(exc).__name__}: {exc}") from exc
    if not isinstance(plan, dict):
        raise PlanError(f"plan 顶层必须是 JSON 对象（收到 {type(plan).__name__}）")
    return plan


def _run_opt_source(plan: dict) -> dict:
    """run_optimization 参数来源：嵌套块（acceptance_workspace 产物）优先，
    否则平铺顶层（本 harness 自造形状）。"""
    src = plan.get(_PLAN_NESTED_BLOCK_KEY)
    if isinstance(src, dict):
        return src
    return plan


def _workspace_str(value, label: str) -> tuple:
    """workspace 候选值 → (字符串或 "", 错误消息或 None)。

    接受非空字符串，或形状二顶层 workspace 块 {"path": 非空字符串, ...}。
    """
    if isinstance(value, str) and value.strip():
        return value, None
    if isinstance(value, dict):
        path = value.get("path")
        if isinstance(path, str) and path.strip():
            return path, None
    return "", f"{label} 必须是非空字符串或含非空 path 的对象（收到 {value!r}）"


def _plan_workspace(plan: dict, src: dict, nested: bool) -> tuple:
    """workspace 解析（validate_plan / plan_to_handler_args 共用一套口径）
    → (生效 workspace 字符串或 "", errors)。

    平铺形状：只认顶层 workspace 字符串（口径与旧版逐字一致）。
    嵌套形状：run_optimization_args.workspace 与顶层 workspace（字符串或
    {path, ...} 块）皆可，至少一处；两处都有时按 os.path 归一化比较，
    不一致报错 —— A↔B 集成缝的护栏（同一份计划两处工作区必须相同）。
    """
    if not nested:
        v = plan.get("workspace")
        if isinstance(v, str) and v.strip():
            return v, []
        return "", [f"plan.workspace 必须是非空字符串（收到 {v!r}）"]
    errors: list = []
    s_val = t_val = None
    if src.get("workspace") is not None:
        s_val, err = _workspace_str(src["workspace"],
                                    "run_optimization_args.workspace")
        if err:
            errors.append(err)
    if plan.get("workspace") is not None:
        t_val, err = _workspace_str(plan["workspace"], "plan.workspace")
        if err:
            errors.append(err)
    if (s_val and t_val
            and os.path.normcase(os.path.normpath(s_val))
            != os.path.normcase(os.path.normpath(t_val))):
        errors.append("plan.workspace 与 run_optimization_args.workspace "
                      f"不一致：{t_val!r} != {s_val!r}"
                      "（同一份计划两处工作区必须相同）")
    workspace = s_val or t_val or ""
    if not workspace and not errors:
        errors.append("plan 缺少 workspace：顶层 workspace 与 "
                      "run_optimization_args.workspace 至少要有一处")
    return workspace, errors


def validate_plan(plan: dict) -> None:
    """plan 结构校验（镜像 handler 口径，尽早拒绝；非法即抛 PlanError）。

    支持两种形状（见模块头）：平铺（A 路自造）与嵌套（acceptance_workspace
    产物，run_optimization 参数收在 run_optimization_args 块内）。
    终审仍由 handler 的 _validate_run_optimization_args 做（见
    plan_to_handler_args），这里只负责"不合格的计划根本不该开作业"。
    """
    errors: list = []
    nested = isinstance(plan.get(_PLAN_NESTED_BLOCK_KEY), dict)
    src = plan.get(_PLAN_NESTED_BLOCK_KEY) if nested else plan
    lbl = "run_optimization_args" if nested else "plan"

    if nested:
        unknown = [k for k in plan if k not in _PLAN_NESTED_ALLOWED_KEYS]
        if unknown:
            errors.append(f"plan 含未知顶层键 {unknown!r}（允许的键："
                          f"{'、'.join(_PLAN_NESTED_ALLOWED_KEYS)}）")
        src_unknown = [k for k in src if k not in _SRC_ALLOWED_KEYS]
        if src_unknown:
            errors.append(f"run_optimization_args 含未知键 {src_unknown!r}"
                          f"（允许的键：{'、'.join(_SRC_ALLOWED_KEYS)}；"
                          f"wait_timeout 是本 harness 的旋钮，只认顶层）")
    else:
        unknown = [k for k in plan if k not in _PLAN_ALLOWED_KEYS]
        if unknown:
            errors.append(f"plan 含未知键 {unknown!r}（允许的键：{'、'.join(_PLAN_ALLOWED_KEYS)}）")

    _workspace, ws_errors = _plan_workspace(plan, src, nested)
    errors.extend(ws_errors)

    for key in ("library", "cell"):
        v = src.get(key)
        if not isinstance(v, str) or not v.strip():
            errors.append(f"{lbl}.{key} 必须是非空字符串（收到 {v!r}）")
    view = src.get("view")
    if view is not None and (not isinstance(view, str) or not view.strip()):
        errors.append(f"{lbl}.view 必须是非空字符串或缺省（收到 {view!r}）")

    space = src.get("parameter_space")
    if not isinstance(space, dict) or not space:
        errors.append(f"{lbl}.parameter_space 必须是非空对象："
                      "{VAR: {min, max, unit?, log?, step?}}")
    else:
        for name, dim in space.items():
            label = f"{lbl}.parameter_space[{name!r}]"
            if not isinstance(dim, dict):
                errors.append(f"{label} 必须是对象（{{min, max, ...}}）")
                continue
            low, high = dim.get("min"), dim.get("max")
            for side, v in (("min", low), ("max", high)):
                if isinstance(v, bool) or not isinstance(v, (int, float)):
                    errors.append(f"{label}.{side} 必须是数值（收到 {v!r}）")
            if (isinstance(low, (int, float)) and not isinstance(low, bool)
                    and isinstance(high, (int, float)) and not isinstance(high, bool)
                    and not low < high):
                errors.append(f"{label} 要求 min < max（收到 {low!r} ~ {high!r}）")
            log_dim = dim.get("log", False)
            if not isinstance(log_dim, bool):
                errors.append(f"{label}.log 只接受 true/false（收到 {log_dim!r}）")
            step = dim.get("step")
            if step is not None and (isinstance(step, bool)
                                     or not isinstance(step, (int, float)) or step <= 0):
                errors.append(f"{label}.step 必须是正数（收到 {step!r}）")
            if (log_dim and isinstance(low, (int, float))
                    and not isinstance(low, bool) and low <= 0):
                errors.append(f"{label} 是 log 维：min 必须为正数（收到 {low!r}）")
            unit = dim.get("unit")
            if unit is not None and not isinstance(unit, str):
                errors.append(f"{label}.unit 必须是字符串或 null（收到 {unit!r}）")

    objectives = src.get("objectives")
    if not isinstance(objectives, list) or not objectives:
        errors.append(f"{lbl}.objectives 必须是非空数组："
                      "[{expr, direction, weight?}]")
    else:
        for i, item in enumerate(objectives):
            if not isinstance(item, dict):
                errors.append(f"{lbl}.objectives[{i}] 必须是对象（{item!r}）")
                continue
            expr = item.get("expr")
            if not isinstance(expr, str) or not expr.strip():
                errors.append(f"{lbl}.objectives[{i}].expr 必须是非空字符串（收到 {expr!r}）")
            direction = item.get("direction")
            if direction not in ("minimize", "maximize"):
                errors.append(f"{lbl}.objectives[{i}].direction 只接受 minimize / "
                              f"maximize（收到 {direction!r}）")
            weight = item.get("weight", 1.0)
            if isinstance(weight, bool) or not isinstance(weight, (int, float)) or weight < 0:
                errors.append(f"{lbl}.objectives[{i}].weight 必须是非负数值（收到 {weight!r}）")

    constraints = src.get("constraints")
    if constraints is not None:
        if not isinstance(constraints, list):
            errors.append(f"{lbl}.constraints 必须是数组："
                          "[{expr, op, value}]")
        else:
            for i, item in enumerate(constraints):
                if not isinstance(item, dict):
                    errors.append(f"{lbl}.constraints[{i}] 必须是对象（{item!r}）")
                    continue
                expr = item.get("expr")
                if not isinstance(expr, str) or not expr.strip():
                    errors.append(f"{lbl}.constraints[{i}].expr 必须是非空字符串（收到 {expr!r}）")
                if item.get("op") not in _PLAN_CONSTRAINT_OPS:
                    errors.append(f"{lbl}.constraints[{i}].op 只接受 "
                                  f"{'、'.join(_PLAN_CONSTRAINT_OPS)}"
                                  f"（收到 {item.get('op')!r}）")
                value = item.get("value")
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    errors.append(f"{lbl}.constraints[{i}].value 必须是数值（收到 {value!r}）")

    method = src.get("method")
    if method is not None and method not in _PLAN_METHODS:
        errors.append(f"{lbl}.method 只接受 {' / '.join(_PLAN_METHODS)}（收到 {method!r}）")

    budget = src.get("budget")
    if not isinstance(budget, dict):
        errors.append(f"{lbl}.budget 必须是对象：{{max_sims, wall_clock_s}}"
                      "（验收计划要求显式预算）")
    else:
        max_sims = budget.get("max_sims")
        if isinstance(max_sims, bool) or not isinstance(max_sims, int) or max_sims < 2:
            errors.append(f"{lbl}.budget.max_sims 必须是 >=2 的整数（收到 {max_sims!r}）")
        wall = budget.get("wall_clock_s")
        if (isinstance(wall, bool) or not isinstance(wall, (int, float))
                or not 0 < wall <= _PLAN_WALL_CLOCK_MAX_S):
            errors.append(f"{lbl}.budget.wall_clock_s 必须是 0 < 值 <= "
                          f"{_PLAN_WALL_CLOCK_MAX_S} 的数值（收到 {wall!r}）")

    seed = src.get("seed")
    if seed is not None and (isinstance(seed, bool) or not isinstance(seed, int)):
        errors.append(f"{lbl}.seed 必须是整数（收到 {seed!r}）")

    wt = plan.get("wait_timeout")
    if wt is not None and (isinstance(wt, bool) or not isinstance(wt, (int, float))
                           or not 0 < wt <= _PLAN_WAIT_TIMEOUT_MAX_S):
        errors.append(f"plan.wait_timeout 必须是 0 < 值 <= {_PLAN_WAIT_TIMEOUT_MAX_S}"
                      f" 的秒数（收到 {wt!r}）")

    if errors:
        raise PlanError("plan 校验失败：" + "；".join(errors))


def plan_to_handler_args(plan: dict) -> dict:
    """plan → run_optimization_handler 的 args，并交 handler 校验器终审。

    支持两种 plan 形状（见模块头）：平铺（A 路自造）与嵌套
    （acceptance_workspace 产物，参数在 run_optimization_args 块内）——
    参数一律经 _run_opt_source 取自块内或平铺顶层，workspace 经
    _plan_workspace 统一解析（两处并存须一致）。
    终审用 backend/tools.py 的 _validate_run_optimization_args（私有函数，
    刻意直接用：它就是 agent 提交时那道门，验收计划必须过同一道门，
    两处口径才不会漂移）。
    """
    nested = isinstance(plan.get(_PLAN_NESTED_BLOCK_KEY), dict)
    src = plan.get(_PLAN_NESTED_BLOCK_KEY) if nested else plan
    workspace, ws_errors = _plan_workspace(plan, src, nested)
    if ws_errors:
        raise PlanError("plan 校验失败：" + "；".join(ws_errors))
    args = {
        "workspace": workspace.strip(),
        "library": str(src["library"]).strip(),
        "cell": str(src["cell"]).strip(),
        "view": str(src.get("view") or "schematic").strip() or "schematic",
        "parameter_space": src["parameter_space"],
        "objectives": src["objectives"],
        "constraints": list(src.get("constraints") or []),
        "method": src.get("method") or "bayes",
        "budget": {"max_sims": src["budget"]["max_sims"],
                   "wall_clock_s": src["budget"]["wall_clock_s"]},
    }
    if src.get("seed") is not None:
        args["seed"] = src["seed"]
    import config as config_mod
    import tools as tools_mod
    _spec, err = tools_mod._validate_run_optimization_args(
        args, config_mod.optimization_cfg())
    if err is not None:
        raise PlanError(f"plan 未通过 run_optimization 参数校验：{err}")
    return args


def apply_wait_timeout(plan: dict) -> float:
    """把 plan.wait_timeout 落到 tools.TIMEOUTS["run_optimization"]。

    返回实际覆盖值（秒）；plan 没带 wait_timeout 时返回 0.0 且**不动**
    后端默认（15000s）。handler 的等待上限只认这个模块级常量
    （timeout_for 不允许 cfg 覆盖 run_optimization），这是本次运行
    唯一的合法调节点。
    """
    wt = plan.get("wait_timeout")
    if wt is None:
        return 0.0
    import tools as tools_mod
    tools_mod.TIMEOUTS["run_optimization"] = float(wt)
    return float(wt)


# ---------------------------------------------------------------------------
# 配置载入（照 backend/config.py 惯例）
# ---------------------------------------------------------------------------

def load_config(ini_path: str) -> dict:
    """设 ADS_AGENT_CONFIG 后走 config.load() —— 与后端进程同一套解析。

    cfg 可能含 llm_api_key / ads_token，调用方不得打印或落盘。
    """
    if not os.path.isfile(ini_path):
        raise ConfigError(f"配置文件不存在：{ini_path}")
    os.environ["ADS_AGENT_CONFIG"] = os.path.abspath(ini_path)
    import config as config_mod
    return config_mod.load()


# ---------------------------------------------------------------------------
# 作业轮询与证据收集
# ---------------------------------------------------------------------------

def _job_file_path(job_id: str) -> str:
    import optimization_job
    return os.path.join(optimization_job.optimization_jobs_dir(None),
                        f"{job_id}.json")


def poll_until_terminal(job_id: str, deadline_mono: float):
    """轮询作业落盘直到终态，返回 (job|None, info, job_path, reached)。

    文件尚未出现 / 暂时损坏都按"未到终态"继续等；到 deadline 仍未终态
    则如实返回 reached=False（绝不把未完成说成完成）。
    """
    import optimization_job
    job_path = _job_file_path(job_id)
    job, info = None, {"corrupt": False, "recovered_from_backup": False,
                       "error": None, "path": job_path}
    while True:
        job, info = optimization_job.load_job_ex(job_path)
        if job is not None and str(getattr(job, "state", "") or "") \
                in optimization_job.TERMINAL_STATES:
            return job, info, job_path, True
        remaining = deadline_mono - time.monotonic()
        if remaining <= 0:
            return job, info, job_path, False
        time.sleep(min(POLL_INTERVAL_S, remaining))


def point_provenance(point: dict) -> dict:
    """单点的 provenance 证据：sim_records 记录 + 数据集 SHA 事后复核。"""
    import sim_records
    sim_id = point.get("simulation_id")
    out = {"simulation_id": sim_id, "found": False,
           "dataset_sha_recheck_ok": None, "netlist_sha_match": False}
    if not sim_id:
        return out
    try:
        out["record"] = dict(sim_records.get(str(sim_id)))
    except Exception as exc:  # noqa: BLE001 —— 查不到记录本身就是证据缺口
        out["error"] = f"{type(exc).__name__}: {exc}"
        return out
    out["found"] = True
    point_sha = point.get("netlist_sha")
    out["netlist_sha_match"] = bool(point_sha and point_sha == out["record"].get("netlist_sha"))
    try:
        # 读完换文件检测：当前 dataset 文件哈希仍等于记录里的 SHA 才算新鲜
        out["dataset_sha_recheck_ok"] = bool(
            sim_records.recheck_after_read(str(sim_id)))
    except Exception as exc:  # noqa: BLE001
        out["dataset_sha_recheck_ok"] = False
        out["recheck_error"] = f"{type(exc).__name__}: {exc}"
    return out


def train_table_evidence(spec: dict, points: list) -> dict:
    """训练表证据：落盘路径、总行数、本作业行数、可行点缺行清单。

    行数按 simulation_id 归属：同一 workspace+cell 的表里可能有历史作业
    的行，"本作业 N 行" 才是这次验收的真实产出。
    """
    import paths
    import opt_train_table
    workspace = str(spec.get("workspace") or "")
    cell = str(spec.get("cell") or "")
    out = {"workspace": workspace, "cell": cell, "path": None, "exists": False,
           "rows_total": 0, "rows_this_job": 0,
           "missing_feasible_point_ids": [], "error": None}
    if not workspace or not cell:
        out["error"] = "spec 缺 workspace/cell，无法定位训练表"
        return out
    # 落点口径照 opt_train_table._table_path：<sha16(workspace)>/<cell>.jsonl
    sha16 = hashlib.sha256(workspace.encode("utf-8")).hexdigest()[:16]
    out["path"] = os.path.join(paths.data_root(), "opt_points", sha16,
                               f"{cell}.jsonl")
    out["exists"] = os.path.isfile(out["path"])
    try:
        rows = opt_train_table.query_points(workspace, cell, limit=100000) or []
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"{type(exc).__name__}: {exc}"
        return out
    out["rows_total"] = len(rows)
    row_sims = {str(r.get("simulation_id") or "") for r in rows}
    job_sims = {str(p.get("simulation_id") or "") for p in points
                if p.get("simulation_id")}
    out["rows_this_job"] = sum(1 for r in rows
                               if str(r.get("simulation_id") or "") in job_sims)
    # 可行点理应全部入表：缺了就是证据缺口（失败点不入表是正常语义）
    out["missing_feasible_point_ids"] = sorted(
        str(p.get("point_id") or "") for p in points
        if p.get("feasible") and str(p.get("simulation_id") or "") not in row_sims)
    return out


def build_recheck(points: list, best_point_id) -> dict:
    """最优点新鲜复核证据：最优点之后有没有同参数的可行复核点。

    口径：参数全维数值相等（相对容差 1e-6），且该复核点在**最优点之后**
    （先差后好的重复访问不算复核），feasible 且 objective 非 None。
    策略没重复访问不构成失败，但要在证据里如实注明"缺新鲜复核"。
    """
    pts = list(points or [])
    if not best_point_id:
        return {"applicable": False, "found": False, "best_point_id": None,
                "note": "作业没有登记可行最优点，参数复核不适用"}
    best = next((p for p in pts if p.get("point_id") == best_point_id), None)
    if best is None:
        return {"applicable": False, "found": False, "best_point_id": best_point_id,
                "note": f"最优点 {best_point_id} 不在作业点列表里（异常，应报告）"}

    def _same_params(a, b) -> bool:
        if (not isinstance(a, dict) or not isinstance(b, dict)
                or not a or set(a) != set(b)):
            return False
        for k, v in a.items():
            try:
                fv, fk = float(v), float(b[k])
            except (TypeError, ValueError):
                return False
            if abs(fv - fk) > 1e-6 * max(1.0, abs(fk)):
                return False
        return True

    try:
        best_idx = pts.index(best)
    except ValueError:
        best_idx = -1
    for later in pts[best_idx + 1:]:
        if not later.get("feasible") or later.get("objective") is None:
            continue
        if _same_params(best.get("params"), later.get("params")):
            return {"applicable": True, "found": True,
                    "best_point_id": best_point_id,
                    "recheck_point_id": later.get("point_id"),
                    "recheck_simulation_id": later.get("simulation_id"),
                    "recheck_objective": later.get("objective"),
                    "note": "最优点之后存在同参数可行复核点"}
    return {"applicable": True, "found": False, "best_point_id": best_point_id,
            "note": "最优点之后没有同参数复核点（策略未重复访问该点；"
                    "不构成失败，但最优结论缺新鲜复核）"}


def _utc_now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()) + "Z"


def build_evidence(*, plan: dict, summary: dict, job, job_info: dict,
                   job_path, reached: bool, handler_s: float, poll_s: float,
                   total_s: float, poll_timeout_s: float,
                   job_label: str) -> dict:
    """把作业终态收敛成证据 dict（不做脱敏 —— 脱敏在写盘前统一做）。"""
    spec = dict(getattr(job, "spec", None) or {}) if job is not None else {}
    raw_points = list(getattr(job, "points", None) or []) \
        if job is not None else []
    progress = dict(getattr(job, "progress", None) or {}) \
        if job is not None else {}
    state = str(getattr(job, "state", "") or "") if job is not None \
        else str(summary.get("state") or "")
    partial = bool(getattr(job, "partial", False)) if job is not None \
        else bool(summary.get("partial"))
    stop_reason = getattr(job, "stop_reason", None) if job is not None \
        else summary.get("stop_reason")
    job_error = str(getattr(job, "error", None) or "") if job is not None \
        else ""
    handler_error = summary.get("error")
    spec_sha = str(getattr(job, "spec_sha256", "") or "") if job is not None \
        else str(summary.get("spec_sha256") or "")
    if not spec_sha:
        spec_sha = str(spec.get("spec_sha256") or "")

    spec_verify_ok = None
    if job is not None and spec:
        try:
            import optimization_job
            spec_verify_ok = (optimization_job.verify_spec(spec)
                              and spec_sha == spec.get("spec_sha256"))
        except Exception:  # noqa: BLE001
            spec_verify_ok = False

    points = []
    for p in raw_points:
        row = dict(p) if isinstance(p, dict) else {"value": p}
        row["provenance"] = point_provenance(row)
        points.append(row)

    best_id = progress.get("best_point_id")
    best_point = None
    best_prov = None
    if best_id:
        bp = next((p for p in points if p.get("point_id") == best_id), None)
        if bp is not None:
            best_point = {"point_id": bp.get("point_id"),
                          "params": bp.get("params"),
                          "objective": bp.get("objective"),
                          "feasible": bp.get("feasible"),
                          "simulation_id": bp.get("simulation_id")}
            best_prov = bp.get("provenance") or {}

    recheck = build_recheck(points, best_id)
    if best_prov:
        recheck["best_simulation_state"] = (best_prov.get("record") or {}).get("state")
        recheck["best_dataset_sha_recheck_ok"] = \
            best_prov.get("dataset_sha_recheck_ok")

    train_table = train_table_evidence(spec, points)

    fail_reason = None
    if job is None:
        fail_reason = (f"作业文件不可读（{job_path}）："
                       f"{job_info.get('error') or '文件不存在或损坏'}")
    elif not reached:
        fail_reason = (f"作业在 --timeout {poll_timeout_s:g}s 内未到终态"
                       f"（当前 state={state or 'unknown'}）")
    elif state != "done":
        # 语义优先：stopped/failed 等终态本身就是结论；orchestrator 把
        # failure_rate / workspace_mismatch 停止也经 handler error 通道上报，
        # 只报 handler 文案会掩盖真正的终态语义（handler 文案仍记录在
        # 证据 job.handler_error 字段里，不丢信息）。
        fail_reason = (f"终态是 {state or 'unknown'}"
                       f"（stop_reason={stop_reason}），不是 done")
    elif partial:
        fail_reason = "终态 done 但 partial=True，不能算完整成功"
    elif handler_error:
        fail_reason = f"终态 done 但 handler 报错：{handler_error}"
    elif job_error:
        fail_reason = f"终态 done 但作业落盘记录报错：{job_error}"
    elif not spec_verify_ok:
        fail_reason = "优化作业定义的冻结指纹校验失败"
    elif not best_point or best_point.get("feasible") is not True or best_point.get("objective") is None:
        fail_reason = "缺少可行且指标已验证的最优点"
    elif train_table["error"] or train_table["missing_feasible_point_ids"]:
        fail_reason = "可行点缺少训练表记录：" + (train_table["error"] or ", ".join(
            train_table["missing_feasible_point_ids"]))
    else:
        structure_sha = getattr(job, "design_fingerprint", None)
        for point in points:
            if not point.get("feasible"):
                continue
            prov = point["provenance"]
            record = prov.get("record") or {}
            if (not structure_sha or point.get("design_fingerprint") != structure_sha
                    or not prov["netlist_sha_match"] or not prov["dataset_sha_recheck_ok"]
                    or record.get("state") != "completed" or record.get("diagnostic_only")):
                fail_reason = f"可行点 {point.get('point_id')} 的仿真证据校验失败"
                break

    return {
        "schema": EVIDENCE_SCHEMA,
        "generated_at": _utc_now_iso(),
        "plan": plan,
        "requested_job_label": job_label,
        "job": {
            "job_id": str(getattr(job, "job_id", "") or "")
                      or str(summary.get("job_id") or ""),
            "state": state,
            "partial": partial,
            "stop_reason": stop_reason,
            "error": job_error or None,
            "handler_error": handler_error,
            "progress": progress,
            "n_points": len(points),
            "best_point": best_point,
            "spec_sha256": spec_sha,
            "spec_verify_ok": spec_verify_ok,
            "design_fingerprint": getattr(job, "design_fingerprint", None)
                                  if job is not None else None,
            "created_at": getattr(job, "created_at", None)
                          if job is not None else None,
            "updated_at": getattr(job, "updated_at", None)
                          if job is not None else None,
            "job_file": job_path,
            "job_file_corrupt": bool((job_info or {}).get("corrupt")),
            "recovered_from_backup":
                bool((job_info or {}).get("recovered_from_backup")),
        },
        "points": points,
        "train_table": train_table,
        "recheck": recheck,
        "wait": {
            "handler_wait_timeout": bool(summary.get("wait_timeout")),
            "handler_note": summary.get("note"),
            "plan_wait_timeout_s": plan.get("wait_timeout"),
            "poll_timeout_s": poll_timeout_s,
            "reached_terminal": reached,
        },
        "duration_s": {"handler": round(handler_s, 3),
                       "poll": round(poll_s, 3),
                       "total": round(total_s, 3)},
        "fail_reason": fail_reason,
        "acceptance_pass": fail_reason is None,
    }


def scrub_secrets(obj):
    """递归脱敏：键名命中 _SECRET_KEY_NAMES 的值一律替换为 [REDACTED]。"""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if isinstance(k, str) and k.strip().lower() in _SECRET_KEY_NAMES:
                out[k] = "[REDACTED]"
            else:
                out[k] = scrub_secrets(v)
        return out
    if isinstance(obj, list):
        return [scrub_secrets(v) for v in obj]
    return obj


def write_evidence(out_dir: str, evidence: dict) -> str:
    """证据脱敏后落盘，返回文件绝对路径。"""
    os.makedirs(out_dir, exist_ok=True)
    label = str(evidence.get("requested_job_label")
                or evidence.get("job", {}).get("job_id") or "run")
    safe = "".join(c if c.isalnum() or c in "_-" else "_" for c in label)[:40]
    safe = safe.strip("_") or "run"
    name = f"acceptance_{safe}_{int(time.time() * 1000)}.json"
    path = os.path.join(out_dir, name)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(scrub_secrets(evidence), fh, ensure_ascii=False, indent=1)
    return path


# ---------------------------------------------------------------------------
# CLI 主流程
# ---------------------------------------------------------------------------

def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="acceptance_opt",
        description="优化回路（run_optimization）实机验收驱动："
                    "不经 LLM 直调 handler，落盘证据 JSON。")
    parser.add_argument("--config", required=True,
                        help="ADS Agent 配置 ini（照 backend/config.py 语义读取）")
    parser.add_argument("--plan", required=True,
                        help="验收计划 JSON（schema 见本文件头注释）")
    parser.add_argument("--out", required=True,
                        help="证据 JSON 输出目录（不存在则创建）")
    parser.add_argument("--job-id", default="",
                        help="可选标签：仅用于证据命名与溯源（作业真 id 由后端生成）")
    parser.add_argument("--timeout", type=float, default=DEFAULT_POLL_TIMEOUT_S,
                        help=f"partial 后轮询作业落盘的上限秒数"
                             f"（默认 {DEFAULT_POLL_TIMEOUT_S:g}）")
    ns = parser.parse_args(argv)

    t_total = time.monotonic()
    try:
        plan = load_plan(ns.plan)
        validate_plan(plan)
        cfg = load_config(ns.config)
        args_dict = plan_to_handler_args(plan)
    except AcceptanceError as exc:
        print(f"[acceptance] 拒绝执行：{exc}", file=sys.stderr)
        return EXIT_FAILED
    if ns.timeout <= 0:
        print(f"[acceptance] --timeout 必须是正数（收到 {ns.timeout!r}）",
              file=sys.stderr)
        return EXIT_FAILED

    wt_applied = apply_wait_timeout(plan)
    if wt_applied:
        print(f"[acceptance] 后端等待上限本次覆盖为 {wt_applied:g}s"
              f"（plan.wait_timeout）")

    import tools as tools_mod
    label = str(ns.job_id or "")
    t0 = time.monotonic()
    try:
        summary = tools_mod.run_optimization_handler(
            cfg, args_dict, job_id=label, cancel_event=None)
    except Exception as exc:  # noqa: BLE001 —— 失败如实，不给假成功
        print(f"[acceptance] run_optimization_handler 异常："
              f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return EXIT_FAILED
    handler_s = time.monotonic() - t0

    job_id = str(summary.get("job_id") or "")
    if not job_id:
        # handler 的 {"error": ...}：作业没开，无证据可写，stderr 说清原因
        print(f"[acceptance] 作业未创建（参数被 handler 拒绝）："
              f"{summary.get('error') or summary}", file=sys.stderr)
        return EXIT_FAILED

    import optimization_job
    state = str(summary.get("state") or "")
    reached = True
    poll_s = 0.0
    job_path = _job_file_path(job_id)
    job_info = {"corrupt": False, "recovered_from_backup": False,
                "error": None, "path": job_path}
    job = None
    if summary.get("wait_timeout") or state not in optimization_job.TERMINAL_STATES:
        deadline = time.monotonic() + float(ns.timeout)
        tp = time.monotonic()
        job, job_info, job_path, reached = poll_until_terminal(job_id, deadline)
        poll_s = time.monotonic() - tp
    else:
        # handler 已等到终态：补一次落盘全量读（summary 只带尾部点）
        job, job_info = optimization_job.load_job_ex(job_path)

    evidence = build_evidence(
        plan=plan, summary=summary, job=job, job_info=job_info,
        job_path=job_path, reached=reached, handler_s=handler_s,
        poll_s=poll_s, total_s=time.monotonic() - t_total,
        poll_timeout_s=float(ns.timeout), job_label=label)
    out_path = write_evidence(ns.out, evidence)

    j = evidence["job"]
    print(f"[acceptance] 作业 job_id={j['job_id']} state={j['state']} "
          f"stop_reason={j['stop_reason']} partial={j['partial']} "
          f"points={j['n_points']}")
    tt = evidence["train_table"]
    if tt.get("path"):
        print(f"[acceptance] 训练表 {tt['path']}"
              f"（本作业 {tt['rows_this_job']}/{tt['rows_total']} 行）")
    rc = evidence["recheck"]
    print(f"[acceptance] 复核: applicable={rc.get('applicable')} "
          f"found={rc.get('found')} "
          f"dataset_sha_recheck_ok={rc.get('best_dataset_sha_recheck_ok')}")
    print(f"[acceptance] 证据已写 {out_path}")
    if evidence["acceptance_pass"]:
        print("[acceptance] 验收结果: PASS（作业完整结束，且可行点证据通过核对）")
        return EXIT_OK
    print(f"[acceptance] 验收结果: FAIL —— {evidence['fail_reason']}",
          file=sys.stderr)
    return EXIT_FAILED


if __name__ == "__main__":
    sys.exit(main())
