# -*- coding: utf-8 -*-
"""Parallel ADS Netlist Batch Verification Engine (pure stdlib at top level).

Converts validated ``circuit_ir`` dicts into runnable ADS netlists, executes
top candidates concurrently off the ADS GUI main thread via
``concurrent.futures.ThreadPoolExecutor`` (using ADS ``CircuitSimulator`` in
isolated temp directories, or an injected runner for offline tests), evaluates
returned traces deterministically through ``design_metrics.evaluate``, and
cross-checks ADS results against analytic pre-screen metrics.

Constraints
-----------
* Pure Python standard library at module import time: NO top-level ``keysight``
  or ``numpy`` imports. ``keysight.edatoolbox.ads`` is imported lazily only
  inside :func:`default_ads_runner`.
* Unsupported active/placeholder IR kinds (``FET3``, ``BJT3``, ``VCCS``) raise
  :class:`BatchEvalError` explicitly — never silently fabricating netlists.
"""

from __future__ import annotations

import concurrent.futures
import glob
import math
import os
import re
import tempfile
import time
from typing import Any, Callable, Sequence

import circuit_ir
import design_metrics

#: Element kinds supported by :func:`ir_to_ads_netlist`.
SUPPORTED_NETLIST_KINDS = frozenset({"R", "L", "C", "TLIN", "S1P", "S2P"})

#: Active / placeholder kinds explicitly rejected by netlist export.
UNSUPPORTED_NETLIST_KINDS = frozenset({"FET3", "BJT3", "VCCS"})

MIN_WORKERS = 1
MAX_WORKERS = 8

_SIM_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class BatchEvalError(ValueError):
    """Error raised during netlist conversion or batch verification."""

    def __init__(self, message: str, reason: str = "batch_eval", **context: Any):
        super().__init__(message)
        self.reason = reason
        self.context = context


# ---------------------------------------------------------------------------
# Formatting & validation helpers
# ---------------------------------------------------------------------------

def _fmt_num(value: float) -> str:
    """Format a finite float cleanly for ADS netlist parameters."""
    val = float(value)
    if val == 0.0:
        return "0"
    return f"{val:.12g}"


def _escape_ads_string(text: str) -> str:
    """Escape a string literal for double-quoted ADS netlist parameters."""
    return str(text).replace("\\", "\\\\").replace('"', '\\"')


def _validate_freqs(freqs_hz: Sequence[float]) -> list[float]:
    """Validate and return a list of positive finite frequencies (Hz)."""
    if not isinstance(freqs_hz, (list, tuple)) or not freqs_hz:
        raise BatchEvalError(
            "freqs_hz must be a non-empty list or tuple of positive frequencies (Hz)",
            reason="bad_freq",
        )
    out: list[float] = []
    for idx, raw in enumerate(freqs_hz):
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            raise BatchEvalError(
                f"freqs_hz[{idx}] must be a numeric frequency in Hz, got {raw!r}",
                reason="bad_freq",
                index=idx,
            )
        f = float(raw)
        if not math.isfinite(f) or f <= 0.0:
            raise BatchEvalError(
                f"freqs_hz[{idx}] must be a positive finite number (Hz), got {raw!r}",
                reason="bad_freq",
                index=idx,
            )
        out.append(f)
    return out


def _is_uniform_sweep(freqs: list[float], rtol: float = 1e-6) -> bool:
    """Return True if freqs has >= 2 strictly increasing uniformly spaced points."""
    if len(freqs) < 2:
        return False
    start, stop = freqs[0], freqs[-1]
    if stop <= start:
        return False
    n = len(freqs)
    step = (stop - start) / (n - 1)
    if step <= 0.0:
        return False
    tol = max(abs(step) * rtol, abs(stop) * 1e-12)
    for i, f in enumerate(freqs):
        expected = start + i * step
        if abs(f - expected) > tol:
            return False
    return True


def _to_finite_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        f = float(value)
        return f if math.isfinite(f) else None
    return None


# ---------------------------------------------------------------------------
# IR -> ADS Netlist conversion
# ---------------------------------------------------------------------------

