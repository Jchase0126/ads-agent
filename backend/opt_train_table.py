"""优化回路训练点表（2026-11-11 优化回路第一波，Agent B）。

契约：docs/specs/优化回路接口契约.md §1.1（签名冻结，改动须经 lead）。

职责
----
把编排器（backend/opt_orchestrator.py，Agent A）每一步"改参→仿真→读数→评估"
得到的点存成带 provenance 的 JSONL 训练行，供策略步（method 选点 / GP 历史
矩阵）复用：

* **provenance 门禁**：append_point 先用 backend/sim_records.py 的公开读取
  函数 ``get(simulation_id)`` 调出可信执行记录，只有 ``state == "completed"``
  且 ``diagnostic_only`` 非真才入库。``complete()`` 只在 dataset_ok、
  process_exit==0、controller_trace_ok 三账同时过时才写 "completed"（否则
  completed_with_issues + diagnostic_only=True），所以这道门禁等价于契约
  §0.3 的"三账不全过的点不进训练表"。仿真失败（feasible=False）的点也要
  入库供策略层避让，但**同样**必须有这样一份"执行本身可信"的记录作凭证：
  入库还要核对工作区、设计标识、实际仿真的含值网表指纹和数据集 SHA。
  结构指纹由编排器维护。

* **落盘**：``data_root()/opt_points/<sha16(workspace)>/<cell>.jsonl``。
  目录名不直接用 workspace 原文（路径含中文/空格/盘符，做目录名不可靠），
  用其 sha256 前 16 位（与 backend/device_library.py 的摘要截断口径一致）；
  行内保留 workspace 原文与 design_fingerprint，query_points 按原文过滤。

* **原子追加**：整文件读出 → 追加一行 → 写同目录临时文件 → ``os.replace``
  覆盖回去。进程在任意一步被杀，磁盘上要么是旧文件要么是完整新文件，
  绝无半行 JSON。v1 单进程内并发用模块级 ``threading.Lock`` 串行化
  （不跨进程；跨进程文件锁留给后续波次）。

分工边界（契约 §1.3 单位与编码纪律，重要）
------------------------------------------
参数以原单位的自然值与 log 标志入表、入历史矩阵。编排器在构造 GP 输入时
负责转换为策略空间坐标。
"""

from __future__ import annotations

import datetime
import hashlib
import json
import math
import os
import tempfile
import threading
import uuid

import paths
import sim_records


class TrainTableError(ValueError):
    """训练点表读写失败 / provenance 门禁拒绝。调用方不得降级放行。"""


#: 追加与查询共用的进程内锁（v1 只保证单进程内并发安全，不跨进程）。
_LOCK = threading.Lock()


def _now() -> str:
    return datetime.datetime.now().replace(microsecond=0).isoformat()


