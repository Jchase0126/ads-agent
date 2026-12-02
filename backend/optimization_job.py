"""结构化优化作业（backend/optimization_job.py）。

优化回路第一波的作业数据模型 + JSON 落盘（模式抄 design_job.py，契约
《docs/specs/优化回路接口契约.md》§1.2/§2/§3）：

* 状态机显式化：planned → running → done|stopped|failed|cancelled|timed_out，
  非法流转抛 IllegalTransition，绝不悄悄把 failed 改成 done；
* spec 冻结：提交后 objectives/constraints/parameter_space 不可变（改 = 新作业）。
  spec_sha256 = sha256(json.dumps(spec, sort_keys=True))，任何事后改动都能被
  verify_spec() 发现；
* partial=True 时**绝不报完整成功**（与既有取消口径一致）；
* 每点一行：契约要求 {point_id, params, objective, metrics, state,
  simulation_id, error, out_of_envelope}；本模块额外附 feasible / failure_kind /
  design_fingerprint / ts 三个补充键（训练表 payload 与指纹核对都要用）。

本模块只用标准库，不 import tools / ADS 相关模块 —— 数据模型必须可以在
任何进程里安全加载。
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import re
import secrets
import threading
import time
import uuid
from datetime import datetime

import paths

# ---------------------------------------------------------------------------
# 状态机
# ---------------------------------------------------------------------------

STATE_PLANNED = "planned"
STATE_RUNNING = "running"
STATE_DONE = "done"
STATE_STOPPED = "stopped"
STATE_FAILED = "failed"
STATE_CANCELLED = "cancelled"
STATE_TIMED_OUT = "timed_out"

#: 终态集合。进入终态后不允许再流转（v1 不做断点续跑）。
TERMINAL_STATES = (STATE_DONE, STATE_STOPPED, STATE_FAILED,
                   STATE_CANCELLED, STATE_TIMED_OUT)

#: 合法流转表。契约 §3：planned → running → 终态。
_ALLOWED_TRANSITIONS = {
    STATE_PLANNED: {STATE_RUNNING},
    STATE_RUNNING: set(TERMINAL_STATES),
}

# stop_reason 词表（契约 §1.2；"..." 允许补充，workspace_mismatch 是安全停止）
STOP_BUDGET_SIMS = "budget_sims"        # 仿真次数预算用完 → done
STOP_BUDGET_WALL = "budget_wall"        # 墙钟预算用完 → timed_out
STOP_CONVERGED = "converged"            # 连续 stale_batches 批无改进 → done
STOP_DESIGN_CHANGED = "design_changed"  # 设计指纹变化 → stopped
STOP_USER_CANCEL = "user_cancel"        # 用户取消 → cancelled
STOP_FAILURE_RATE = "failure_rate"      # 单批失败率 > 0.5 → stopped
STOP_WORKSPACE_MISMATCH = "workspace_mismatch"  # 指纹带回的工作区与 spec 不符 → stopped
STOP_DESIGN_BUSY = "design_busy"  # 同一设计已有优化作业 → stopped
STOP_PLAN_EXHAUSTED = "plan_exhausted"  # sweep/LHS 计划点全部跑完 → done
# 后端在作业执行中退出/重启：启动恢复把盘上残留的 running 作业标成 stopped
# （v1 不做断点续跑，已完成点保留）。
STOP_INTERRUPTED_BY_RESTART = "interrupted_by_restart"

#: stop_reason 全量词表（契约 §1.2 列举项 + "..." 允许的补充项）。
STOP_REASONS = (
    STOP_BUDGET_SIMS, STOP_BUDGET_WALL, STOP_CONVERGED, STOP_DESIGN_CHANGED,
    STOP_USER_CANCEL, STOP_FAILURE_RATE, STOP_WORKSPACE_MISMATCH,
    STOP_PLAN_EXHAUSTED, STOP_DESIGN_BUSY, STOP_INTERRUPTED_BY_RESTART,
)

#: 墙钟预算硬上限（秒），契约 §2。编排器侧同值常量从本模块取。
MAX_WALL_CLOCK_S = 14400

#: spec 形状校验用的合法值域（契约 §2）。
_ALLOWED_DIRECTIONS = ("minimize", "maximize")
_ALLOWED_METHODS = ("sweep", "random", "bayes")
_ALLOWED_OPS = (">=", "<=", ">", "<", "==")

#: objectives / constraints 条目上，除基础字段（目标 expr/direction/weight、
#: 约束 expr/op/value）之外允许携带的"指标提示"键（2026-11-29 地基修复 A1）。
#: 入口（tools.py handler）按这份清单透传并校验，出现清单外的键一律报错而
#: 不是静默丢弃 —— band/kind 被丢掉时"带内指标"会悄悄变成"全扫频均值"。
#: opt_orchestrator._METRIC_HINT_KEYS 是它的别名（同一元组对象）。
METRIC_HINT_KEYS = ("kind", "band", "at", "at_hz", "at_unit",
                    "target", "unit", "comparator", "threshold")

#: 指标类型词表（镜像 design_metrics.KINDS；tests/test_optimization_job.py
#: 对拍防漂移）。kind 提示键只接受这些值。
METRIC_KINDS = ("min_in_band", "max_in_band", "mean_in_band",
                "flatness_in_band", "bandwidth_above", "value_at")

#: band 提示键在冻结 spec 里的唯一形状：入口处已用 design_job.normalize_band
#: 规范成 Hz，evaluate 只认这一种。
_BAND_KEYS = frozenset(("start_hz", "stop_hz"))

#: E 系列吸附可选系列（先 E12，恶化才退 E24，见 opt_orchestrator._snap_verify_best）。
SNAP_SERIES = ("E12", "E24")


class IllegalTransition(Exception):
    """非法状态流转 —— 调用方必须修代码，而不是吞掉这个异常。"""


def utc_now() -> str:
    """ISO8601 本地时间（秒级），与 design_job.utc_now 同口径。"""
    return datetime.now().replace(microsecond=0).isoformat()


def new_job_id() -> str:
    """opt_<uuid4 hex 前 12 位>（契约 §1.2）。"""
    return "opt_" + uuid.uuid4().hex[:12]


def new_seed() -> int:
    """未给 seed 时用的随机种子：[1, 2^31-2] 内的整数（非常量、非零）。

    以前缺省按 0 走：同一份 spec 的轨迹完全确定，盘上多个作业的点逐一
    相同，训练表里大量是重复仿真（2026-11-29 地基修复 A4）。种子由入口
    生成后写进冻结 spec（spec.seed），事后仍可按它复现轨迹。取值范围
    同时兼容 random.Random 与 numpy.random.RandomState 的种子口径。
    """
    return 1 + secrets.randbelow(2 ** 31 - 2)


# ---------------------------------------------------------------------------
# spec 冻结与校验（契约 §2）
# ---------------------------------------------------------------------------

#: 参与 spec 哈希时必须剔除的时间戳/哈希键本身（先算哈希再盖这两个字段）。
_SPEC_META_KEYS = ("frozen_at", "spec_sha256")


def spec_sha256(spec: dict) -> str:
    """契约 §1.2 的冻结哈希：sha256(json.dumps(spec, sort_keys=True))。

    frozen_at / spec_sha256 两个键不参与哈希（否则自引用），其余键全量参与。
    """
    payload = {k: v for k, v in (spec or {}).items() if k not in _SPEC_META_KEYS}
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()


def freeze_spec(spec: dict) -> dict:
    """冻结提交定义：算哈希 + 盖时间戳，返回**新** dict（不改入参）。

    提交后 objectives/constraints/parameter_space 不可变 —— 校验靠
    verify_spec()：哈希对不上说明 spec 被人改过，宁可拒绝也不带病运行。
    """
    out = copy.deepcopy(dict(spec or {}))
    for key in _SPEC_META_KEYS:
        out.pop(key, None)
    out["frozen_at"] = utc_now()
    out["spec_sha256"] = spec_sha256(out)
    return out


def objective_weight(value) -> float:
    """校验并转换提交到优化评分器的目标权重。"""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            weight = float(value)
        except OverflowError:
            pass
        else:
            if math.isfinite(weight) and weight >= 0:
                return weight
    raise ValueError("objective.weight 必须是有限的非负数值")


def _is_number(value) -> bool:
    """有限纯数值（bool 不算数；NaN/Inf 进不了 JSON，也进不了 spec）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(float(value))