def ir_to_ads_netlist(
    ir: dict,
    freqs_hz: list[float] | tuple[float, ...],
    *,
    sim_name: str = "SP1",
) -> str:
    """Convert a validated ``circuit_ir`` dict into a runnable ADS netlist string.

    Supports ``R``, ``L``, ``C``, ``TLIN``, ``S1P``, ``S2P``, ``TermG`` ports,
    and an ``S_Param`` sweep (explicit ``Start``/``Stop``/``Pts`` for uniform
    sweeps, ``Freq`` for a single point, or a ``SweepPlan`` frequency list for
    non-uniform grids).

    Raises :class:`BatchEvalError` on invalid IR, invalid frequencies, invalid
    ``sim_name``, or unsupported active/placeholder kinds (``FET3``/``BJT3``/``VCCS``).
    """
    if not isinstance(sim_name, str) or not _SIM_NAME_RE.match(sim_name):
        raise BatchEvalError(
            f"sim_name must be a valid ADS identifier, got {sim_name!r}",
            reason="bad_sim_name",
        )
    freqs = _validate_freqs(freqs_hz)

    try:
        norm = circuit_ir.normalize_ir(ir)
    except circuit_ir.CircuitIRError as exc:
        raise BatchEvalError(
            f"Invalid circuit IR: {exc}",
            reason=exc.reason or "bad_ir",
        ) from exc

    lines: list[str] = ["; ADS netlist generated by ads_batch_eval"]
    if norm.get("name"):
        lines.append(f"; Circuit: {norm['name']}")
    lines.append("Options ResourceUsage=yes EnableOptim=no")

    # Elements
    for el in norm["elements"]:
        eid = el["id"]
        kind = el["kind"]
        nodes = el["nodes"]
        params = el["params"]

        if kind not in SUPPORTED_NETLIST_KINDS:
            raise BatchEvalError(
                f"Element {eid!r} has unsupported kind {kind!r} for ADS netlist export; "
                f"supported kinds: {', '.join(sorted(SUPPORTED_NETLIST_KINDS))}",
                reason="unsupported_kind",
                element=eid,
                kind=kind,
            )

        if kind == "R":
            lines.append(f"R:{eid} {nodes[0]} {nodes[1]} R={_fmt_num(params['R'])} Ohm")

        elif kind == "L":
            parts = [f"L:{eid}", nodes[0], nodes[1], f"L={_fmt_num(params['L'])} H"]
            if params.get("R", 0.0) > 0.0:
                parts.append(f"R={_fmt_num(params['R'])} Ohm")
            lines.append(" ".join(parts))

        elif kind == "C":
            esr = params.get("R", 0.0)
            if esr > 0.0:
                mid = f"_{eid}_esr"
                lines.append(f"C:{eid} {nodes[0]} {mid} C={_fmt_num(params['C'])} F")
                lines.append(f"R:{eid}_ESR {mid} {nodes[1]} R={_fmt_num(esr)} Ohm")
            else:
                lines.append(f"C:{eid} {nodes[0]} {nodes[1]} C={_fmt_num(params['C'])} F")

        elif kind == "TLIN":
            if params.get("A", 0.0) != 0.0:
                raise BatchEvalError(
                    f"TLIN element {eid!r} has non-zero attenuation A={params['A']!r}; "
                    f"only lossless TLIN (A=0) is supported",
                    reason="unsupported_param",
                    element=eid,
                    param="A",
                )
            lines.append(
                f"TLIN:{eid} {nodes[0]} {nodes[1]} "
                f"Z={_fmt_num(params['Z0'])} Ohm "
                f"E={_fmt_num(params['E'])} "
                f"F={_fmt_num(params['F'])} Hz"
            )

        elif kind == "S1P":
            n1 = nodes[0]
            nref = nodes[1] if len(nodes) == 2 else circuit_ir.GROUND
            dom = "ri" if params.get("interp") == "ri" else "ma"
            fpath = _escape_ads_string(params["file"])
            lines.append(
                f'S1P:{eid} {n1} {nref} File="{fpath}" Type="touchstone" '
                f'InterpMode="linear" InterpDom="{dom}" ExtrapMode="constant"'
            )

        elif kind == "S2P":
            dom = "ri" if params.get("interp") == "ri" else "ma"
            fpath = _escape_ads_string(params["file"])
            lines.append(
                f'S2P:{eid} {nodes[0]} {nodes[1]} {circuit_ir.GROUND} '
                f'File="{fpath}" Type="touchstone" '
                f'InterpMode="linear" InterpDom="{dom}" ExtrapMode="constant"'
            )

    # Ports (ADS TermG netlists as Port:TermG<num> <node> 0 Num=<num> Z=<z0> Ohm)
    for port in norm["ports"]:
        num = port["num"]
        node = port["node"]
        z0 = port["z0"]
        lines.append(f"Port:TermG{num} {node} {circuit_ir.GROUND} Num={num} Z={_fmt_num(z0)} Ohm")

    # S_Param simulation controller.
    # 均匀扫频不能用 S_Param 自带的 Start/Stop/Pts —— hpeesofsim 650 直接拒收
    # （"'Start' is not a valid parameter for an instance of 'S_Param'"）并静默坍缩
    # 成 freq=1 mHz 的单点仿真（2026-12-01 ADS 2027 无界面实机抓到）。正确写法是
    # 发一个 SweepPlan 实例（Start/Stop/Lin=点数），S_Param 引用它；该语法 101 点
    # 实测零告警。非均匀频点表沿用 SweepPlan Pt= 列表（ADS 文档形态，同前）。
    if len(freqs) == 1:
        lines.append(f"S_Param:{sim_name} CalcS=yes Freq={_fmt_num(freqs[0])} Hz")
    elif _is_uniform_sweep(freqs):
        plan_name = f"{sim_name}_plan"
        lines.append(
            f"SweepPlan:{plan_name} Start={_fmt_num(freqs[0])} Hz "
            f"Stop={_fmt_num(freqs[-1])} Hz Lin={len(freqs)}"
        )
        lines.append(
            f'S_Param:{sim_name} CalcS=yes SweepVar="freq" SweepPlan="{plan_name}"'
        )
    else:
        plan_name = f"{sim_name}_plan"
        pts = " \\\n    ".join(f"Pt={_fmt_num(f)} Hz" for f in freqs)
        lines.append(f"SweepPlan:{plan_name} \\\n    {pts}")
        lines.append(
            f'S_Param:{sim_name} CalcS=yes SweepVar="freq" SweepPlan="{plan_name}"'
        )

    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Analytic vs ADS metric comparison