def _sha16(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _table_path(workspace: str, cell: str) -> str:
    """一张训练表在数据根下的落点：<sha16(workspace)>/<cell>.jsonl。"""
    root = os.path.join(paths.data_root(create=True), "opt_points",
                        _sha16(workspace))
    os.makedirs(root, exist_ok=True)
    return os.path.join(root, cell + ".jsonl")


def _finite(value) -> float | None:
    """合法的纯数值（bool 不算数；NaN/Inf 进不了 JSON，也进不了表）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _require_text(payload: dict, key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value.strip():
        raise TrainTableError(f"缺少必填字段 {key}（须为非空字符串）")
    return value


# ---------------------------------------------------------------------------
# 入表
# ---------------------------------------------------------------------------

def append_point(payload: dict) -> str:
    """把一个优化点写入训练表，返回 point_id（uuid4 hex 前 12 位）。

    payload 键（契约 §1.1）::

        simulation_id: str 必填 —— 已落盘的可信仿真执行记录 id
        workspace/library/cell: str 必填；view: str 默认 "schematic"
        design_fingerprint: str 必填，排除 VAR 值的结构指纹
        netlist_sha: str 必填，实际仿真的含值网表指纹
        params: {name: {"value": float, "unit": str|None, "log": bool}}
        metrics: {name: float}；objective: float|None
        feasible: bool 默认 True；仿真失败点记 False 且必须带 failure_kind
        failure_kind: str|None；ts: iso8601 字符串（缺省取当前时刻）

    门禁：调 sim_records.get(simulation_id) 读取执行记录，
    state != "completed" 或 diagnostic_only 为真 → 抛 TrainTableError，
    绝不入库。查不到记录 / id 格式非法同样抛 TrainTableError
    （来源只能来自后端真实执行记录，不接受调用方自填）。
    """
    if not isinstance(payload, dict):
        raise TrainTableError("append_point 的 payload 必须是 dict")
    simulation_id = payload.get("simulation_id")
    if not isinstance(simulation_id, str) or not simulation_id.strip():
        raise TrainTableError("缺少 simulation_id（必填）")

    # ---- provenance 门禁：只认 sim_records 的真实执行记录 ----
    try:
        record = sim_records.get(simulation_id)
    except sim_records.SimulationRecordError as exc:
        raise TrainTableError(
            f"simulation_id {simulation_id} 没有可信执行记录，拒绝入库：{exc}"
        ) from exc
    state = record.get("state")
    if state != "completed" or record.get("diagnostic_only"):
        raise TrainTableError(
            f"simulation_id {simulation_id} 的执行记录 state={state!r}"
            f"（diagnostic_only={record.get('diagnostic_only')}），"
            "provenance 未全过，不进训练表")

    workspace = _require_text(payload, "workspace")
    library = _require_text(payload, "library")
    cell = _require_text(payload, "cell")
    fingerprint = _require_text(payload, "design_fingerprint")
    netlist_sha = _require_text(payload, "netlist_sha")
    view = payload.get("view") or "schematic"
    if not isinstance(view, str) or not view.strip():
        raise TrainTableError("view 须为非空字符串")

    record_workspace = record.get("workspace")
    if (not isinstance(record_workspace, str) or not record_workspace
            or os.path.normcase(os.path.normpath(record_workspace))
            != os.path.normcase(os.path.normpath(workspace))):
        raise TrainTableError(f"仿真记录 {simulation_id} 的 workspace 与训练点不一致")
    identity = {"library": library, "cell": cell, "view": view,
                "netlist_sha": netlist_sha}
    for key, value in identity.items():
        if record.get(key) != value:
            raise TrainTableError(f"仿真记录 {simulation_id} 的 {key} 与训练点不一致")

    params = _check_params(payload.get("params"))
    metrics = _check_metrics(payload.get("metrics"))
    objective = payload.get("objective")
    if objective is not None:
        objective = _finite(objective)
        if objective is None:
            raise TrainTableError("objective 须为有限数值或 None")

    feasible = payload.get("feasible", True)
    if not isinstance(feasible, bool):
        raise TrainTableError("feasible 须为 bool")
    failure_kind = payload.get("failure_kind")
    if feasible is False:
        if not isinstance(failure_kind, str) or not failure_kind.strip():
            raise TrainTableError(
                "feasible=False 的失败点必须带 failure_kind"
                "（策略层避让要按它分组）")
    elif failure_kind is not None and not isinstance(failure_kind, str):
        raise TrainTableError("failure_kind 须为字符串或 None")

    ts = payload.get("ts")
    if ts is None:
        ts = _now()
    if not isinstance(ts, str) or not ts.strip():
        raise TrainTableError("ts 须为 iso8601 字符串")

    try:
        dataset_sha = sim_records.recheck_after_read(simulation_id)
    except sim_records.SimulationRecordError as exc:
        raise TrainTableError(f"仿真记录 {simulation_id} 无法复核数据集：{exc}") from exc
    if not dataset_sha or dataset_sha != record.get("dataset_sha256"):
        raise TrainTableError(f"仿真记录 {simulation_id} 的数据集缺失、不可读或 SHA 不一致")

    point_id = uuid.uuid4().hex[:12]
    row = {
        "point_id": point_id,
        "simulation_id": simulation_id,
        "workspace": workspace,
        "library": library,
        "cell": cell,
        "view": view,
        "design_fingerprint": fingerprint,
        "netlist_sha": netlist_sha,
        "params": params,
        "metrics": metrics,
        "objective": objective,
        "feasible": feasible,
        "failure_kind": failure_kind,
        "ts": ts,
        # 入库凭证：入库那一刻执行记录的核对结果，事后审计可回溯。
        "provenance": {"state": state,
                       "simulated_at": record.get("simulated_at")},
    }
    _append_row(_table_path(workspace, cell), row)
    return point_id


def _check_params(params) -> dict:
    """校验 params 形状：{name: {"value": 有限数值, "unit": str|None, "log": bool}}。

    log 维在这里**只带标志**：取不取 log10 由编排器负责（见模块 docstring）。
    """
    if params is None:
        return {}
    if not isinstance(params, dict):
        raise TrainTableError("params 须为 {name: {value, unit, log}} 字典")
    checked = {}
    for name, meta in params.items():
        if not isinstance(name, str) or not name:
            raise TrainTableError("params 的参数名须为非空字符串")
        if not isinstance(meta, dict):
            raise TrainTableError(f"params[{name!r}] 须为 {{value, unit, log}} 字典")
        value = _finite(meta.get("value"))
        if value is None:
            raise TrainTableError(
                f"params[{name!r}]['value'] 须为有限数值（内部统一纯数值）")
        log = meta.get("log", False)
        if not isinstance(log, bool):
            raise TrainTableError(f"params[{name!r}]['log'] 须为 bool")
        unit = meta.get("unit")
        if unit is not None and not isinstance(unit, str):
            raise TrainTableError(f"params[{name!r}]['unit'] 须为字符串或 None")
        checked[name] = {"value": value, "unit": unit, "log": log}
    return checked


def _check_metrics(metrics) -> dict:
    """校验 metrics 形状：{name: 有限数值}。"""
    if metrics is None:
        return {}
    if not isinstance(metrics, dict):
        raise TrainTableError("metrics 须为 {name: float} 字典")
    checked = {}
    for name, value in metrics.items():
        if not isinstance(name, str) or not name:
            raise TrainTableError("metrics 的指标名须为非空字符串")
        number = _finite(value)
        if number is None:
            raise TrainTableError(f"metrics[{name!r}] 须为有限数值")
        checked[name] = number
    return checked


def _append_row(path: str, row: dict) -> None:
    """原子追加一行 JSON：读全量 → 追加 → 临时文件 → os.replace。

    为什么整文件重写而不是 O_APPEND：JSONL 的"一行"必须完整落盘，直接
    append 在写一半时被杀会留下半行，读侧 json.loads 就崩了。replace 语义
    保证读侧要么看到旧文件、要么看到完整新文件。同一进程内由 _LOCK 串行。
    """
    line = json.dumps(row, ensure_ascii=False, allow_nan=False)
    directory = os.path.dirname(path)
    with _LOCK:
        try:
            lines = []
            if os.path.exists(path):
                with open(path, encoding="utf-8") as stream:
                    lines = stream.read().splitlines()
            lines.append(line)
            fd, temp = tempfile.mkstemp(dir=directory, suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
                    stream.write("\n".join(lines) + "\n")
                os.replace(temp, path)
            finally:
                if os.path.exists(temp):
                    os.unlink(temp)
        except (OSError, UnicodeDecodeError) as exc:
            raise TrainTableError(
                f"训练表写入失败 {path}：{type(exc).__name__}: {exc}") from exc


# ---------------------------------------------------------------------------
# 查询
# ---------------------------------------------------------------------------

def query_points(workspace: str, cell: str, *, design_fingerprint: str | None = None,
                 limit: int = 2000) -> list[dict]:
    """按 workspace+cell（给了 design_fingerprint 再过滤）读训练点，ts 升序。

    limit 截断保留**最近**的 limit 条（仍按 ts 升序返回）：训练表天然只增，
    截掉旧点比截掉新点更符合"历史矩阵喂 GP"的用途。排序键是 (ts, point_id)，
    ts 是同格式 iso8601 字符串时字典序即时间序。
    """
    if not isinstance(workspace, str) or not workspace.strip():
        raise TrainTableError("query_points 的 workspace 须为非空字符串")
    if not isinstance(cell, str) or not cell.strip():
        raise TrainTableError("query_points 的 cell 须为非空字符串")
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        raise TrainTableError("query_points 的 limit 须为正整数")
    rows = _read_rows(_table_path(workspace, cell))
    picked = [row for row in rows if row.get("workspace") == workspace
              and row.get("cell") == cell]
    if design_fingerprint is not None:
        picked = [row for row in picked
                  if row.get("design_fingerprint") == design_fingerprint]
    picked.sort(key=lambda row: (str(row.get("ts") or ""),
                                 str(row.get("point_id") or "")))
    if len(picked) > limit:
        picked = picked[-limit:]
    return picked


def _read_rows(path: str) -> list[dict]:
    """读整个 JSONL。坏行如实报错，绝不静默吞 —— 表被改坏必须暴露。"""
    if not os.path.exists(path):
        return []
    rows = []
    try:
        with open(path, encoding="utf-8") as stream:
            for number, line in enumerate(stream, start=1):
                text = line.strip()
                if not text:
                    continue
                try:
                    row = json.loads(text)
                except json.JSONDecodeError as exc:
                    raise TrainTableError(
                        f"训练表 {path} 第 {number} 行不是合法 JSON"
                        f"（表被外部改坏？）：{exc}") from exc
                if not isinstance(row, dict):
                    raise TrainTableError(
                        f"训练表 {path} 第 {number} 行不是 JSON 对象")
                rows.append(row)
    except OSError as exc:
        raise TrainTableError(
            f"训练表读取失败 {path}：{type(exc).__name__}: {exc}") from exc
    return rows


# ---------------------------------------------------------------------------
# GP 历史矩阵
# ---------------------------------------------------------------------------

def load_history_matrix(points: list[dict], param_names: list[str],
                        metric_name: str) -> tuple[list[list[float]], list[float],
                                                   list[dict]]:
    """把训练点装配成 GP 历史矩阵 → (X 行向量, y 标量目标, 元数据行)。

    X 直接使用行内 ``params[name]["value"]`` 的自然值，log 维的变换由
    使用矩阵的编排器负责。

    y 的取值顺序：优先行内 ``objective``（有限数值）；没有时回退
    ``metrics[metric_name]``；两者都拿不到 → 跳过。

    跳过规则（元数据行与输入按下标对齐，kept 行 skipped=None）：
      * feasible=False —— 仿真失败点不喂 GP（指标不可信），策略层避让
        直接用 query_points 的原行按 failure_kind 分组；
      * param_names 里任一维缺失 / 值非有限数值；
      * objective 与 metrics[metric_name] 都缺 / 非有限数值。

    返回：len(X) == len(y) == 可行行数；len(meta) == len(points)，
    meta[i] = {"index": 输入下标, "point_id": str, "skipped": None|原因}。

    params[name] 兼容两种形状：契约的 {"value": ...} 字典，或直接数值
    （编排器内存行手写时的容错）。
    """
    if not isinstance(points, list):
        raise TrainTableError("load_history_matrix 的 points 须为 list[dict]")
    if (not isinstance(param_names, list)
            or not all(isinstance(n, str) and n for n in param_names)):
        raise TrainTableError("param_names 须为非空字符串列表")
    if not isinstance(metric_name, str):
        raise TrainTableError("metric_name 须为字符串")

    X: list[list[float]] = []
    y: list[float] = []
    meta: list[dict] = []
    for index, point in enumerate(points):
        meta_row = {"index": index, "point_id": "", "skipped": None}
        if not isinstance(point, dict):
            meta_row["skipped"] = "行不是 dict"
            meta.append(meta_row)
            continue
        meta_row["point_id"] = str(point.get("point_id") or "")

        # 1) 仿真失败点：只避让，不训练。
        if point.get("feasible") is False:
            meta_row["skipped"] = "feasible=False（仿真失败点，供避让不供训练）"
            meta.append(meta_row)
            continue

        # 2) 参数维：任一维缺失/非法即整行跳过（GP 输入不许有洞）。
        params = point.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            meta_row["skipped"] = "params 不是字典"
            meta.append(meta_row)
            continue
        x_row: list[float] = []
        skip_reason = ""
        for name in param_names:
            entry = params.get(name)
            value = entry.get("value") if isinstance(entry, dict) else entry
            number = _finite(value)
            if number is None:
                skip_reason = f"缺参数 {name}（或值非有限数值）"
                break
            x_row.append(number)
        if skip_reason:
            meta_row["skipped"] = skip_reason
            meta.append(meta_row)
            continue

        # 3) 目标值：objective 优先，回退 metrics[metric_name]。
        target = _finite(point.get("objective"))
        if target is None:
            metrics = point.get("metrics")
            if isinstance(metrics, dict):
                target = _finite(metrics.get(metric_name))
        if target is None:
            meta_row["skipped"] = (
                f"缺目标值（objective 与 metrics[{metric_name!r}] 都没有有限数值）")
            meta.append(meta_row)
            continue

        meta.append(meta_row)
        X.append(x_row)
        y.append(target)
    return X, y, meta