def _validate_metric_entry(role: str, index: int, entry: dict,
                           base_keys: tuple) -> None:
    """objective/constraint 条目的提示键校验（契约 §2 提交校验）。

    条目只认 base_keys + METRIC_HINT_KEYS，出现别的键直接拒绝并列出允许
    的键（静默丢弃会让带内指标悄悄退化成全扫频均值）。band 必须是入口处
    规范好的 {start_hz, stop_hz}（Hz，0 < start < stop）。
    """
    label = f"{role}s[{index}]"
    allowed = sorted(set(base_keys) | set(METRIC_HINT_KEYS))
    unknown = sorted(set(entry) - set(allowed))
    if unknown:
        raise ValueError(f"{label} 含不认识的键 {unknown}（允许的键：{allowed}）")
    kind = entry.get("kind")
    if kind is not None and kind not in METRIC_KINDS:
        raise ValueError(f"{label}.kind 只能是 {METRIC_KINDS}，得到 {kind!r}")
    band = entry.get("band")
    if band is not None:
        ok_shape = (isinstance(band, dict) and set(band) == set(_BAND_KEYS)
                    and _is_number(band.get("start_hz"))
                    and _is_number(band.get("stop_hz")))
        if ok_shape:
            ok_shape = 0.0 < float(band["start_hz"]) < float(band["stop_hz"])
        if not ok_shape:
            raise ValueError(
                f"{label}.band 必须是规范化形状 {{start_hz, stop_hz}}"
                "（Hz，均为正且 start_hz < stop_hz；入口处用 "
                "design_job.normalize_band 规范），得到 "
                f"{band!r}")
    for key in ("at", "at_hz", "target", "threshold"):
        value = entry.get(key)
        if value is not None and not _is_number(value):
            raise ValueError(f"{label}.{key} 必须是有限数值（得到 {value!r}）")
    for key in ("at_unit", "unit", "comparator"):
        value = entry.get(key)
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise ValueError(f"{label}.{key} 必须是非空字符串（得到 {value!r}）")