# ---------------------------------------------------------------------------

def _metric_key(entry: dict) -> str | None:
    if not isinstance(entry, dict):
        return None
    for field in ("id", "name", "label", "expr"):
        val = entry.get(field)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _metric_value(entry: dict) -> float | None:
    if not isinstance(entry, dict):
        return None
    if "actual" in entry:
        return _to_finite_float(entry["actual"])
    if "value" in entry:
        return _to_finite_float(entry["value"])
    return None


def _metric_unit_hint(entry: dict | None, key: str | None) -> str:
    """猜测指标的口径：``"db"`` / ``"mag"``（线性幅度）/ ``"phase"``（度）/ ``""``。

    先看条目自带的 ``unit`` 字段（design_metrics 的结果都带），再退回键名子串
    （``dB(S21)`` / ``mag(S21)`` / ``phase(S21)``）。猜不出按绝对容差处理。
    """
    unit = (entry or {}).get("unit")
    if isinstance(unit, str):
        u = unit.strip().lower()
        if u == "db":
            return "db"
        if u in ("phase", "deg", "degree"):
            return "phase"
        if u == "mag":
            return "mag"
    k = (key or "").lower()
    if "db(" in k:
        return "db"
    if "phase(" in k:
        return "phase"
    if "mag(" in k:
        return "mag"
    return ""