def _validate_spec(spec: dict) -> None:
    """spec 形状校验（契约 §2 提交校验）：不合法抛 ValueError。

    只做结构性检查（区间/枚举/上限），不做语义审查——表达式能否算出
    指标，交给执行步的 design_metrics.evaluate 如实报 blocked。
    """
    if not isinstance(spec, dict):
        raise ValueError("spec 必须是 dict")
    for key in ("workspace", "library", "cell"):
        if not str(spec.get(key) or "").strip():
            raise ValueError(f"spec.{key} 不能为空")
    space = spec.get("parameter_space")
    if not isinstance(space, dict) or not space:
        raise ValueError("parameter_space 必须是非空 dict")
    for name, p in space.items():
        if not isinstance(p, dict):
            raise ValueError(f"parameter_space[{name}] 必须是 dict")
        lo, hi = p.get("min"), p.get("max")
        if not isinstance(lo, (int, float)) or not isinstance(hi, (int, float)) \
                or isinstance(lo, bool) or isinstance(hi, bool):
            raise ValueError(f"parameter_space[{name}].min/max 必须是数值")
        if hi <= lo:
            raise ValueError(f"parameter_space[{name}] 要求 max > min")
        if p.get("log") and lo <= 0:
            raise ValueError(f"parameter_space[{name}] 是 log 维，区间必须为正")
    objectives = spec.get("objectives")
    if not isinstance(objectives, list) or not objectives:
        raise ValueError("objectives 必须是非空列表")
    for i, obj in enumerate(objectives):
        if not isinstance(obj, dict) or not str(obj.get("expr") or "").strip():
            raise ValueError("objective.expr 不能为空")
        if obj.get("direction") not in _ALLOWED_DIRECTIONS:
            raise ValueError(
                f"objective.direction 只能是 {_ALLOWED_DIRECTIONS}，"
                f"得到 {obj.get('direction')!r}")
        objective_weight(obj.get("weight", 1.0))
        _validate_metric_entry("objective", i, obj,
                               ("expr", "direction", "weight"))
    constraints = spec.get("constraints") or []
    if not isinstance(constraints, list):
        raise ValueError("constraints 必须是列表")
    for j, cons in enumerate(constraints):
        if not isinstance(cons, dict) or not str(cons.get("expr") or "").strip():
            raise ValueError("constraint.expr 不能为空")
        if cons.get("op") not in _ALLOWED_OPS:
            raise ValueError(
                f"constraint.op 只能是 {_ALLOWED_OPS}，得到 {cons.get('op')!r}")
        if not isinstance(cons.get("value"), (int, float)) \
                or isinstance(cons.get("value"), bool):
            raise ValueError("constraint.value 必须是数值")
        _validate_metric_entry("constraint", j, cons, ("expr", "op", "value"))
    method = spec.get("method", "bayes")
    if method not in _ALLOWED_METHODS:
        raise ValueError(f"method 只能是 {_ALLOWED_METHODS}，得到 {method!r}")
    budget = spec.get("budget")
    if budget is None:
        budget = {}
    if not isinstance(budget, dict):
        raise ValueError("budget 必须是字典")
    max_sims = budget.get("max_sims")
    if max_sims is not None and (not isinstance(max_sims, int)
                                 or isinstance(max_sims, bool) or max_sims < 1):
        raise ValueError("budget.max_sims 必须是正整数")
    wall = budget.get("wall_clock_s")
    if wall is not None and (not isinstance(wall, (int, float))
                             or isinstance(wall, bool)
                             or not 0 < wall <= MAX_WALL_CLOCK_S):
        raise ValueError(
            f"budget.wall_clock_s 必须在 (0, {MAX_WALL_CLOCK_S}] 秒内")
    # ---- 2026-11-29 地基修复：seed / 吸附开关也进形状校验 -----------------
    seed = spec.get("seed")
    if seed is not None and (isinstance(seed, bool)
                             or not isinstance(seed, int)):
        raise ValueError(f"seed 必须是整数，得到 {seed!r}")
    snap_on = spec.get("snap_standard_values")
    if snap_on is not None and not isinstance(snap_on, bool):
        raise ValueError(
            f"snap_standard_values 必须是布尔值，得到 {snap_on!r}")
    series = spec.get("snap_series")
    if series is not None and series not in SNAP_SERIES:
        raise ValueError(
            f"snap_series 只能是 {SNAP_SERIES}，得到 {series!r}")


def verify_spec(spec: dict) -> bool:
    """spec 双重校验：形状合法（否则 ValueError）+ 冻结哈希一致。

    没有哈希的一律视为未冻结 → False；哈希对不上（spec 被人改过）→
    False；两者都过 → True。宁可拒绝也不带病运行。
    """
    _validate_spec(spec)
    if not isinstance(spec, dict) or not spec.get("spec_sha256"):
        return False
    return spec_sha256(spec) == spec["spec_sha256"]


# ---------------------------------------------------------------------------
# 落盘（data_root()/optimization_jobs/<job_id>.json；模式抄 design_job.py）
# ---------------------------------------------------------------------------

_JOB_ID_BAD_CHARS = re.compile(r"[^A-Za-z0-9_-]+")

#: 落盘全局锁：job 文件很小，一把锁足够，换来"读-改-写"不撕裂。
_IO_LOCK = threading.Lock()


def optimization_jobs_dir(root: str | None = None) -> str:
    """作业 JSON 的存放目录：data_root()/optimization_jobs/。"""
    return os.path.join(root or paths.data_root(), "optimization_jobs")


def _job_path(root: str | None, job_id: str) -> str:
    """job_id 白名单清洗（[A-Za-z0-9_-]），防路径注入，模式同 design_job。"""
    safe = _JOB_ID_BAD_CHARS.sub("_", str(job_id or "")) or "unnamed"
    return os.path.join(optimization_jobs_dir(root), safe + ".json")


def _atomic_write_json(path: str, data: dict, *,
                       bak: bool = True, compact: bool = False) -> None:
    """原子写：tmp + fsync + os.replace；替换前旧文件留 .bak。

    PermissionError（Windows 上文件刚被读进程握着很常见）按 design_job 的
    口径重试 10 次，每次多等 10ms。

    2026-11-27 F3 落盘降频：bak=False 跳过 .bak 轮换（中间保存不翻倍磁盘写），
    compact=True 用紧凑分隔符（无 indent，json.load 读回无差别）；
    默认 bak=True/compact=False，行为与旧版完全一致。
    """
    tmp = path + ".tmp"
    bak_path = path + ".bak"
    last_exc: Exception | None = None
    for attempt in range(10):
        try:
            if bak and os.path.exists(path):
                try:
                    os.replace(path, bak_path)  # 旧文件留 .bak，供损坏时恢复
                except OSError:
                    pass  # 留不下备份不阻塞主写入（主文件还在）
            with open(tmp, "w", encoding="utf-8") as stream:
                if compact:
                    json.dump(data, stream, ensure_ascii=False,
                              separators=(",", ":"))
                else:
                    json.dump(data, stream, ensure_ascii=False, indent=1)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, path)
            return
        except PermissionError as exc:
            last_exc = exc
            time.sleep(0.01 * (attempt + 1))
    raise last_exc  # type: ignore[misc]