def compare_analytic_vs_ads(
    analytic_metrics: list[dict],
    ads_metrics: list[dict],
    *,
    tol_db: float = 0.5,
    tol_mag_rel: float = 0.1,
    tol_deg: float = 5.0,
) -> dict:
    """Compare analytic pre-screen metrics against ADS simulated metrics.

    Pairs metrics by identifier (``id`` / ``name`` / ``label`` / ``expr``), or
    by positional index when entries are anonymous (have no identifier).

    容差按指标口径区分（2026-11-30 复审：此前 tol_db 对 mag / phase 也当绝对
    容差，线性幅度 0.10 对 0.55 都能判 ok）：

    * dB 指标（或口径未知）：绝对容差 ``tol_db``；
    * 线性幅度（mag）：相对容差 ``tol_mag_rel``（下限地板 1e-3，防止零附近爆炸）；
    * 相位（phase / deg）：绝对容差 ``tol_deg`` 度。

    Returns::

        {
            "agreed": bool,
            "max_abs_diff": float | None,
            "tol_db": float, "tol_mag_rel": float, "tol_deg": float,
            "diffs": [
                {
                    "key": str, "unit": str, "tolerance": float | None,
                    "analytic": float | None, "ads": float | None,
                    "diff": float | None, "abs_diff": float | None,
                    "within_tol": bool, "status": str,
                },
                ...
            ],
        }
    """
    tol = _to_finite_float(tol_db)
    if tol is None or tol < 0.0:
        raise BatchEvalError(f"tol_db must be a finite non-negative number, got {tol_db!r}", reason="bad_param")
    tol_rel = _to_finite_float(tol_mag_rel)
    if tol_rel is None or tol_rel < 0.0:
        raise BatchEvalError(f"tol_mag_rel must be a finite non-negative number, got {tol_mag_rel!r}", reason="bad_param")
    tol_angle = _to_finite_float(tol_deg)
    if tol_angle is None or tol_angle < 0.0:
        raise BatchEvalError(f"tol_deg must be a finite non-negative number, got {tol_deg!r}", reason="bad_param")

    a_list = list(analytic_metrics or [])
    b_list = list(ads_metrics or [])

    # Build lookup for ADS metrics by key
    b_by_key: dict[str, tuple[int, dict]] = {}
    for idx, item in enumerate(b_list):
        k = _metric_key(item)
        if k is not None and k not in b_by_key:
            b_by_key[k] = (idx, item)

    matched_b_indices: set[int] = set()
    diffs: list[dict] = []

    for idx, a_item in enumerate(a_list):
        a_key = _metric_key(a_item)
        a_val = _metric_value(a_item)
        b_item = None
        display_key = a_key if a_key is not None else f"metric[{idx}]"

        if a_key is not None:
            found = b_by_key.get(a_key)
            if found is not None:
                b_idx, b_item = found
                matched_b_indices.add(b_idx)
        else:
            # Anonymous metric: pair by positional index only if the ADS entry is also anonymous
            if idx < len(b_list) and idx not in matched_b_indices and _metric_key(b_list[idx]) is None:
                b_item = b_list[idx]
                matched_b_indices.add(idx)

        if b_item is None:
            diffs.append({
                "key": display_key,
                "analytic": a_val,
                "ads": None,
                "diff": None,
                "abs_diff": None,
                "within_tol": False,
                "status": "missing_ads",
            })
            continue

        b_val = _metric_value(b_item)
        if a_val is None or b_val is None:
            diffs.append({
                "key": display_key,
                "unit": _metric_unit_hint(a_item, a_key) or _metric_unit_hint(b_item, display_key),
                "tolerance": None,
                "analytic": a_val,
                "ads": b_val,
                "diff": None,
                "abs_diff": None,
                "within_tol": False,
                "status": "missing_value",
            })
            continue

        delta = b_val - a_val
        abs_delta = abs(delta)
        kind = _metric_unit_hint(a_item, a_key) or _metric_unit_hint(b_item, display_key)
        if kind == "mag":
            tol_eff = tol_rel * max(abs(a_val), abs(b_val), 1e-3)
            unit_label = "mag (rel)"
        elif kind == "phase":
            tol_eff = tol_angle
            unit_label = "deg"
        else:
            tol_eff = tol
            unit_label = "dB" if kind == "db" else "as-is (abs)"
        within = abs_delta <= tol_eff
        diffs.append({
            "key": display_key,
            "unit": unit_label,
            "tolerance": round(float(tol_eff), 6),
            "analytic": a_val,
            "ads": b_val,
            "diff": delta,
            "abs_diff": abs_delta,
            "within_tol": within,
            "status": "ok" if within else "exceeded",
        })

    # Any unmatched ADS metrics
    for idx, b_item in enumerate(b_list):
        if idx in matched_b_indices:
            continue
        b_key = _metric_key(b_item) or f"metric[{idx}]"
        diffs.append({
            "key": b_key,
            "analytic": None,
            "ads": _metric_value(b_item),
            "diff": None,
            "abs_diff": None,
            "within_tol": False,
            "status": "missing_analytic",
        })

    abs_vals = [d["abs_diff"] for d in diffs if d["abs_diff"] is not None]
    max_abs_diff = max(abs_vals) if abs_vals else None
    agreed = bool(diffs) and all(d["status"] == "ok" for d in diffs)

    return {
        "agreed": agreed,
        "max_abs_diff": max_abs_diff,
        "tol_db": tol,
        "tol_mag_rel": tol_rel,
        "tol_deg": tol_angle,
        "diffs": diffs,
    }