def save_job(root: str | None, job: "OptimizationJob", *,
             bak: bool = True, compact: bool = False) -> None:
    """作业落盘。root=None 时落 data_root()/optimization_jobs/。

    2026-11-27 F3：bak/compact 透传 _atomic_write_json（中间保存可降频）。
    """
    os.makedirs(optimization_jobs_dir(root), exist_ok=True)
    with _IO_LOCK:
        _atomic_write_json(_job_path(root, job.job_id), job.to_dict(),
                           bak=bak, compact=compact)


def load_job(root: str | None = None, job_id: str | None = None) \
        -> "OptimizationJob | None":
    """按 job_id 读作业；主文件损坏自动回退 .bak（见 load_job_ex）。

    root 缺省落 data_root()/optimization_jobs/；也容忍单参数调用
    load_job(job_id)（root=None 自动前移）。
    """
    if job_id is None:      # load_job(job_id) 单参形式
        root, job_id = None, root
    job, _info = load_job_ex(_job_path(root, job_id))
    return job


def list_job_ids(root: str | None = None) -> list[str]:
    """作业目录下全部 job_id（只认 <job_id>.json，按文件名排序）。"""
    directory = optimization_jobs_dir(root)
    if not os.path.isdir(directory):
        return []
    return sorted(name[:-5] for name in os.listdir(directory)
                  if name.endswith(".json"))


def recover_interrupted_jobs(root: str | None = None) -> list[str]:
    """后端启动恢复：把上次中断在 running 的优化作业标为 stopped。

    优化作业跑在后端进程的线程里，v1 不做断点续跑 —— 后端在作业执行中
    退出/重启后，盘上的作业文件会永远停在 running（界面一直显示"运行中"）。
    没有证据表明它跑完了，所以不宣称完成、也**绝不自动续跑**：标成
    stopped（stop_reason=interrupted_by_restart，partial=True），已完成的
    点原样保留，由用户决定是否重新提交。planned（start_job 落盘后线程
    还没起跑就退出）同样不会自己醒来，一并处理。

    主文件损坏时 load_job_ex 回退 .bak 恢复出的作业照常标记，但保存时
    不再轮换 .bak（保住那份完好的备份）。返回被处理的 job_id 列表。
    """
    recovered: list[str] = []
    directory = optimization_jobs_dir(root)
    if not os.path.isdir(directory):
        return recovered
    for name in sorted(os.listdir(directory)):
        if not name.endswith(".json"):
            continue
        path = os.path.join(directory, name)
        job, info = load_job_ex(path)
        if job is None or job.state not in (STATE_RUNNING, STATE_PLANNED):
            continue
        if job.state == STATE_PLANNED:
            # 状态机没有 planned→stopped 的边：先按正常起跑流转到 running
            # （它确实被提交过），再安全停止。
            job.mark_running()
        job.mark_stopped(STOP_INTERRUPTED_BY_RESTART)
        job.error = ("上次运行中断：后端在优化作业执行中退出或重启，作业不会自行"
                     "续跑；已完成的点已保留，未跑完的预算不计入结论，"
                     "请重新提交作业")
        with _IO_LOCK:
            _atomic_write_json(path, job.to_dict(),
                               bak=not info.get("recovered_from_backup"))
        recovered.append(job.job_id)
    return recovered


def load_job_ex(path: str) -> tuple["OptimizationJob | None", dict]:
    """读单个作业文件，返回 (job|None, info)。

    info = {"corrupt": 主文件是否损坏, "recovered_from_backup": 是否用了 .bak,
    "error": 首个错误摘要}。文件不存在返回 (None, info) 且不算 corrupt。
    """
    info = {"corrupt": False, "recovered_from_backup": False,
            "error": None, "path": path}
    candidates = [path]
    if os.path.exists(path + ".bak"):
        candidates.append(path + ".bak")
    for candidate in candidates:
        try:
            with open(candidate, encoding="utf-8") as stream:
                data = json.load(stream)
            job = OptimizationJob.from_dict(data)
            if candidate != path:
                info["recovered_from_backup"] = True
            return job, info
        except FileNotFoundError:
            continue
        except (json.JSONDecodeError, UnicodeDecodeError, OSError,
                ValueError, TypeError, KeyError) as exc:
            info["corrupt"] = True
            info["error"] = f"{type(exc).__name__}: {exc}"
            continue
    return None, info


# ---------------------------------------------------------------------------
# OptimizationJob（纯数据 + to_dict/from_dict/save/load，契约 §1.2）
# ---------------------------------------------------------------------------

#: progress 的标准键（契约 §1.2）。允许附加键，但缺省时必须先补全这几个。
DEFAULT_PROGRESS = {
    "sims_done": 0,        # 已完成（成败都算）的仿真点数
    "sims_requested": 0,   # 已开始执行的仿真点数（含进行中）
    "best_objective": None,  # 目前最优目标分数（分数越小越好，见编排器口径）
    "best_point_id": None,
    "batches": 0,          # 已完成的策略批数
    # 2026-11-29 地基修复 A4/A3 的两个如实计数（旧作业文件缺键读为 0）：
    "points_reused": 0,    # 与已评估点完全同参、直接复用结果的点数（不占仿真预算）
    "snap_verify_sims": 0,  # E 系列吸附验证补跑的仿真次数（预算之外的额外仿真）
}


class OptimizationJob:
    """一个优化作业：冻结 spec + 进度 + 每点一行 + 状态机。"""

    def __init__(self, spec: dict | None = None, job_id: str | None = None):
        self.job_id = job_id or new_job_id()
        self.state = STATE_PLANNED
        self.partial = False        # True 时绝不报完整成功（契约 §3）
        self.spec: dict = copy.deepcopy(dict(spec or {}))
        self.progress: dict = dict(DEFAULT_PROGRESS)
        self.points: list[dict] = []
        self.stop_reason: str | None = None
        self.error: str | None = None
        # R5：done 的停止详情通道（如 "连续 3 批无改进"）。语义与 error 分离：
        # error 只装真异常/中断详情；成功收尾的停止理由走这里，验收闸门
        # （见 error 即判失败）才不会把 converged 的成功作业误判成失败。
        self.stop_detail: str = ""
        # 基线网表指纹（首点执行时登记；之后每点核对，不一致 → design_changed）
        self.design_fingerprint: str | None = None
        # 2026-11-27 F5：E 系列吸附记录（标准值开关开启且达标后才有内容）。
        # None = 未启用/未触发；dict = 吸附详情（params/verify/kept 等），
        # 结构见 opt_orchestrator._snap_verify_best 的返回值。
        self.snap: dict | None = None
        self.created_at = utc_now()
        self.updated_at = self.created_at

    # -- 状态机 ------------------------------------------------------------

    def transition(self, new_state: str, reason: str | None = None) -> None:
        """流转到 new_state；非法流转抛 IllegalTransition。

        同状态重复调用不抛（终态内补记 stop_reason 的合法场景，如
        converged / budget_sims 收尾后再改写理由），只更新理由不迁移。
        """
        allowed = _ALLOWED_TRANSITIONS.get(self.state, set())
        if new_state not in allowed:
            if new_state == self.state:
                if reason:
                    self.stop_reason = reason
                    self.touch()
                return
            raise IllegalTransition(
                f"作业 {self.job_id} 不允许从 {self.state} 流转到 {new_state}"
                f"（合法目标：{sorted(allowed) or '无（已是终态）'}）")
        self.state = new_state
        if reason:
            self.stop_reason = reason
        self.touch()

    def is_finished(self) -> bool:
        return self.state in TERMINAL_STATES

    # -- 终态便捷方法（都走 transition，非法时抛异常而不是静默忽略）----------

    def mark_running(self) -> None:
        self.transition(STATE_RUNNING)
        self.partial = False

    def mark_done(self, stop_reason: str, stop_detail: str = "") -> None:
        """正常收尾（budget_sims / converged / plan_exhausted 等）。

        stop_detail 是给人看的停止理由详情，落独立字段（R5），不进 error；
        状态机校验语义不变（仍走 transition）。
        """
        self.transition(STATE_DONE, stop_reason)
        self.stop_detail = str(stop_detail or "")

    def mark_stopped(self, stop_reason: str) -> None:
        """安全停止（design_changed / failure_rate / workspace_mismatch）。"""
        self.transition(STATE_STOPPED, stop_reason)
        self.partial = True   # 没跑完 → 绝不报完整成功

    def mark_cancelled(self) -> None:
        self.transition(STATE_CANCELLED, STOP_USER_CANCEL)
        self.partial = True

    def mark_timed_out(self) -> None:
        self.transition(STATE_TIMED_OUT, STOP_BUDGET_WALL)
        self.partial = True

    def mark_failed(self, error: str) -> None:
        self.transition(STATE_FAILED)
        self.error = str(error or "")
        self.partial = True

    # -- 数据维护 ----------------------------------------------------------

    def touch(self) -> None:
        self.updated_at = utc_now()

    def add_point(self, row: dict) -> str:
        """追加一个优化点（每点一行）；缺 point_id 与契约缺省键时补全并返回。

        契约 §1.2 点行键：{point_id, params, objective, metrics, state,
        simulation_id, error, out_of_envelope}——缺省统一补 None/{}，
        调用方（编排器）随后覆盖真实值。
        """
        point_id = str(row.get("point_id") or uuid.uuid4().hex[:12])
        row["point_id"] = point_id
        for key, default in (("params", None), ("objective", None),
                             ("metrics", {}), ("state", "failed"),
                             ("simulation_id", None), ("error", None),
                             ("out_of_envelope", False)):
            if key not in row:
                row[key] = default
        self.points.append(row)
        self.touch()
        return point_id

    def note_best(self, point_id: str, score: float) -> bool:
        """登记目标分数，若刷新最优则更新 progress 并返回 True。

        分数口径见 opt_orchestrator：minimize 方向直接取值、maximize 方向取
        负 —— **分数越小越好**，比较逻辑全模块统一。
        """
        best = self.progress.get("best_objective")
        if best is None or float(score) < float(best):
            self.progress["best_objective"] = float(score)
            self.progress["best_point_id"] = point_id
            self.touch()
            return True
        return False

    # -- 序列化 ------------------------------------------------------------

    def to_dict(self) -> dict:
        return {
            "job_id": self.job_id,
            "state": self.state,
            "partial": bool(self.partial),
            "spec": copy.deepcopy(self.spec),
            "progress": copy.deepcopy(self.progress),
            "points": copy.deepcopy(self.points),
            "stop_reason": self.stop_reason,
            "error": self.error,
            "stop_detail": self.stop_detail,
            "design_fingerprint": self.design_fingerprint,
            "snap": copy.deepcopy(self.snap),  # 2026-11-27 F5：吸附记录
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "OptimizationJob":
        """从 dict 还原。缺键按初始值补全（向后兼容旧文件），多键保留忽略。"""
        if not isinstance(data, dict):
            raise ValueError("作业数据必须是 dict")
        job = cls(spec=data.get("spec") or {},
                  job_id=str(data.get("job_id") or "") or None)
        job.state = str(data.get("state") or STATE_PLANNED)
        _valid = {STATE_PLANNED, STATE_RUNNING} | set(TERMINAL_STATES)
        if job.state not in _valid:
            raise ValueError(f"未知作业状态 {job.state!r}")
        job.partial = bool(data.get("partial", False))
        progress = dict(DEFAULT_PROGRESS)
        progress.update(data.get("progress") or {})
        job.progress = progress
        job.points = [dict(p) for p in (data.get("points") or [])]
        job.stop_reason = data.get("stop_reason")
        job.error = data.get("error")
        # 向后兼容：旧作业文件没有 stop_detail 键 → 读为 ""。
        job.stop_detail = str(data.get("stop_detail") or "")
        job.design_fingerprint = data.get("design_fingerprint")
        # 2026-11-27 F5：旧文件没有 snap 键 → 读为 None（向后兼容）。
        snap = data.get("snap")
        job.snap = dict(snap) if isinstance(snap, dict) else None
        job.created_at = str(data.get("created_at") or job.created_at)
        job.updated_at = str(data.get("updated_at") or job.updated_at)
        return job

    # -- 落盘便捷方法 --------------------------------------------------------

    def save(self, root: str | None = None, *,
             bak: bool = True, compact: bool = False) -> None:
        # 2026-11-27 F3：透传 bak/compact，编排器中间保存用它降频。
        save_job(root, self, bak=bak, compact=compact)

    @classmethod
    def load(cls, root: str | None = None, job_id: str | None = None) \
            -> "OptimizationJob | None":
        return load_job(root, job_id)

    def __repr__(self) -> str:  # 调试用：一行看清作业
        return (f"<OptimizationJob {self.job_id} state={self.state} "
                f"partial={self.partial} done={self.progress.get('sims_done')} "
                f"stop={self.stop_reason}>")