# ---------------------------------------------------------------------------
# Default ADS CircuitSimulator runner (lazy keysight import)
# ---------------------------------------------------------------------------

def _safe_prefix(candidate_id: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", str(candidate_id or "cand"))[:32]
    return f"ads_batch_{cleaned or 'cand'}_"


def _add_column_traces(traces: dict, name: str, vals: list, freqs: list, ds_path: str) -> None:
    """把一列数据集变量转成 normalize_traces 形态的曲线（复数出 mag/phase/dB）。

    ADS 数据集的 S 参数列名是方括号形态（``S[2,1]``）；本仓曲线命名约定统一用
    design_metrics 表达式的圆括号形态（``dB(S(2,1))``）——2026-12-01 实机抓到：
    不转换的话 design_metrics 找不到数据（expression_missing），搜索级对拍全部
    误报不一致。端口阻抗列 PortZ[1] 同步转换；其余名字原样保留。
    """
    name = re.sub(r"\[([A-Za-z0-9]+),([A-Za-z0-9]+)\]", r"(\1,\2)", name)
    if not vals:
        return
    if isinstance(vals[0], complex):
        db_vals, mag_vals, deg_vals = [], [], []
        for z in vals:
            m = abs(z)
            mag_vals.append(m)
            db_vals.append(20.0 * math.log10(m) if m > 0.0 else None)
            deg_vals.append(math.degrees(math.atan2(z.imag, z.real)))
        for prefix, ys, unit in (("dB", db_vals, "dB"), ("mag", mag_vals, ""),
                                 ("phase", deg_vals, "deg")):
            traces[f"{prefix}({name})"] = {
                "x": list(freqs), "y": ys, "x_name": "freq",
                "y_name": f"{prefix}({name})", "x_unit": "Hz",
                "y_unit": unit, "truncated": False, "source": ds_path,
            }
    else:
        real_vals = [_to_finite_float(v) for v in vals]
        traces[name] = {
            "x": list(freqs), "y": real_vals, "x_name": "freq",
            "y_name": name, "x_unit": "Hz", "y_unit": "",
            "truncated": False, "source": ds_path,
        }


def _extract_traces_from_dataset(ds_path: str) -> dict:
    """Read S-parameter traces from an ADS ``.ds`` file into ``normalize_traces`` shape.

    读取走官方文档化的 ``VariableBlock.to_dataframe()``：索引是频率，列是变量
    （S 参数为复数，列名形如 ``S[2,1]``）。2026-12-01 实机抓到本构建
    （ADS 2027 / hpeesofsim 650）的 ``Variable`` 没有 ``to_list()``——旧读法在
    第一个变量上就 AttributeError；改用 to_dataframe 后 6 个候选全部读通。
    """
    try:
        from keysight.ads import dataset as ads_dataset  # type: ignore
    except Exception as exc:  # noqa: BLE001
        raise BatchEvalError(
            f"keysight.ads.dataset is required to read {ds_path}: {exc}",
            reason="ads_dataset_unavailable",
        ) from exc

    traces: dict[str, dict] = {}
    with ads_dataset.open(ds_path) as ds:
        for block_name in ds.varblock_names:
            vb = ds[block_name]
            ivars = list(getattr(vb, "ivars", []) or [])
            if not ivars:
                continue
            try:
                df = vb.to_dataframe()
            except AttributeError as exc:
                raise BatchEvalError(
                    f"{ds_path}: VariableBlock.to_dataframe() 不可用（{exc}）；"
                    "本构建的 keysight.ads.dataset 只支持 to_dataframe 读数",
                    reason="ads_dataset_api",
                ) from exc
            freqs = [float(v) for v in df.index]
            for col in df.columns:
                _add_column_traces(traces, str(col), list(df[col]), freqs, ds_path)
    return traces


def default_ads_runner(netlist_str: str, candidate_id: str, timeout_s: float) -> dict:
    """Run an ADS netlist in an isolated temp directory via ``CircuitSimulator``.

    Imports ``keysight.edatoolbox.ads`` lazily so offline callers and tests
    never require an ADS installation.
    """
    try:
        from keysight.edatoolbox import ads as eda_ads  # type: ignore
    except Exception as exc:  # noqa: BLE001
        raise BatchEvalError(
            f"ADS CircuitSimulator (keysight.edatoolbox.ads) is not available: {exc}",
            reason="ads_unavailable",
        ) from exc

    with tempfile.TemporaryDirectory(prefix=_safe_prefix(candidate_id)) as tmpdir:
        sim = eda_ads.CircuitSimulator()
        netlist_path = os.path.join(tmpdir, "netlist.ckt")
        with open(netlist_path, "w", encoding="utf-8") as fh:
            fh.write(netlist_str)

        run_kwargs: dict[str, Any] = {"output_dir": tmpdir}
        timeout_supported = True
        if timeout_s and timeout_s > 0:
            try:
                sim.run_netlist(netlist_str, timeout=timeout_s, **run_kwargs)
            except TypeError:
                # 本构建（ADS 2027 / hpeesofsim 650）的 run_netlist 不收 timeout：
                # 降级重跑，但如实标注"超时未生效"，不得假装有超时保护。
                timeout_supported = False
                sim.run_netlist(netlist_str, **run_kwargs)
        else:
            sim.run_netlist(netlist_str, **run_kwargs)

        ds_files = sorted(glob.glob(os.path.join(tmpdir, "*.ds")))
        if not ds_files:
            raise BatchEvalError(
                f"ADS simulation for candidate {candidate_id!r} produced no .ds dataset",
                reason="no_dataset",
                candidate_id=candidate_id,
            )
        traces = _extract_traces_from_dataset(ds_files[0])
        out = {"traces": traces, "dataset_path": ds_files[0],
               "timeout_supported": timeout_supported}
        return out


# ---------------------------------------------------------------------------
# Parallel batch verification engine
# ---------------------------------------------------------------------------

def _unwrap_traces(raw_output: Any, candidate_id: str) -> dict:
    """Normalize runner output into a ``{expr: trace_payload}`` dict."""
    if not isinstance(raw_output, dict):
        raise BatchEvalError(
            f"Runner for candidate {candidate_id!r} returned {type(raw_output).__name__}, expected dict",
            reason="bad_runner_output",
            candidate_id=candidate_id,
        )
    if "traces" in raw_output and isinstance(raw_output["traces"], dict):
        return raw_output["traces"]
    return raw_output


def _evaluate_metric_specs(norm_traces, metrics, band):
    """逐指标评估并保持 verify_candidates_parallel 的返回形态。

    design_metrics.evaluate 的 band 是**按调用**的；2026-12-01 接入 run_design_search
    后，一次复核里的多条指标可能各带自己的频带（通带插损、阻带衰减频带不同）。
    这里逐条调用：指标 spec 里带 "band" 键时用它，否则用批级 band。
    """
    results, notes = [], []
    for m in metrics:
        m_band = band
        if isinstance(m, dict) and m.get("band"):
            m_band = m["band"]
        ev = design_metrics.evaluate(norm_traces, [m], m_band)
        results.extend(ev.get("results") or [])
        for n in ev.get("notes") or []:
            if n not in notes:
                notes.append(n)
    summary = design_metrics.summarize(results)
    return {"results": results, "summary": summary, "notes": notes}


def verify_candidates_parallel(
    candidates: list[dict],
    freqs_hz: list[float],
    metrics: list[dict],
    *,
    band: dict | None = None,
    max_workers: int = 4,
    timeout_s: float = 120.0,
    cancel_event=None,
    runner: Callable[[str, str, float], dict] | None = None,
    tol_db: float = 0.5,
) -> dict:
    """Verify multiple circuit candidates concurrently via ADS netlist simulation.

    Parameters
    ----------
    candidates : list[dict]
        Each item is ``{"id": str, "ir": dict, "analytic_metrics"?: list[dict]}``.
    freqs_hz : list[float]
        Simulation frequency points in Hz.
    metrics : list[dict]
        Metric definitions passed to ``design_metrics.evaluate``.
    band : dict | None
        Optional frequency band dict (e.g. from ``design_job.normalize_band``).
    max_workers : int
        Concurrency level, clamped to ``1..8``.
    timeout_s : float
        Per-candidate simulation timeout in seconds.
    cancel_event : threading.Event | None
        When set, unstarted candidates are skipped and the batch is marked
        ``partial=True, cancelled=True``.
    runner : callable | None
        ``runner(netlist_str, candidate_id, timeout_s) -> dict``. Defaults to
        :func:`default_ads_runner`.
    tol_db : float
        Tolerance passed to :func:`compare_analytic_vs_ads`.
    """
    t_batch = time.perf_counter()

    # Validate batch-level parameters upfront
    freqs = _validate_freqs(freqs_hz)
    tol = _to_finite_float(tol_db)
    if tol is None or tol < 0.0:
        raise BatchEvalError(f"tol_db must be a finite non-negative number, got {tol_db!r}", reason="bad_param")
    timeout_val = _to_finite_float(timeout_s)
    if timeout_val is None or timeout_val <= 0.0:
        raise BatchEvalError(f"timeout_s must be a positive finite number, got {timeout_s!r}", reason="bad_param")

    if isinstance(max_workers, bool) or not isinstance(max_workers, int):
        raise BatchEvalError(f"max_workers must be an integer, got {max_workers!r}", reason="bad_param")
    workers = max(MIN_WORKERS, min(MAX_WORKERS, max_workers))

    cand_list = list(candidates or [])
    if not cand_list:
        elapsed_ms = round((time.perf_counter() - t_batch) * 1000.0, 2)
        return {
            "ok": True,
            "partial": False,
            "cancelled": False,
            "ads_verified": False,
            "results": [],
            "summary": {
                "total": 0,
                "succeeded": 0,
                "failed": 0,
                "cancelled": 0,
                "agreed": 0,
                "elapsed_ms": elapsed_ms,
            },
        }

    exec_runner = runner if runner is not None else default_ads_runner

    def _is_cancelled() -> bool:
        return cancel_event is not None and bool(cancel_event.is_set())

    def _cancelled_entry(cid: str) -> dict:
        return {
            "id": cid,
            "ok": False,
            "status": "cancelled",
            "error": "cancelled",
            "netlist": None,
            "ads_metrics": [],
            "eval": None,
            "comparison": None,
            "agreed": None,
            "elapsed_ms": 0.0,
        }

    def _run_one(cand: dict, idx: int) -> dict:
        cid = str(cand.get("id") or f"cand_{idx}") if isinstance(cand, dict) else f"cand_{idx}"
        if _is_cancelled():
            return _cancelled_entry(cid)

        t0 = time.perf_counter()
        netlist_str: str | None = None
        try:
            if not isinstance(cand, dict) or "ir" not in cand:
                raise BatchEvalError(
                    f"Candidate {cid!r} must be a dict containing an 'ir' key",
                    reason="bad_candidate",
                    candidate_id=cid,
                )
            netlist_str = ir_to_ads_netlist(cand["ir"], freqs)

            if _is_cancelled():
                return _cancelled_entry(cid)

            raw_output = exec_runner(netlist_str, cid, timeout_val)
            raw_traces = _unwrap_traces(raw_output, cid)
            norm_traces = design_metrics.normalize_traces(raw_traces)
            eval_res = _evaluate_metric_specs(norm_traces, metrics, band)
            ads_metrics = eval_res.get("results", [])

            analytic = cand.get("analytic_metrics")
            if analytic is not None:
                comparison = compare_analytic_vs_ads(analytic, ads_metrics, tol_db=tol)
                agreed: bool | None = comparison["agreed"]
            else:
                comparison = None
                agreed = None

            return {
                "id": cid,
                "ok": True,
                "status": "ok",
                "error": "",
                "netlist": netlist_str,
                "ads_metrics": ads_metrics,
                "eval": eval_res,
                "comparison": comparison,
                "agreed": agreed,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }
        except TimeoutError as exc:
            return {
                "id": cid,
                "ok": False,
                "status": "timeout",
                "error": str(exc) or f"candidate {cid!r} timed out after {timeout_val:g}s",
                "netlist": netlist_str,
                "ads_metrics": [],
                "eval": None,
                "comparison": None,
                "agreed": None,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "id": cid,
                "ok": False,
                "status": "error",
                "error": f"{type(exc).__name__}: {exc}",
                "netlist": netlist_str,
                "ads_metrics": [],
                "eval": None,
                "comparison": None,
                "agreed": None,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }

    results: list[dict | None] = [None] * len(cand_list)
    futures: dict[concurrent.futures.Future, int] = {}

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        for idx, cand in enumerate(cand_list):
            cid = str(cand.get("id") or f"cand_{idx}") if isinstance(cand, dict) else f"cand_{idx}"
            if _is_cancelled():
                results[idx] = _cancelled_entry(cid)
                continue
            fut = pool.submit(_run_one, cand, idx)
            futures[fut] = idx

        for fut in concurrent.futures.as_completed(futures):
            idx = futures[fut]
            cid = str(cand_list[idx].get("id") or f"cand_{idx}") if isinstance(cand_list[idx], dict) else f"cand_{idx}"
            try:
                results[idx] = fut.result()
            except Exception as exc:  # noqa: BLE001
                results[idx] = {
                    "id": cid,
                    "ok": False,
                    "status": "error",
                    "error": f"{type(exc).__name__}: {exc}",
                    "netlist": None,
                    "ads_metrics": [],
                    "eval": None,
                    "comparison": None,
                    "agreed": None,
                    "elapsed_ms": 0.0,
                }

    final_results: list[dict] = [r for r in results if r is not None]
    total = len(final_results)
    succeeded = sum(1 for r in final_results if r["ok"])
    cancelled_count = sum(1 for r in final_results if r["status"] == "cancelled")
    failed = sum(1 for r in final_results if not r["ok"] and r["status"] != "cancelled")
    agreed_count = sum(1 for r in final_results if r["ok"] and r["agreed"] is True)

    was_cancelled = cancelled_count > 0 or (_is_cancelled() and succeeded < total)
    partial = was_cancelled or (0 < succeeded < total)
    ads_verified = succeeded > 0
    ok = (succeeded == total) and not was_cancelled
    elapsed_ms = round((time.perf_counter() - t_batch) * 1000.0, 2)

    return {
        "ok": ok,
        "partial": partial,
        "cancelled": was_cancelled,
        "ads_verified": ads_verified,
        "results": final_results,
        "summary": {
            "total": total,
            "succeeded": succeeded,
            "failed": failed,
            "cancelled": cancelled_count,
            "agreed": agreed_count,
            "elapsed_ms": elapsed_ms,
        },
    }
