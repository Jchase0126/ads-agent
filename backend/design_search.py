# -*- coding: utf-8 -*-
"""Mode-1 Topology Retrieval, Analytic Fast-Eval & Design Search Engine.

Provides local tool handlers for fast linear pre-screening over the declarative
topology library (``backend/topology_lib.py``) using the vectorized MNA solver
(``backend/linsolve.py``) and deterministic metric evaluator
(``backend/design_metrics.py``).

Honesty Red Line
----------------
Every analytic result explicitly carries ``analytic_prescreen_only: True`` and
``ads_verified: False``. Analytic fast-eval is strictly for pre-screening and
narrowing the design space; final signoff requires ADS simulation.

Dependencies: stdlib + ``numpy`` (via ``linsolve``). No sklearn/scipy/pandas.
"""

from __future__ import annotations

import copy
import inspect
import json
import math
import os
import re
import secrets
import threading
import time
import uuid
from datetime import datetime

import circuit_ir
import design_job
import design_metrics
import linsolve
import optimization_job as oj
import paths
import topology_lib

import adslog  # noqa: E402  — 与 backend 其它模块一致的文件日志

log = adslog.get("backend.design_search")

__all__ = [
    "ANALYTIC_PRESCREEN_NOTE",
    "cascade_irs",
    "cascade_topologies",
    "search_topologies_handler",
    "get_topology_handler",
    "evaluate_circuit_handler",
    "run_design_search_handler",
    "load_search_result",
    "get_search_candidate",
]

ANALYTIC_PRESCREEN_NOTE = (
    "Analytic fast-eval result is for pre-screening only (ideal linear model); "
    "final signoff requires ADS simulation."
)

SEARCH_SCHEMA = "ads-agent-design-search"
SEARCH_SCHEMA_VERSION = "0.1"

_ALLOWED_DIRECTIONS = ("minimize", "maximize")
_ALLOWED_OPS = (">=", "<=", ">", "<", "==")
_EXPR_SPARAM_RE = re.compile(
    r"^\s*(dB|mag|phase|real|imag)\s*\(\s*S\s*\(\s*(\d+)\s*,\s*(\d+)\s*\)\s*\)\s*$",
    re.IGNORECASE,
)
_SEARCH_ID_BAD_CHARS = re.compile(r"[^A-Za-z0-9_-]+")
_IO_LOCK = threading.Lock()

_UNVERIFIABLE_VIOLATION = 10.0
_MIN_VIOLATION = 1e-6
_MARGINAL_VIOLATION_THRESHOLD = 0.15
_SENSITIVITY_TRIALS = 16


# ---------------------------------------------------------------------------
# Basic helpers
# ---------------------------------------------------------------------------

def _utc_now() -> str:
    return datetime.now().replace(microsecond=0).isoformat()


def _new_search_id() -> str:
    return "srch_" + uuid.uuid4().hex[:12]


def _is_number(value) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(float(value))
    except (OverflowError, TypeError, ValueError):
        return False


def _clamp_int(value, default: int, lo: int, hi: int) -> int:
    if value is None:
        return default
    if isinstance(value, bool):
        raise ValueError(f"Expected integer, got {value!r}")
    iv = int(value)
    return max(lo, min(hi, iv))


def _normalize_band_strict(band, label: str = "band") -> dict:
    """Normalize any band dict into ``{start_hz, stop_hz, unit, label}``."""
    if not band or not isinstance(band, (dict, list, tuple)):
        raise ValueError(f"{label} must be a band dict (e.g. {{start_hz, stop_hz}} or {{start, stop, unit}})")
    norm = design_job.normalize_band(band)
    start_hz = norm.get("start_hz")
    stop_hz = norm.get("stop_hz")
    if not (_is_number(start_hz) and _is_number(stop_hz)):
        raise ValueError(f"{label} has invalid start/stop frequencies: {band!r}")
    start_hz = float(start_hz)
    stop_hz = float(stop_hz)
    if not (0.0 < start_hz < stop_hz):
        raise ValueError(f"{label} requires 0 < start_hz < stop_hz, got [{start_hz}, {stop_hz}]")
    norm["start_hz"] = start_hz
    norm["stop_hz"] = stop_hz
    return norm


def _resolve_at_hz(entry: dict, default_band: dict | None = None) -> float | None:
    if entry.get("at_hz") is not None:
        if not _is_number(entry["at_hz"]) or float(entry["at_hz"]) <= 0:
            raise ValueError(f"at_hz must be a positive finite number, got {entry['at_hz']!r}")
        return float(entry["at_hz"])
    if entry.get("at") is not None:
        if not _is_number(entry["at"]):
            raise ValueError(f"at must be a finite number, got {entry['at']!r}")
        unit = entry.get("at_unit") or (default_band or {}).get("unit") or "Hz"
        scale = design_job.freq_scale(unit) or 1.0
        val = float(entry["at"]) * scale
        if val <= 0:
            raise ValueError(f"at frequency must be > 0 Hz, got {val}")
        return val
    return None


def _build_freq_grid(args: dict):
    """Build 1D float numpy array of frequencies (Hz) for evaluate_circuit_handler."""
    np = linsolve._np()
    freqs_hz = args.get("freqs_hz")
    band = args.get("band")
    if freqs_hz is not None:
        if not isinstance(freqs_hz, (list, tuple)) or not freqs_hz:
            raise ValueError("freqs_hz must be a non-empty list of positive numbers (Hz)")
        arr = np.asarray(freqs_hz, dtype=float)
        if arr.ndim != 1 or not np.all(np.isfinite(arr)) or not np.all(arr > 0):
            raise ValueError("freqs_hz must contain positive finite numbers (Hz)")
        arr = np.unique(arr)
        band_norm = (
            _normalize_band_strict(band)
            if band is not None
            else {"start_hz": float(arr[0]), "stop_hz": float(arr[-1]), "unit": "Hz",
                  "label": f"{design_metrics.format_freq(arr[0])}–{design_metrics.format_freq(arr[-1])}"}
        )
        return arr, band_norm
    if band is not None:
        band_norm = _normalize_band_strict(band)
        n_points = _clamp_int(args.get("n_points"), 101, 5, 2001)
        if args.get("log_sweep"):
            arr = np.geomspace(band_norm["start_hz"], band_norm["stop_hz"], n_points)
        else:
            arr = np.linspace(band_norm["start_hz"], band_norm["stop_hz"], n_points)
        return arr, band_norm
    raise ValueError("Must provide either freqs_hz or band")


def _build_search_freq_grid(global_band: dict, items: list[dict], n_points: int = 101):
    """Build a frequency grid covering the union of global_band and all item bands/at_hz."""
    np = linsolve._np()
    bands = [global_band]
    at_points = []
    for item in items:
        if item.get("_band"):
            bands.append(item["_band"])
        if item.get("_at_hz") is not None:
            at_points.append(item["_at_hz"])

    f_min = min([b["start_hz"] for b in bands] + at_points)
    f_max = max([b["stop_hz"] for b in bands] + at_points)

    # Ensure each distinct band has adequate sampling density (>= 25 pts)
    unique_bands = []
    seen_b = set()
    for b in bands:
        key = (round(b["start_hz"], 6), round(b["stop_hz"], 6))
        if key not in seen_b:
            seen_b.add(key)
            unique_bands.append(b)

    grids = []
    if len(unique_bands) == 1:
        b = unique_bands[0]
        grids.append(np.linspace(b["start_hz"], b["stop_hz"], max(25, n_points)))
    else:
        per_band = max(25, min(51, n_points // len(unique_bands)))
        for b in unique_bands:
            grids.append(np.linspace(b["start_hz"], b["stop_hz"], per_band))
        if f_min < f_max:
            grids.append(np.geomspace(f_min, f_max, 21))
    if at_points:
        grids.append(np.asarray(at_points, dtype=float))

    combined = np.unique(np.concatenate(grids))
    return combined


def _apply_port_z0(ir: dict, source_z0=None, load_z0=None) -> dict:
    out = copy.deepcopy(ir)
    ports = out.get("ports") or []
    if source_z0 is not None:
        if not _is_number(source_z0) or float(source_z0) <= 0:
            raise ValueError(f"source_z0 must be > 0, got {source_z0!r}")
        if len(ports) >= 1:
            ports[0]["z0"] = float(source_z0)
    if load_z0 is not None:
        if not _is_number(load_z0) or float(load_z0) <= 0:
            raise ValueError(f"load_z0 must be > 0, got {load_z0!r}")
        if len(ports) >= 2:
            ports[1]["z0"] = float(load_z0)
    return out


# ---------------------------------------------------------------------------
# 固定负载 / 器件数据（load_s1p，2026-11-30 计划迭代 2）
# ---------------------------------------------------------------------------
# DAB_ATX 一类的匹配：天线侧或芯片侧是实测 S1P 数据，不是 50 Ω。按实机教训
# （2 端口 S 参数里端口 2 的 50 Ω 参考会与外挂负载并联），接了固定负载就改成
# 单端口形态：去掉端口 2，负载 S1P 从原端口 2 节点挂到地，S(1,1) 即网络+负载
# 的输入反射。

def _parse_load_s1p(load) -> dict | None:
    if load is None:
        return None
    if isinstance(load, str):
        path = load.strip()
        if not path:
            return None
        return {"file": path, "interp": "magphase"}
    if isinstance(load, dict):
        path = str(load.get("file") or "").strip()
        if not path:
            raise ValueError("load_s1p dict 必须包含非空的 file 路径")
        interp = str(load.get("interp") or "magphase").strip().lower()
        if interp not in ("magphase", "ri"):
            raise ValueError(f"load_s1p.interp 只支持 magphase / ri，收到 {load.get('interp')!r}")
        return {"file": path, "interp": interp}
    raise ValueError(f"load_s1p 必须是文件路径字符串或 {{file, interp}}，收到 {load!r}")


def _require_s11_only_metrics(items: list, load_spec: dict) -> None:
    if not load_spec:
        return
    for it in items:
        expr = str(it.get("expr") or "").lower().replace(" ", "")
        if any(ch in expr for ch in ("s(2,1)", "s(1,2)", "s(2,2)")):
            raise ValueError(
                f"接了固定负载（load_s1p）后电路是单端口形态，指标只能引用 S(1,1)，"
                f"收到 {it.get('expr')!r}")


def _attach_fixed_load(ir: dict, load_spec: dict) -> dict:
    """把固定 S1P 负载接到端口 2 节点并移除端口 2（转单端口形态）。"""
    norm = circuit_ir.normalize_ir(ir)
    ports = norm.get("ports") or []
    if len(ports) != 2:
        raise ValueError(f"load_s1p 需要 2 端口电路，收到 {len(ports)} 端口")
    p2_node = ports[1]["node"]
    used_ids = {el["id"] for el in norm["elements"]}
    lid = "LOAD1"
    serial = 1
    while lid in used_ids:
        serial += 1
        lid = f"LOAD{serial}"
    elements = list(norm["elements"]) + [{
        "id": lid, "kind": "S1P", "nodes": [p2_node, circuit_ir.GROUND],
        "params": {"file": load_spec["file"], "interp": load_spec["interp"]},
    }]
    return circuit_ir.normalize_ir({
        "schema": circuit_ir.SCHEMA,
        "schema_version": circuit_ir.SCHEMA_VERSION,
        "name": norm.get("name") or "",
        "ports": [dict(ports[0])],
        "elements": elements,
    })


def _through_line_baseline(source_z0: float, load_z0: float, load_spec: dict | None,
                           freqs_hz, obj_items: list, con_items: list) -> dict:
    """1 mΩ 直通基线：用它识别"约束松到一根导线都满足"的退化规格。"""
    ir = circuit_ir.normalize_ir({
        "schema": circuit_ir.SCHEMA,
        "schema_version": circuit_ir.SCHEMA_VERSION,
        "name": "thru_baseline",
        "ports": [
            {"num": 1, "node": "P1", "z0": float(source_z0)},
            {"num": 2, "node": "P2", "z0": float(load_z0)},
        ],
        "elements": [
            {"id": "W_THRU", "kind": "R", "nodes": ["P1", "P2"], "params": {"R": 0.001}},
        ],
    })
    if load_spec:
        ir = _attach_fixed_load(ir, load_spec)
    return _exact_verify_candidate(ir, freqs_hz, obj_items, con_items)


def _var_si_factor(entry: dict, var_name: str, param_name: str) -> float:
    spec = (entry.get("variables") or {})[var_name]
    quantity = topology_lib.PARAM_QUANTITY[param_name]
    factor = topology_lib._unit_factor(quantity, spec["unit"])
    if factor is None:
        factor = circuit_ir.parse_quantity(f"1 {spec['unit']}", quantity)
    return float(factor)


def _var_bindings(entry: dict) -> dict[str, list[tuple[str, str, float]]]:
    """Map ``var_name -> [(element_id, param_name, unit_to_si_factor), ...]``."""
    bindings: dict[str, list[tuple[str, str, float]]] = {}
    for el in entry["circuit"]["elements"]:
        eid = el["id"]
        for pkey, raw in (el.get("params") or {}).items():
            if isinstance(raw, dict) and "var" in raw:
                vname = raw["var"]
                factor = _var_si_factor(entry, vname, pkey)
                bindings.setdefault(vname, []).append((eid, pkey, factor))
    return bindings


def _load_topology_library(include_learned: bool = True) -> dict:
    """Load topology library, passing ``include_learned`` when supported."""
    try:
        sig = inspect.signature(topology_lib.load_library)
        if "include_learned" in sig.parameters:
            return topology_lib.load_library(include_learned=bool(include_learned))
    except (TypeError, ValueError):
        pass
    return topology_lib.load_library()


def _snap_values_by_specs(var_specs: dict, values: dict, series: str) -> dict:
    out = {}
    for name, val in values.items():
        spec = var_specs.get(name)
        if spec is None or val == 0:
            out[name] = float(val)
            continue
        snapped = topology_lib.snap_value(float(val), series)
        lo, hi = float(spec["min"]), float(spec["max"])
        out[name] = min(max(snapped, lo), hi)
    return out


def _snap_values_dict(entry: dict, values: dict, series: str) -> dict:
    return _snap_values_by_specs(entry.get("variables") or {}, values, series)


# ---------------------------------------------------------------------------
# Multi-stage 2-port cascading (IR & parameterized topologies)
# ---------------------------------------------------------------------------

def cascade_irs(ir_list: list[dict], *, name: str = "") -> dict:
    """Cascade two or more validated 2-port linear circuit IRs in series.

    Each stage ``k`` (1-based) has its element IDs and non-ground internal nodes
    prefixed with ``s{k}_`` to eliminate collisions, stage ``k`` port 2 is tied
    directly to stage ``k+1`` port 1 at junction node ``J{k}``, and outer ports
    preserve stage 1's port 1 ``z0`` and the last stage's port 2 ``z0``.
    """
    if not isinstance(ir_list, (list, tuple)) or len(ir_list) < 2:
        raise ValueError("cascade_irs requires a list of at least 2 two-port circuit IRs")

    norm_stages: list[dict] = []
    for idx, raw_ir in enumerate(ir_list, start=1):
        norm = circuit_ir.normalize_ir(raw_ir)
        ports = norm.get("ports") or []
        if len(ports) != 2:
            raise ValueError(
                f"cascade_irs requires 2-port circuits; stage {idx} has {len(ports)} port(s)"
            )
        norm_stages.append(norm)

    n_stages = len(norm_stages)
    merged_elements: list[dict] = []

    for idx, stage in enumerate(norm_stages):
        k = idx + 1
        prefix = f"s{k}_"
        # normalize_ir guarantees ports are sorted by num: [port1, port2]
        p1_node = stage["ports"][0]["node"]
        p2_node = stage["ports"][1]["node"]

        mapped_p1 = "P1" if idx == 0 else f"J{idx}"
        mapped_p2 = "P2" if idx == n_stages - 1 else f"J{idx + 1}"

        def map_node(node_name: str, _p1=p1_node, _p2=p2_node,
                     _mp1=mapped_p1, _mp2=mapped_p2, _pfx=prefix) -> str:
            if node_name == circuit_ir.GROUND:
                return circuit_ir.GROUND
            if node_name == _p1:
                return _mp1
            if node_name == _p2:
                return _mp2
            return _pfx + node_name

        for el in stage["elements"]:
            new_el = copy.deepcopy(el)
            new_el["id"] = prefix + el["id"]
            new_el["nodes"] = [map_node(n) for n in el["nodes"]]
            merged_elements.append(new_el)

    cascade_name = name.strip() if isinstance(name, str) and name.strip() else " + ".join(
        st.get("name") or f"s{i}" for i, st in enumerate(norm_stages, start=1)
    )

    cascaded = {
        "schema": circuit_ir.SCHEMA,
        "schema_version": circuit_ir.SCHEMA_VERSION,
        "name": cascade_name,
        "ports": [
            {"num": 1, "node": "P1", "z0": float(norm_stages[0]["ports"][0]["z0"])},
            {"num": 2, "node": "P2", "z0": float(norm_stages[-1]["ports"][1]["z0"])},
        ],
        "elements": merged_elements,
    }
    return circuit_ir.normalize_ir(cascaded)


def _merge_ads_build(stage_entries: list[dict]) -> dict | None:
    """Merge ``ads_build`` metadata from N cascaded entries with ``s{k}_`` prefixes."""
    merged_instances: list[dict] = []
    ports_master = "TermG"
    for stage_idx, entry in enumerate(stage_entries, start=1):
        ab = entry.get("ads_build")
        if not isinstance(ab, dict):
            continue
        if isinstance(ab.get("ports"), str) and ab["ports"].strip():
            ports_master = ab["ports"].strip()
        prefix = f"s{stage_idx}_"
        for inst in ab.get("instances") or []:
            if not isinstance(inst, dict) or not isinstance(inst.get("name"), str):
                continue
            item = copy.deepcopy(inst)
            item["name"] = prefix + inst["name"]
            merged_instances.append(item)
    if not merged_instances:
        return None
    stage_note = ", ".join(
        f"s{k}={entry['id']}" for k, entry in enumerate(stage_entries, start=1)
    )
    return {
        "instances": merged_instances,
        "ports": ports_master,
        "note": f"Cascaded {len(stage_entries)}-stage build: {stage_note}",
    }


def cascade_topologies(
    entry_a,
    entry_b=None,
    values_a: dict | None = None,
    values_b: dict | None = None,
) -> tuple[dict, dict]:
    """Cascade two or more 2-port topology entries into a jointly optimizable IR & variable spec.

    Two calling conventions:

    - Legacy 2-stage: ``cascade_topologies(entry_a, entry_b, values_a=None, values_b=None)``
      (entries may also be topology IDs).
    - N-stage: ``cascade_topologies([e1, e2, ...], values=[v1, v2, ...] or None)``.

    Returns ``(cascaded_ir, merged_variables_meta)`` where stage ``k`` variables are
    prefixed ``s{k}_<var>`` and each entry includes ``bindings`` mapping to the
    prefixed element IDs in ``cascaded_ir`` for ``linsolve.solve_batch``.
    """
    if isinstance(entry_a, (list, tuple)):
        stage_entries = list(entry_a)
        if entry_b is not None and not isinstance(entry_b, (list, tuple)):
            raise ValueError(
                "cascade_topologies list form expects values as a list aligned with stages"
            )
        stage_values = list(entry_b) if isinstance(entry_b, (list, tuple)) \
            else [None] * len(stage_entries)
    else:
        # Legacy (entry_a, entry_b[, values_a, values_b]) call — wrap as a 2-stage list.
        stage_entries = [entry_a, entry_b]
        stage_values = [values_a, values_b]

    if len(stage_entries) < 2:
        raise ValueError("cascade_topologies requires at least two topology entries (or IDs)")
    if len(stage_values) != len(stage_entries):
        raise ValueError(
            f"cascade_topologies values list length ({len(stage_values)}) "
            f"must match stage count ({len(stage_entries)})"
        )

    resolved: list[dict] = []
    for idx, entry in enumerate(stage_entries, start=1):
        if isinstance(entry, str):
            entry = topology_lib.get(entry)
        if not isinstance(entry, dict):
            raise ValueError(
                f"cascade_topologies requires topology entry dicts (or IDs); "
                f"stage {idx} got {type(entry).__name__}"
            )
        if entry.get("ports") != 2:
            raise ValueError(
                f"cascade_topologies requires 2-port topologies; "
                f"stage {idx} ({entry.get('id')!r}) has ports {entry.get('ports')!r}"
            )
        resolved.append(entry)

    irs = [
        topology_lib.instantiate(entry, vals)
        for entry, vals in zip(resolved, stage_values)
    ]
    cascaded_ir = cascade_irs(irs, name=" + ".join(entry["id"] for entry in resolved))

    merged_variables_meta: dict[str, dict] = {}
    for stage_idx, entry in enumerate(resolved, start=1):
        prefix = f"s{stage_idx}_"
        stage_bindings = _var_bindings(entry)
        for vname, vspec in (entry.get("variables") or {}).items():
            prefixed = prefix + vname
            meta = copy.deepcopy(vspec)
            meta["stage"] = stage_idx
            meta["orig_var"] = vname
            meta["topology_id"] = entry["id"]
            meta["bindings"] = [
                {
                    "element_id": prefix + eid,
                    "param": pkey,
                    "si_factor": float(factor),
                }
                for eid, pkey, factor in stage_bindings.get(vname, ())
            ]
            merged_variables_meta[prefixed] = meta

    return cascaded_ir, merged_variables_meta


# ---------------------------------------------------------------------------
# Trace stats, phase/group-delay & stability summary
# ---------------------------------------------------------------------------

_PHASE_SUMMARY_KEYS = (
    "s21_phase_deg_start",
    "s21_phase_deg_stop",
    "s21_unwrapped_delta_deg",
    "phase_trend",
    "group_delay_ns_mean",
    "group_delay_flatness_ns",
)


def _summarize_trace_stats(S, freqs_hz) -> dict:
    np = linsolve._np()
    n_ports = S.shape[-1]
    pairs = [(1, 1)]
    if n_ports >= 2:
        pairs = [(1, 1), (2, 1), (1, 2), (2, 2)]
    stats = {}
    with np.errstate(divide="ignore", invalid="ignore"):
        for i, j in pairs:
            mag = np.abs(S[:, i - 1, j - 1])
            db = 20.0 * np.log10(np.maximum(mag, 1e-300))
            finite = np.isfinite(db)
            key = f"S{i}{j}_dB"
            if not np.any(finite):
                stats[key] = {"min": None, "max": None, "mean": None,
                              "at_min_hz": None, "at_max_hz": None}
                continue
            vals = db[finite]
            fs = freqs_hz[finite]
            i_min = int(np.argmin(vals))
            i_max = int(np.argmax(vals))
            stats[key] = {
                "min": round(float(vals[i_min]), 4),
                "max": round(float(vals[i_max]), 4),
                "mean": round(float(np.mean(vals)), 4),
                "at_min_hz": float(fs[i_min]),
                "at_max_hz": float(fs[i_max]),
            }
    return stats


def _summarize_phase(S, freqs_hz) -> dict | None:
    """Compute S21 phase & group-delay summary for 2-port circuits."""
    np = linsolve._np()
    if S.ndim < 2 or S.shape[-1] < 2:
        return None

    # Use linsolve.phase_summary when available and schema-compatible
    ls_fn = getattr(linsolve, "phase_summary", None)
    if callable(ls_fn):
        try:
            ext = ls_fn({"S": S, "freq": freqs_hz})
            if isinstance(ext, dict) and ext.get("available", True) and all(
                k in ext for k in _PHASE_SUMMARY_KEYS
            ):
                out = {}
                for k in _PHASE_SUMMARY_KEYS:
                    v = ext[k]
                    if isinstance(v, float) and math.isfinite(v):
                        out[k] = round(v, 6 if "group_delay" in k else 4)
                    else:
                        out[k] = v
                return out
        except Exception:  # noqa: BLE001
            pass

    f = np.asarray(freqs_hz, dtype=float)
    s21 = np.asarray(S[:, 1, 0], dtype=complex)
    if f.ndim != 1 or s21.ndim != 1 or f.size != s21.size or f.size == 0:
        return None

    # Ensure strictly ascending frequency order for phase unwrapping & gradient
    if f.size > 1 and np.any(np.diff(f) < 0):
        order = np.argsort(f)
        f = f[order]
        s21 = s21[order]

    valid = np.isfinite(f) & np.isfinite(s21) & (np.abs(s21) > 1e-15)
    if not np.any(valid):
        return {k: None for k in _PHASE_SUMMARY_KEYS}

    f_v = f[valid]
    s21_v = s21[valid]
    phase_rad = np.angle(s21_v)
    unwrapped_rad = np.unwrap(phase_rad)
    wrapped_deg = np.degrees(phase_rad)
    unwrapped_deg = np.degrees(unwrapped_rad)

    delta_deg = float(unwrapped_deg[-1] - unwrapped_deg[0])
    if delta_deg < -1.0:
        trend = "lag"
    elif delta_deg > 1.0:
        trend = "lead"
    else:
        trend = "flat"

    gd_mean = None
    gd_flat = None
    if f_v.size >= 2:
        with np.errstate(divide="ignore", invalid="ignore"):
            dphi_df = np.gradient(unwrapped_rad, f_v)
            gd_ns = (-dphi_df / (2.0 * math.pi)) * 1e9
        gd_fin = gd_ns[np.isfinite(gd_ns)]
        if gd_fin.size:
            gd_mean = round(float(np.mean(gd_fin)), 6)
            gd_flat = round(float(np.max(gd_fin) - np.min(gd_fin)), 6)

    return {
        "s21_phase_deg_start": round(float(wrapped_deg[0]), 4),
        "s21_phase_deg_stop": round(float(wrapped_deg[-1]), 4),
        "s21_unwrapped_delta_deg": round(delta_deg, 4),
        "phase_trend": trend,
        "group_delay_ns_mean": gd_mean,
        "group_delay_flatness_ns": gd_flat,
    }


def _summarize_stability(S) -> dict | None:
    np = linsolve._np()
    if S.ndim < 2 or S.shape[-2:] != (2, 2):
        return None
    stab = linsolve.stability(S)
    K = np.real(stab["K"])
    mu = np.real(stab["mu"])
    delta = np.real(stab["delta_abs"])

    k_fin = K[np.isfinite(K)]
    mu_fin = mu[np.isfinite(mu)]
    d_fin = delta[np.isfinite(delta)]

    k_min = float(np.min(k_fin)) if k_fin.size else None
    mu_min = float(np.min(mu_fin)) if mu_fin.size else None
    d_max = float(np.max(d_fin)) if d_fin.size else None

    if mu_min is not None:
        uncond = bool(mu_min > 1.0 - 1e-9)
    elif k_min is not None and d_max is not None:
        uncond = bool(k_min > 1.0 - 1e-9 and d_max < 1.0 + 1e-9)
    else:
        uncond = False

    return {
        "K_min": round(k_min, 4) if k_min is not None else None,
        "mu_min": round(mu_min, 4) if mu_min is not None else None,
        "delta_abs_max": round(d_max, 4) if d_max is not None else None,
        "unconditionally_stable": uncond,
    }


# ---------------------------------------------------------------------------
# Handler 1 & 2: Topology Search & Get
# ---------------------------------------------------------------------------

def search_topologies_handler(args: dict | None = None) -> dict:
    """Search declarative topology library; returns compact summaries."""
    args = dict(args or {})
    if "classes" in args and "class" not in args:
        args["class"] = args.pop("classes")
    include_learned = bool(args.pop("include_learned", True))
    try:
        lib = _load_topology_library(include_learned=include_learned)
        matches = topology_lib.search(args, library=lib)
    except topology_lib.TopologyError as exc:
        return {"error": str(exc), "reason": exc.reason}
    except Exception as exc:  # noqa: BLE001
        return {"error": f"{type(exc).__name__}: {exc}"}

    compact = []
    for item in matches:
        entry = lib.get(item["id"]) or {}
        beh = entry.get("behavior") or {}
        compact.append({
            "id": item["id"],
            "class": item["class"],
            "name": item["name"],
            "summary": item["summary"],
            "ports": item["ports"],
            "n_elements": item["n_elements"],
            "n_series": item["n_series"],
            "tags": item["tags"],
            "seeds": item["seeds"],
            "status": item["status"],
            "behavior": {
                "dc_path": beh.get("dc_path"),
                "hf_path": beh.get("hf_path"),
            },
            "why": item.get("why") or [],
        })
    return {"ok": True, "count": len(compact), "topologies": compact}


def get_topology_handler(args: dict | None = None) -> dict:
    """Fetch a single topology entry by id (or topology_id)."""
    args = dict(args or {})
    tid = args.get("id") or args.get("topology_id")
    if not isinstance(tid, str) or not tid.strip():
        return {"error": "Missing required parameter: id (or topology_id)"}
    include_learned = bool(args.get("include_learned", True))
    try:
        lib = _load_topology_library(include_learned=include_learned)
        entry = topology_lib.get(tid.strip(), library=lib)
    except topology_lib.TopologyError as exc:
        return {"error": str(exc), "reason": exc.reason}
    except Exception as exc:  # noqa: BLE001
        return {"error": f"{type(exc).__name__}: {exc}"}
    return {"ok": True, "topology": entry}


# ---------------------------------------------------------------------------
# Handler 3: Single-Circuit Analytic Fast-Eval
# ---------------------------------------------------------------------------

def _eval_metrics_list(res: dict, metrics: list, default_band: dict) -> dict:
    """Evaluate a list of metric specs, supporting optional per-metric ``band``."""
    traces = design_metrics.normalize_traces(linsolve.to_traces(res))
    results = []
    notes = []
    for raw_spec in metrics:
        spec = dict(raw_spec or {})
        m_band = default_band
        if spec.get("band"):
            m_band = _normalize_band_strict(spec["band"], "metric.band")
        out = design_metrics.evaluate(traces, [spec], band=m_band)
        if out.get("results"):
            results.append(out["results"][0])
        for n in out.get("notes") or []:
            if n not in notes:
                notes.append(n)
    return {
        "results": results,
        "summary": design_metrics.summarize(results),
        "band": default_band,
        "notes": notes,
    }


def evaluate_circuit_handler(args: dict | None = None) -> dict:
    """Evaluate a topology (with values/seed) or raw linear IR via linsolve."""
    args = dict(args or {})
    topology_id = args.get("topology_id")
    raw_circuit = args.get("circuit")

    if bool(topology_id) == bool(raw_circuit):
        return {"error": "Provide exactly one of 'topology_id' or 'circuit'"}

    resolved_values = None
    try:
        if topology_id:
            lib = _load_topology_library(include_learned=bool(args.get("include_learned", True)))
            entry = topology_lib.get(str(topology_id).strip(), library=lib)
            merged = {
                name: float(spec["default"])
                for name, spec in (entry.get("variables") or {}).items()
            }
            seed_id = args.get("seed_id")
            if seed_id:
                seeded = topology_lib.seed_values(
                    entry, str(seed_id), context=args.get("seed_context") or {}
                )
                merged.update(seeded)
            if args.get("values"):
                if not isinstance(args["values"], dict):
                    raise ValueError("values must be a dict of {var_name: value}")
                merged.update(args["values"])
            snap = args.get("snap")
            if snap:
                series = snap if isinstance(snap, str) else "E12"
                merged = _snap_values_dict(entry, merged, series)
            ir = topology_lib.instantiate(entry, merged)
            ir = _apply_port_z0(ir, args.get("source_z0"), args.get("load_z0"))
            resolved_values = {
                k: (round(float(v), 6) if _is_number(v) else v)
                for k, v in merged.items()
            }
        else:
            ir = circuit_ir.normalize_ir(raw_circuit)
            ir = _apply_port_z0(ir, args.get("source_z0"), args.get("load_z0"))

        load_spec = _parse_load_s1p(args.get("load_s1p"))
        if load_spec:
            ir = _attach_fixed_load(ir, load_spec)

        freqs_hz, band_norm = _build_freq_grid(args)
        res = linsolve.solve(ir, freqs_hz, on_singular="nan")
        trace_stats = _summarize_trace_stats(res["S"], res["freq"])
        phase_summary = _summarize_phase(res["S"], res["freq"])
        stab_summary = _summarize_stability(res["S"])

        metrics_out = None
        if args.get("metrics"):
            if not isinstance(args["metrics"], list):
                raise ValueError("metrics must be a list of metric specs")
            metrics_out = _eval_metrics_list(res, args["metrics"], band_norm)
    except (topology_lib.TopologyError, circuit_ir.CircuitIRError,
            linsolve.LinsolveError, ValueError) as exc:
        return {"error": str(exc)}
    except Exception as exc:  # noqa: BLE001
        return {"error": f"{type(exc).__name__}: {exc}"}

    out = {
        "ok": True,
        "analytic_prescreen_only": True,
        "ads_verified": False,
        "note": ANALYTIC_PRESCREEN_NOTE,
        "n_ports": int(res["S"].shape[-1]),
        "n_points": int(len(res["freq"])),
        "freq_range_hz": [float(res["freq"][0]), float(res["freq"][-1])],
        "trace_stats": trace_stats,
        "phase_summary": phase_summary,
        "stability": stab_summary,
        "metrics": metrics_out,
        "warnings": list(res["meta"].get("warnings") or []),
    }
    if load_spec:
        out["load_s1p"] = load_spec
        out["note"] = ANALYTIC_PRESCREEN_NOTE + " 固定负载形态：单端口（端口 2 已替换为负载 S1P），S(1,1) 为网络+负载的输入反射。"
    if topology_id:
        out["topology_id"] = str(topology_id).strip()
        out["values"] = resolved_values
    return out


# ---------------------------------------------------------------------------
# Vectorized Batch Metric Extraction & Scoring
# ---------------------------------------------------------------------------

def _prepare_spec_items(objectives: list, constraints: list, global_band: dict):
    """Validate and normalize objectives & constraints into internal descriptors."""
    if not isinstance(objectives, list) or not objectives:
        raise ValueError("objectives must be a non-empty list")
    if constraints is None:
        constraints = []
    if not isinstance(constraints, list):
        raise ValueError("constraints must be a list")

    obj_items = []
    for i, raw in enumerate(objectives):
        if not isinstance(raw, dict):
            raise ValueError(f"objectives[{i}] must be a dict")
        expr = str(raw.get("expr") or "").strip()
        if not expr:
            raise ValueError(f"objectives[{i}].expr cannot be empty")
        direction = str(raw.get("direction") or "").strip().lower()
        if direction not in _ALLOWED_DIRECTIONS:
            raise ValueError(f"objectives[{i}].direction must be minimize/maximize, got {direction!r}")
        weight = oj.objective_weight(raw.get("weight", 1.0))
        item = dict(raw)
        item["expr"] = expr
        item["direction"] = direction
        item["weight"] = weight
        item["_sign"] = 1.0 if direction == "minimize" else -1.0
        item["_id"] = f"obj{i}"
        item["_band"] = (
            _normalize_band_strict(raw["band"], f"objectives[{i}].band")
            if raw.get("band") is not None else global_band
        )
        item["_at_hz"] = _resolve_at_hz(raw, item["_band"])
        kind = raw.get("kind")
        if not kind:
            if item["_at_hz"] is not None:
                kind = "value_at"
            else:
                kind = "max_in_band" if direction == "minimize" else "min_in_band"
        if kind not in design_metrics.KINDS:
            raise ValueError(f"objectives[{i}].kind must be one of {design_metrics.KINDS}, got {kind!r}")
        item["_kind"] = kind
        obj_items.append(item)

    con_items = []
    for j, raw in enumerate(constraints):
        if not isinstance(raw, dict):
            raise ValueError(f"constraints[{j}] must be a dict")
        expr = str(raw.get("expr") or "").strip()
        if not expr:
            raise ValueError(f"constraints[{j}].expr cannot be empty")
        op = str(raw.get("op") or "").strip()
        if op not in _ALLOWED_OPS:
            raise ValueError(f"constraints[{j}].op must be one of {_ALLOWED_OPS}, got {op!r}")
        if not _is_number(raw.get("value")):
            raise ValueError(f"constraints[{j}].value must be a finite number")
        val = float(raw["value"])
        item = dict(raw)
        item["expr"] = expr
        item["op"] = op
        item["value"] = val
        item["_id"] = f"con{j}"
        item["_band"] = (
            _normalize_band_strict(raw["band"], f"constraints[{j}].band")
            if raw.get("band") is not None else global_band
        )
        item["_at_hz"] = _resolve_at_hz(raw, item["_band"])
        kind = raw.get("kind")
        if not kind:
            if item["_at_hz"] is not None:
                kind = "value_at"
            else:
                kind = "min_in_band" if op in (">=", ">") else "max_in_band"
        if kind not in design_metrics.KINDS:
            raise ValueError(f"constraints[{j}].kind must be one of {design_metrics.KINDS}, got {kind!r}")
        item["_kind"] = kind
        con_items.append(item)

    return obj_items, con_items


def _extract_expr_batch(S_batch, expr: str, stab_cache: dict):
    """Extract ``(N, F)`` real float array for ``expr`` from ``S_batch (N, F, P, P)``."""
    np = linsolve._np()
    key = expr.strip()
    n_ports = S_batch.shape[-1]

    m = _EXPR_SPARAM_RE.match(key)
    if m:
        fn = m.group(1).lower()
        i, j = int(m.group(2)), int(m.group(3))
        if not (1 <= i <= n_ports and 1 <= j <= n_ports):
            return None
        val = S_batch[:, :, i - 1, j - 1]
        with np.errstate(divide="ignore", invalid="ignore"):
            if fn == "db":
                mag = np.abs(val)
                out = 20.0 * np.log10(np.maximum(mag, 1e-15))
                out = np.where(np.isfinite(val), out, np.nan)
                return out
            if fn == "mag":
                return np.abs(val)
            if fn == "phase":
                return np.degrees(np.angle(val))
            if fn == "real":
                return np.real(val)
            if fn == "imag":
                return np.imag(val)

    if key in ("K", "delta_abs", "mu") and n_ports == 2:
        if "stab" not in stab_cache:
            stab_cache["stab"] = linsolve.stability(S_batch)
        return np.real(stab_cache["stab"][key])

    return None


def _eval_item_batch(arr, freqs_hz, item: dict):
    """Evaluate one objective/constraint metric across N candidates -> ``(N,)`` float."""
    np = linsolve._np()
    n = arr.shape[0]
    kind = item["_kind"]

    if kind == "value_at":
        target_hz = item["_at_hz"]
        if target_hz is None or target_hz < freqs_hz[0] or target_hz > freqs_hz[-1]:
            return np.full(n, np.nan, dtype=float)
        idx = int(np.searchsorted(freqs_hz, target_hz))
        if idx < len(freqs_hz) and abs(freqs_hz[idx] - target_hz) <= 1e-12 * max(1.0, target_hz):
            return arr[:, idx].astype(float, copy=False)
        if idx == 0:
            return arr[:, 0].astype(float, copy=False)
        if idx >= len(freqs_hz):
            return arr[:, -1].astype(float, copy=False)
        f0, f1 = freqs_hz[idx - 1], freqs_hz[idx]
        alpha = (target_hz - f0) / (f1 - f0) if f1 > f0 else 0.0
        return (1.0 - alpha) * arr[:, idx - 1] + alpha * arr[:, idx]

    band = item["_band"]
    mask = (freqs_hz >= band["start_hz"] - 1e-9 * band["start_hz"]) & (
        freqs_hz <= band["stop_hz"] + 1e-9 * band["stop_hz"]
    )
    if not np.any(mask):
        return np.full(n, np.nan, dtype=float)
    sub = arr[:, mask]

    if kind == "min_in_band":
        has_nan = np.any(~np.isfinite(sub), axis=1)
        with np.errstate(all="ignore"):
            vals = np.min(sub, axis=1)
        return np.where(has_nan, np.nan, vals)
    if kind == "max_in_band":
        has_nan = np.any(~np.isfinite(sub), axis=1)
        with np.errstate(all="ignore"):
            vals = np.max(sub, axis=1)
        return np.where(has_nan, np.nan, vals)
    if kind == "mean_in_band":
        with np.errstate(all="ignore"):
            return np.nanmean(sub, axis=1)
    if kind == "flatness_in_band":
        has_nan = np.any(~np.isfinite(sub), axis=1)
        with np.errstate(all="ignore"):
            vals = np.max(sub, axis=1) - np.min(sub, axis=1)
        return np.where(has_nan, np.nan, vals)
    if kind == "bandwidth_above":
        threshold = item.get("threshold")
        if threshold is None:
            return np.full(n, np.nan, dtype=float)
        thr = float(threshold)
        fs = freqs_hz[mask]
        scale = design_job.freq_scale(band.get("unit") or "Hz") or 1.0
        out = np.zeros(n, dtype=float)
        above = sub >= thr
        for k in range(n):
            row = above[k]
            best_w = 0.0
            start_i = None
            for i_pt, flag in enumerate(row):
                if flag and start_i is None:
                    start_i = i_pt
                elif not flag and start_i is not None:
                    w = fs[i_pt - 1] - fs[start_i]
                    if w > best_w:
                        best_w = w
                    start_i = None
            if start_i is not None:
                w = fs[-1] - fs[start_i]
                if w > best_w:
                    best_w = w
            out[k] = best_w / scale
        return out

    return np.full(n, np.nan, dtype=float)


def _score_batch(S_batch, freqs_hz, obj_items: list[dict], con_items: list[dict]):
    """Vectorized scoring for N candidates.

    Returns ``(objectives (N,), feasible (N,), max_viol (N,), total_viol (N,))``.
    """
    np = linsolve._np()
    n = S_batch.shape[0]
    stab_cache: dict = {}
    expr_cache: dict = {}

    def get_arr(expr: str):
        if expr not in expr_cache:
            expr_cache[expr] = _extract_expr_batch(S_batch, expr, stab_cache)
        return expr_cache[expr]

    obj_score = np.zeros(n, dtype=float)
    obj_valid = np.ones(n, dtype=bool)
    for item in obj_items:
        arr = get_arr(item["expr"])
        if arr is None:
            obj_valid[:] = False
            continue
        vals = _eval_item_batch(arr, freqs_hz, item)
        finite = np.isfinite(vals)
        obj_valid &= finite
        obj_score += np.where(finite, item["weight"] * item["_sign"] * vals, 0.0)
    obj_score = np.where(obj_valid, obj_score, np.inf)

    feasible = obj_valid.copy()
    max_viol = np.zeros(n, dtype=float)
    total_viol = np.zeros(n, dtype=float)

    for item in con_items:
        arr = get_arr(item["expr"])
        if arr is None:
            feasible[:] = False
            max_viol = np.maximum(max_viol, _UNVERIFIABLE_VIOLATION)
            total_viol += _UNVERIFIABLE_VIOLATION
            continue
        vals = _eval_item_batch(arr, freqs_hz, item)
        finite = np.isfinite(vals)
        target = item["value"]
        scale = max(abs(target), 1.0)
        op = item["op"]
        if op == ">=":
            ok_mask = finite & (vals >= target)
            viol = np.where(finite, np.maximum(0.0, (target - vals) / scale), _UNVERIFIABLE_VIOLATION)
        elif op == ">":
            ok_mask = finite & (vals > target)
            viol = np.where(
                finite,
                np.where(vals > target, 0.0, np.maximum(_MIN_VIOLATION, (target - vals) / scale)),
                _UNVERIFIABLE_VIOLATION,
            )
        elif op == "<=":
            ok_mask = finite & (vals <= target)
            viol = np.where(finite, np.maximum(0.0, (vals - target) / scale), _UNVERIFIABLE_VIOLATION)
        elif op == "<":
            ok_mask = finite & (vals < target)
            viol = np.where(
                finite,
                np.where(vals < target, 0.0, np.maximum(_MIN_VIOLATION, (vals - target) / scale)),
                _UNVERIFIABLE_VIOLATION,
            )
        else:  # "=="
            tol = 1e-9 * scale
            ok_mask = finite & (np.abs(vals - target) <= tol)
            viol = np.where(finite, np.abs(vals - target) / scale, _UNVERIFIABLE_VIOLATION)

        feasible &= ok_mask
        max_viol = np.maximum(max_viol, viol)
        total_viol += viol

    return obj_score, feasible, max_viol, total_viol


def _exact_verify_candidate(ir: dict, freqs_hz, obj_items: list[dict], con_items: list[dict]):
    """Run exact linsolve.solve + design_metrics.evaluate on the final candidate."""
    res = linsolve.solve(ir, freqs_hz, on_singular="nan")
    traces = design_metrics.normalize_traces(linsolve.to_traces(res))

    metrics_out = []
    obj_score = 0.0
    obj_valid = True
    for item in obj_items:
        mspec = {
            "id": item["_id"],
            "expr": item["expr"],
            "kind": item["_kind"],
        }
        for k in oj.METRIC_HINT_KEYS:
            if k in item and item[k] is not None and k != "band":
                mspec[k] = item[k]
        ev = design_metrics.evaluate(traces, [mspec], band=item["_band"])
        r = ev["results"][0]
        actual = r.get("actual")
        if actual is None or not _is_number(actual):
            obj_valid = False
        else:
            obj_score += item["weight"] * item["_sign"] * float(actual)
        metrics_out.append({
            "role": "objective",
            "id": item["_id"],
            "expr": item["expr"],
            "kind": item["_kind"],
            "direction": item["direction"],
            "weight": item["weight"],
            "actual": round(float(actual), 4) if _is_number(actual) else None,
            "at_hz": r.get("at_hz"),
            "unit": r.get("unit") or "",
        })

    feasible = obj_valid
    max_viol = 0.0
    total_viol = 0.0
    for item in con_items:
        mspec = {
            "id": item["_id"],
            "expr": item["expr"],
            "kind": item["_kind"],
            "target": item["value"],
            "comparator": item["op"],
        }
        for k in oj.METRIC_HINT_KEYS:
            if k in item and item[k] is not None and k != "band":
                mspec[k] = item[k]
        ev = design_metrics.evaluate(traces, [mspec], band=item["_band"])
        r = ev["results"][0]
        actual = r.get("actual")
        if actual is None or not _is_number(actual):
            passed = False
            viol = _UNVERIFIABLE_VIOLATION
        else:
            actual_f = float(actual)
            target = item["value"]
            scale = max(abs(target), 1.0)
            op = item["op"]
            if op == ">=":
                passed = actual_f >= target
                viol = max(0.0, (target - actual_f) / scale)
            elif op == ">":
                passed = actual_f > target
                viol = 0.0 if passed else max(_MIN_VIOLATION, (target - actual_f) / scale)
            elif op == "<=":
                passed = actual_f <= target
                viol = max(0.0, (actual_f - target) / scale)
            elif op == "<":
                passed = actual_f < target
                viol = 0.0 if passed else max(_MIN_VIOLATION, (actual_f - target) / scale)
            else:
                passed = abs(actual_f - target) <= 1e-9 * scale
                viol = 0.0 if passed else abs(actual_f - target) / scale
        feasible = feasible and passed
        max_viol = max(max_viol, viol)
        total_viol += viol
        metrics_out.append({
            "role": "constraint",
            "id": item["_id"],
            "expr": item["expr"],
            "kind": item["_kind"],
            "op": item["op"],
            "target": item["value"],
            "actual": round(float(actual), 4) if _is_number(actual) else None,
            "at_hz": r.get("at_hz"),
            "unit": r.get("unit") or "",
            "pass": bool(passed),
            "violation": round(float(viol), 6),
        })

    return {
        "feasible": bool(feasible),
        "objective": round(float(obj_score), 6) if obj_valid else None,
        "max_violation": round(float(max_viol), 6),
        "total_violation": round(float(total_viol), 6),
        "metrics": metrics_out,
    }


# ---------------------------------------------------------------------------
# Per-Topology & Cascaded Vectorized Search
# ---------------------------------------------------------------------------

_PURE_SERIES_1EL = frozenset({"series_R", "series_L", "series_C", "dc_block"})
_PURE_SHUNT_1EL = frozenset({"shunt_R", "shunt_L", "shunt_C"})
_TRIVIAL_SELF_CASCADE_IDS = _PURE_SERIES_1EL | _PURE_SHUNT_1EL


def _collect_seed_vectors(entry: dict, var_names: list[str], var_specs: dict,
                          global_band: dict, items: list[dict],
                          source_z0: float, load_z0: float) -> list[list[float]]:
    """Collect valid seed points (in natural variable units) + default point."""
    points: list[list[float]] = []
    seen = set()

    def add_dict(vals: dict):
        vec = []
        for name in var_names:
            spec = var_specs[name]
            v = float(vals.get(name, spec["default"]))
            lo, hi = float(spec["min"]), float(spec["max"])
            if not math.isfinite(v):
                return
            v = min(max(v, lo), hi)
            vec.append(v)
        key = tuple(round(x, 8) for x in vec)
        if key not in seen:
            seen.add(key)
            points.append(vec)

    # Always include topology default
    add_dict({})

    # Candidate frequencies for closed-form seeds (point targets & sub-band centers first)
    f_lo = global_band["start_hz"]
    f_hi = global_band["stop_hz"]
    f_geo = math.sqrt(f_lo * f_hi)
    f_mid = 0.5 * (f_lo + f_hi)
    cand_freqs: list[float] = []

    def add_freq(val: float):
        if val > 0 and math.isfinite(val):
            if all(abs(val - prev) > 0.005 * max(val, prev) for prev in cand_freqs):
                cand_freqs.append(val)

    for it in items:
        if it.get("_at_hz") is not None:
            add_freq(float(it["_at_hz"]))
    for it in items:
        b = it.get("_band")
        if b:
            add_freq(math.sqrt(b["start_hz"] * b["stop_hz"]))
    for f_rep in (f_geo, f_mid, f_lo, f_hi):
        add_freq(f_rep)

    # Also include geometric midpoints between sub-band edges (e.g. passband/stopband transition)
    edges = sorted({b["start_hz"] for b in [it["_band"] for it in items] if b} |
                   {b["stop_hz"] for b in [it["_band"] for it in items] if b})
    for a, b in zip(edges, edges[1:]):
        if a > 0 and b > a:
            add_freq(math.sqrt(a * b))

    seeds = entry.get("seeds") or []
    for seed in seeds:
        sid = seed["id"]
        when = set(seed.get("when") or [])
        zch_trials = (source_z0, 3.0 * source_z0, 0.35 * source_z0) if "Zch" in when else (source_z0,)
        adb_trials = (3.0, 6.0, 10.0) if "A_dB" in when else (6.0,)
        freq_trials = cand_freqs if (when & {"f0", "fc", "f_low"}) else [f_geo]

        for f_try in freq_trials:
            for zch_try in zch_trials:
                for adb_try in adb_trials:
                    ctx = {
                        "f0": f_try,
                        "fc": f_try,
                        "f_low": f_lo,
                        "Z0": source_z0,
                        "Zch": zch_try,
                        "Zs": source_z0,
                        "ZL": load_z0,
                        "Q": 2.0,
                        "A_dB": adb_try,
                        "Rdc": source_z0,
                    }
                    try:
                        vals = topology_lib.seed_values(entry, sid, context=ctx)
                    except topology_lib.TopologyError:
                        continue
                    add_dict(vals)

    return points


def _collect_combo_seed_vectors(
    stage_entries: list[dict],
    var_names: list[str],
    var_specs: dict,
    stage_best_vals: list,
    global_band: dict,
    items: list[dict],
    source_z0: float,
    load_z0: float,
    max_seeds: int,
) -> list[list[float]]:
    """Build combined Stage-1 + closed-form seed vectors for an N-stage cascade."""
    n_stages = len(stage_entries)
    specs_per = [entry.get("variables") or {} for entry in stage_entries]
    names_per = [sorted(specs.keys()) for specs in specs_per]
    prefixes = [f"s{k}_" for k in range(1, n_stages + 1)]

    seeds_per = [
        _collect_seed_vectors(
            stage_entries[i], names_per[i], specs_per[i],
            global_band, items, source_z0, load_z0,
        ) if names_per[i] else [[]]
        for i in range(n_stages)
    ]

    def vec_to_dict(names: list[str], vec: list[float], prefix: str) -> dict[str, float]:
        return {prefix + n: float(v) for n, v in zip(names, vec)}

    def best_to_dict(vals, specs: dict, prefix: str) -> dict[str, float]:
        out: dict[str, float] = {}
        for n, sp in specs.items():
            raw = (vals or {}).get(n, sp["default"])
            lo, hi = float(sp["min"]), float(sp["max"])
            out[prefix + n] = min(max(float(raw), lo), hi)
        return out

    best_dicts = [
        best_to_dict(
            stage_best_vals[i] if i < len(stage_best_vals) else None,
            specs_per[i], prefixes[i],
        )
        for i in range(n_stages)
    ]
    seed_dicts = [
        [vec_to_dict(names_per[i], v, prefixes[i]) for v in seeds_per[i]]
        for i in range(n_stages)
    ]

    points: list[list[float]] = []
    seen = set()

    def add_merged(parts: list) -> bool:
        if len(points) >= max_seeds:
            return False
        merged = {}
        for part in parts:
            merged.update(part)
        vec = []
        for name in var_names:
            spec = var_specs[name]
            v = float(merged.get(name, spec["default"]))
            lo, hi = float(spec["min"]), float(spec["max"])
            if not math.isfinite(v):
                return True
            vec.append(min(max(v, lo), hi))
        key = tuple(round(x, 8) for x in vec)
        if key not in seen:
            seen.add(key)
            points.append(vec)
        return len(points) < max_seeds

    def parts_with(override: dict[int, dict]) -> list:
        return [override.get(i, best_dicts[i]) for i in range(n_stages)]

    # Priority 1: Stage-1 best of every stage combined
    add_merged(list(best_dicts))

    # Priority 2: all stages at best except one, varied over its closed-form seeds
    # （从最后一级往前扫，保持与旧 2-stage 行为一致的优先顺序）
    for i in range(n_stages - 1, -1, -1):
        for sd in seed_dicts[i][:10]:
            if not add_merged(parts_with({i: sd})):
                return points

    # Priority 3: Cross-product of closed-form seeds per stage pair (non-default first)
    non_def = [sd[1:] + sd[:1] for sd in seed_dicts]
    for i in range(n_stages):
        for j in range(i + 1, n_stages):
            for da in non_def[i][:8]:
                for db in non_def[j][:8]:
                    if not add_merged(parts_with({i: da, j: db})):
                        return points

    return points


def _to_strategy_matrix(nat_points: list[list[float]], is_log: list[bool]):
    np = linsolve._np()
    arr = np.asarray(nat_points, dtype=float)
    out = arr.copy()
    for d, log_flag in enumerate(is_log):
        if log_flag:
            out[:, d] = np.log10(np.maximum(arr[:, d], 1e-300))
    return out


def _from_strategy_matrix(strat_mat, is_log: list[bool]):
    np = linsolve._np()
    out = strat_mat.copy()
    for d, log_flag in enumerate(is_log):
        if log_flag:
            out[:, d] = np.power(10.0, strat_mat[:, d])
    return out


def _lhs_samples(n: int, bounds: list[tuple[float, float]], rng):
    """Stratified Latin Hypercube samples in strategy space -> ``(n, D)``."""
    np = linsolve._np()
    dims = len(bounds)
    if n <= 0 or dims == 0:
        return np.empty((0, dims), dtype=float)
    mat = np.empty((n, dims), dtype=float)
    for d, (lo, hi) in enumerate(bounds):
        perm = rng.permutation(n)
        u = (perm + rng.random(n)) / float(n)
        mat[:, d] = lo + u * (hi - lo)
    return mat


def _matrix_to_overrides(nat_mat, var_names: list[str],
                         bindings: dict[str, list[tuple[str, str, float]]]) -> list[dict]:
    n = nat_mat.shape[0]
    overrides_list = []
    for i in range(n):
        ov: dict[str, dict[str, float]] = {}
        row = nat_mat[i]
        for d, vname in enumerate(var_names):
            val = float(row[d])
            for eid, pkey, factor in bindings.get(vname, ()):
                ov.setdefault(eid, {})[pkey] = val * factor
        overrides_list.append(ov)
    return overrides_list


def _rank_indices_in_batch(obj, feas, max_v, tot_v):
    """Return sorted candidate indices: feasible first, then lower obj / lower violation."""
    n = len(obj)
    order = sorted(
        range(n),
        key=lambda i: (
            0 if feas[i] else 1,
            float(obj[i]) if feas[i] else float(max_v[i]),
            0.0 if feas[i] else float(tot_v[i]),
            float(obj[i]),
        ),
    )
    return order


def _optimize_parameterized_ir(
    base_ir: dict,
    var_names: list[str],
    var_specs: dict,
    bindings: dict[str, list[tuple[str, str, float]]],
    seed_nat: list[list[float]],
    freqs_hz,
    obj_items: list[dict],
    con_items: list[dict],
    *,
    instantiate_fn,
    n_samples: int,
    refine_rounds: int,
    tolerance_pct: float,
    snap_series: str | None,
    rng,
) -> tuple[dict, int]:
    """Shared vectorized LHS + split-box local refinement + exact verify + sensitivity."""
    np = linsolve._np()
    total_evals = 0

    if not var_names:
        exact = _exact_verify_candidate(base_ir, freqs_hz, obj_items, con_items)
        total_evals += 1
        return {
            "exact": exact,
            "values": {},
            "units": {},
            "sensitivity": None,
            "snapped": False,
            "snap_series": None,
            "ir": base_ir,
        }, total_evals

    is_log = [bool(var_specs[n].get("log")) for n in var_names]
    bounds = []
    for name, log_flag in zip(var_names, is_log):
        lo, hi = float(var_specs[name]["min"]), float(var_specs[name]["max"])
        if log_flag:
            bounds.append((math.log10(lo), math.log10(hi)))
        else:
            bounds.append((lo, hi))
    lo_arr = np.array([b[0] for b in bounds], dtype=float)
    hi_arr = np.array([b[1] for b in bounds], dtype=float)
    span_arr = hi_arr - lo_arr
    # 对数维往返 10**log10(x) 会落到边界外一两个 ulp（如 0.05 → 0.049999999999999996），
    # 实例化时被条目的变量范围检查拒绝（此前被静默吞掉，失败清单上线后暴露）。
    # 精确的上下界直接取自条目本身（自然单位），出对数空间后夹一次。
    spec_lo = np.array([float(var_specs[n]["min"]) for n in var_names], dtype=float)
    spec_hi = np.array([float(var_specs[n]["max"]) for n in var_names], dtype=float)

    # Round 0: seeds + LHS
    max_seed_keep = max(8, n_samples // 2)
    trimmed_seeds = seed_nat[:max_seed_keep] if seed_nat else []
    seed_strat = (
        _to_strategy_matrix(trimmed_seeds, is_log)
        if trimmed_seeds else np.empty((0, len(var_names)))
    )
    n_lhs = max(1, n_samples - len(seed_strat))
    lhs_strat = _lhs_samples(n_lhs, bounds, rng)
    pool_strat = np.vstack([seed_strat, lhs_strat]) if len(seed_strat) else lhs_strat

    pool_nat = np.clip(_from_strategy_matrix(pool_strat, is_log), spec_lo, spec_hi)
    overrides = _matrix_to_overrides(pool_nat, var_names, bindings)
    S_batch = linsolve.solve_batch(base_ir, freqs_hz, overrides)
    total_evals += len(overrides)

    pool_obj, pool_feas, pool_maxv, pool_totv = _score_batch(
        S_batch, freqs_hz, obj_items, con_items
    )

    # Local refinement rounds around top-8 elites with split medium + tight boxes
    n_refine = max(32, min(n_samples, max(64, n_samples // 2)))
    n_med = (n_refine * 3) // 5
    n_fine = n_refine - n_med
    for r in range(1, refine_rounds + 1):
        order = _rank_indices_in_batch(pool_obj, pool_feas, pool_maxv, pool_totv)
        elites = pool_strat[order[: min(8, len(order))]]
        n_elites = len(elites)
        half_w_med = 0.5 * (0.35 ** r) * span_arr
        half_w_fine = 0.12 * (0.35 ** r) * span_arr

        centers_med = elites[np.arange(n_med) % n_elites]
        noise_med = rng.uniform(-1.0, 1.0, size=(n_med, len(var_names))) * half_w_med
        centers_fine = elites[np.arange(n_fine) % n_elites]
        noise_fine = rng.uniform(-1.0, 1.0, size=(n_fine, len(var_names))) * half_w_fine

        cand_strat = np.clip(
            np.vstack([centers_med + noise_med, centers_fine + noise_fine]),
            lo_arr,
            hi_arr,
        )
        cand_nat = np.clip(_from_strategy_matrix(cand_strat, is_log), spec_lo, spec_hi)
        ov_r = _matrix_to_overrides(cand_nat, var_names, bindings)
        S_r = linsolve.solve_batch(base_ir, freqs_hz, ov_r)
        total_evals += len(ov_r)
        obj_r, feas_r, maxv_r, totv_r = _score_batch(S_r, freqs_hz, obj_items, con_items)

        pool_strat = np.vstack([pool_strat, cand_strat])
        pool_nat = np.vstack([pool_nat, cand_nat])
        pool_obj = np.concatenate([pool_obj, obj_r])
        pool_feas = np.concatenate([pool_feas, feas_r])
        pool_maxv = np.concatenate([pool_maxv, maxv_r])
        pool_totv = np.concatenate([pool_totv, totv_r])

    order_final = _rank_indices_in_batch(pool_obj, pool_feas, pool_maxv, pool_totv)

    def _eval_and_check_sensitivity(idx: int):
        nonlocal total_evals
        vals = {name: float(pool_nat[idx, d]) for d, name in enumerate(var_names)}
        snapped_flag = False
        series_used = None
        if snap_series:
            vals = _snap_values_by_specs(var_specs, vals, snap_series)
            snapped_flag = True
            series_used = snap_series.upper()
        ir_cand = instantiate_fn(vals)
        ex = _exact_verify_candidate(ir_cand, freqs_hz, obj_items, con_items)
        total_evals += 1

        sens = None
        if tolerance_pct > 0:
            tol = tolerance_pct / 100.0
            base_vec = np.array([vals[n] for n in var_names], dtype=float)
            nat_lo = np.array([float(var_specs[n]["min"]) for n in var_names], dtype=float)
            nat_hi = np.array([float(var_specs[n]["max"]) for n in var_names], dtype=float)
            factors = 1.0 + rng.uniform(-tol, tol, size=(_SENSITIVITY_TRIALS, len(var_names)))
            pert_nat = np.clip(base_vec[None, :] * factors, nat_lo[None, :], nat_hi[None, :])
            pert_ov = _matrix_to_overrides(pert_nat, var_names, bindings)
            S_pert = linsolve.solve_batch(base_ir, freqs_hz, pert_ov)
            total_evals += len(pert_ov)
            p_obj, p_feas, p_maxv, _p_totv = _score_batch(S_pert, freqs_hz, obj_items, con_items)
            pass_rate = float(np.mean(p_feas))
            finite_obj = p_obj[np.isfinite(p_obj)]
            worst_obj = round(float(np.max(finite_obj)), 6) if finite_obj.size else None
            sens = {
                "tolerance_pct": float(tolerance_pct),
                "n_trials": _SENSITIVITY_TRIALS,
                "robust_pass_rate": round(pass_rate, 4),
                "worst_objective": worst_obj,
                "worst_max_violation": round(float(np.max(p_maxv)), 6),
            }
        return vals, snapped_flag, series_used, ir_cand, ex, sens

    best_values, snapped, used_series, best_ir, exact, sensitivity = _eval_and_check_sensitivity(
        order_final[0]
    )

    # Yield-aware design centering: if the top feasible point sits on a constraint cliff
    # (robust_pass_rate < 1.0), test up to 3 interior feasible points from the pool.
    if (
        exact["feasible"]
        and sensitivity is not None
        and sensitivity["robust_pass_rate"] < 1.0
    ):
        feas_order = [i for i in order_final if pool_feas[i]]
        if len(feas_order) > 1:
            probe_positions = sorted({
                min(len(feas_order) - 1, max(1, int(round(frac * (len(feas_order) - 1)))))
                for frac in (0.25, 0.55, 0.85)
            })
            best_rpr = sensitivity["robust_pass_rate"]
            best_obj = exact["objective"] if exact["objective"] is not None else math.inf
            for pos in probe_positions:
                cand_idx = feas_order[pos]
                c_vals, c_snap, c_ser, c_ir, c_ex, c_sens = _eval_and_check_sensitivity(cand_idx)
                if not c_ex["feasible"] or c_sens is None:
                    continue
                c_rpr = c_sens["robust_pass_rate"]
                c_obj = c_ex["objective"] if c_ex["objective"] is not None else math.inf
                if (c_rpr > best_rpr) or (c_rpr == best_rpr and c_obj < best_obj):
                    best_values, snapped, used_series, best_ir, exact, sensitivity = (
                        c_vals, c_snap, c_ser, c_ir, c_ex, c_sens
                    )
                    best_rpr = c_rpr
                    best_obj = c_obj
                    if best_rpr >= 1.0:
                        break

    units = {name: var_specs[name]["unit"] for name in var_names}
    clean_values = {name: round(float(best_values[name]), 6) for name in var_names}

    return {
        "exact": exact,
        "values": clean_values,
        "units": units,
        "sensitivity": sensitivity,
        "snapped": snapped,
        "snap_series": used_series,
        "ir": best_ir,
    }, total_evals


def _search_single_topology(
    entry: dict,
    freqs_hz,
    global_band: dict,
    obj_items: list[dict],
    con_items: list[dict],
    *,
    source_z0: float,
    load_z0: float,
    n_samples: int,
    refine_rounds: int,
    tolerance_pct: float,
    snap_series: str | None,
    load_spec: dict | None,
    rng,
) -> tuple[dict, int]:
    """Optimize one topology via batched LHS + multi-round local refinement."""
    var_specs = entry.get("variables") or {}
    var_names = sorted(var_specs.keys())
    bindings = _var_bindings(entry)

    base_ir = topology_lib.instantiate(entry)
    base_ir = _apply_port_z0(base_ir, source_z0, load_z0)
    if load_spec:
        base_ir = _attach_fixed_load(base_ir, load_spec)

    seed_nat = (
        _collect_seed_vectors(
            entry, var_names, var_specs, global_band, obj_items + con_items, source_z0, load_z0
        )
        if var_names else []
    )

    def _inst(vals: dict) -> dict:
        ir = _apply_port_z0(topology_lib.instantiate(entry, vals), source_z0, load_z0)
        return _attach_fixed_load(ir, load_spec) if load_spec else ir

    res, total_evals = _optimize_parameterized_ir(
        base_ir,
        var_names,
        var_specs,
        bindings,
        seed_nat,
        freqs_hz,
        obj_items,
        con_items,
        instantiate_fn=_inst,
        n_samples=n_samples,
        refine_rounds=refine_rounds,
        tolerance_pct=tolerance_pct,
        snap_series=snap_series,
        rng=rng,
    )
    exact = res["exact"]
    cand = {
        "topology_id": entry["id"],
        "name": entry["name"],
        "class": entry["class"],
        "is_combination": False,
        "n_elements": topology_lib.element_count(entry),
        "n_series": topology_lib.series_count(entry),
        "feasible": exact["feasible"],
        "objective": exact["objective"],
        "max_violation": exact["max_violation"],
        "total_violation": exact["total_violation"],
        "metrics": exact["metrics"],
        "values": res["values"],
        "units": res["units"],
        "sensitivity": res["sensitivity"],
        "snapped": res["snapped"],
        "snap_series": res["snap_series"],
        "ir": res["ir"],
        "ads_build": copy.deepcopy(entry.get("ads_build")),
    }
    return cand, total_evals


def _search_cascaded_topology(
    stage_entries: list[dict],
    stage_best_vals: list,
    freqs_hz,
    global_band: dict,
    obj_items: list[dict],
    con_items: list[dict],
    *,
    source_z0: float,
    load_z0: float,
    n_samples: int,
    refine_rounds: int,
    tolerance_pct: float,
    snap_series: str | None,
    load_spec: dict | None,
    rng,
) -> tuple[dict, int]:
    """Jointly optimize an N-stage (>=2) cascaded topology in a single vectorized solve."""
    entries = list(stage_entries)
    n_stages = len(entries)
    if n_stages < 2:
        raise ValueError("_search_cascaded_topology requires at least 2 stages")
    best_vals = list(stage_best_vals) + [None] * (n_stages - len(stage_best_vals))

    base_ir, merged_meta = cascade_topologies(entries)
    base_ir = _apply_port_z0(base_ir, source_z0, load_z0)
    if load_spec:
        base_ir = _attach_fixed_load(base_ir, load_spec)

    var_names = sorted(merged_meta.keys())
    bindings: dict[str, list[tuple[str, str, float]]] = {
        vname: [
            (b["element_id"], b["param"], float(b["si_factor"]))
            for b in (meta.get("bindings") or [])
        ]
        for vname, meta in merged_meta.items()
    }

    max_seeds = max(16, n_samples // 2)
    seed_nat = (
        _collect_combo_seed_vectors(
            entries,
            var_names,
            merged_meta,
            best_vals,
            global_band,
            obj_items + con_items,
            source_z0,
            load_z0,
            max_seeds=max_seeds,
        )
        if var_names else []
    )

    stage_prefixes = [f"s{k}_" for k in range(1, n_stages + 1)]

    def _inst(vals: dict) -> dict:
        stage_vals = [
            {k[len(pfx):]: v for k, v in vals.items() if k.startswith(pfx)}
            for pfx in stage_prefixes
        ]
        ir_c, _ = cascade_topologies(entries, stage_vals)
        ir_c = _apply_port_z0(ir_c, source_z0, load_z0)
        return _attach_fixed_load(ir_c, load_spec) if load_spec else ir_c

    res, total_evals = _optimize_parameterized_ir(
        base_ir,
        var_names,
        merged_meta,
        bindings,
        seed_nat,
        freqs_hz,
        obj_items,
        con_items,
        instantiate_fn=_inst,
        n_samples=n_samples,
        refine_rounds=refine_rounds,
        tolerance_pct=tolerance_pct,
        snap_series=snap_series,
        rng=rng,
    )
    exact = res["exact"]
    cand = {
        "topology_id": " + ".join(entry["id"] for entry in entries),
        "name": " + ".join(entry["name"] for entry in entries),
        "class": "+".join(entry["class"] for entry in entries),
        "is_combination": True,
        "stages": [entry["id"] for entry in entries],
        "n_elements": sum(topology_lib.element_count(entry) for entry in entries),
        "n_series": sum((topology_lib.series_count(entry) or 0) for entry in entries),
        "feasible": exact["feasible"],
        "objective": exact["objective"],
        "max_violation": exact["max_violation"],
        "total_violation": exact["total_violation"],
        "metrics": exact["metrics"],
        "values": res["values"],
        "units": res["units"],
        "sensitivity": res["sensitivity"],
        "snapped": res["snapped"],
        "snap_series": res["snap_series"],
        "ir": res["ir"],
        "ads_build": _merge_ads_build(entries),
    }
    return cand, total_evals


# ---------------------------------------------------------------------------
# Persistence (data_root()/design_searches/<search_id>.json)
# ---------------------------------------------------------------------------

def _searches_dir(root: str | None = None) -> str:
    base = root if root is not None else paths.data_root(create=True)
    return os.path.join(base, "design_searches")


def _search_path(search_id: str, root: str | None = None) -> str:
    safe = _SEARCH_ID_BAD_CHARS.sub("_", str(search_id or "")) or "unnamed"
    return os.path.join(_searches_dir(root), safe + ".json")


def _atomic_write_json(path: str, data: dict) -> None:
    tmp = path + ".tmp"
    last_exc: Exception | None = None
    for attempt in range(10):
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, indent=1)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
            return
        except PermissionError as exc:
            last_exc = exc
            time.sleep(0.01 * (attempt + 1))
    raise last_exc  # type: ignore[misc]


def _save_search_record(record: dict, root: str | None = None) -> str:
    directory = _searches_dir(root)
    os.makedirs(directory, exist_ok=True)
    path = _search_path(record["search_id"], root)
    with _IO_LOCK:
        _atomic_write_json(path, record)
    return path


def load_search_result(search_id: str, root: str | None = None) -> dict | None:
    """Load persisted design search record by ``search_id``; returns None if missing."""
    if not isinstance(search_id, str) or not search_id.strip():
        return None
    base = root if root is not None else paths.data_root(create=False)
    path = _search_path(search_id.strip(), base)
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except (FileNotFoundError, OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None


def get_search_candidate(search_id: str, rank: int = 1, root: str | None = None) -> dict | None:
    """Return full persisted candidate dict for ``search_id`` and 1-based ``rank``."""
    record = load_search_result(search_id, root=root)
    if record is None:
        return None
    if isinstance(rank, bool) or not isinstance(rank, int) or rank < 1:
        return None
    candidates = record.get("candidates") or []
    for cand in candidates:
        if cand.get("rank") == rank:
            out = copy.deepcopy(cand)
            out["search_id"] = record["search_id"]
            out["analytic_prescreen_only"] = True
            out["ads_verified"] = False
            out["note"] = ANALYTIC_PRESCREEN_NOTE
            return out
    if rank <= len(candidates):
        out = copy.deepcopy(candidates[rank - 1])
        out["search_id"] = record["search_id"]
        out["analytic_prescreen_only"] = True
        out["ads_verified"] = False
        out["note"] = ANALYTIC_PRESCREEN_NOTE
        return out
    return None


# ---------------------------------------------------------------------------
# Handler 4: Mode-1 Design Search Orchestrator
# ---------------------------------------------------------------------------

def _select_topologies(args: dict, lib: dict) -> list[dict]:
    explicit_ids = args.get("topology_ids")
    if explicit_ids is not None:
        if not isinstance(explicit_ids, (list, tuple)) or not explicit_ids:
            raise ValueError("topology_ids must be a non-empty list of topology id strings")
        selected = []
        seen = set()
        for tid in explicit_ids:
            if not isinstance(tid, str) or tid not in lib:
                raise ValueError(f"Unknown topology_id: {tid!r}")
            if tid not in seen:
                seen.add(tid)
                selected.append(lib[tid])
        return selected

    classes = args.get("classes")
    if classes is None and "class" in args:
        classes = args.get("class")
    if isinstance(classes, str):
        classes = [classes]
    include_active = bool(args.get("include_active", False))
    if classes and "amplifier" in classes:
        include_active = True

    search_args: dict = {"ports": args.get("ports", 2)}
    if classes:
        search_args["class"] = list(classes)
    if args.get("tags") is not None:
        search_args["tags"] = args["tags"]
    if args.get("max_elements") is not None:
        search_args["max_elements"] = args["max_elements"]
    if args.get("max_series") is not None:
        search_args["max_series"] = args["max_series"]

    matches = topology_lib.search(search_args, library=lib)
    selected = []
    for m in matches:
        entry = lib[m["id"]]
        if not include_active and (entry["class"] == "amplifier" or entry["id"].startswith("amplifier.")):
            continue
        selected.append(entry)
    return selected


def _select_combination_pairs(
    entries: list[dict],
    single_candidates: list[dict],
    *,
    combo_max_elements: int,
    max_combinations: int,
    source_z0: float,
    load_z0: float,
) -> list[tuple[dict, dict]]:
    """Select complementary, top-scoring 2-stage pairs without N^2 explosion."""
    if max_combinations <= 0 or combo_max_elements < 2:
        return []

    by_id = {e["id"]: e for e in entries if e.get("ports") == 2}
    if not by_id:
        return []

    nel_of = {tid: topology_lib.element_count(e) for tid, e in by_id.items()}

    # Rank 2-port topologies using Stage-1 results first, then remaining entries
    ranked_single = sorted(
        (c for c in single_candidates if c.get("topology_id") in by_id),
        key=_candidate_rank_key,
    )
    ranked_ids: list[str] = [c["topology_id"] for c in ranked_single]
    for tid in by_id:
        if tid not in ranked_ids:
            ranked_ids.append(tid)

    top_by_class: dict[str, list[str]] = {}
    for tid in ranked_ids:
        top_by_class.setdefault(by_id[tid]["class"], []).append(tid)

    pairs: list[tuple[dict, dict]] = []
    seen_pairs: set[tuple[str, str]] = set()
    usage_count: dict[str, int] = {}
    enforce_diversity = len(by_id) >= 6

    def _is_commutative_dup(id_a: str, id_b: str) -> bool:
        if (id_b, id_a) not in seen_pairs:
            return False
        if id_a in _PURE_SERIES_1EL and id_b in _PURE_SERIES_1EL:
            return True
        if id_a in _PURE_SHUNT_1EL and id_b in _PURE_SHUNT_1EL:
            return True
        return False

    def try_add(id_a: str, id_b: str, *, respect_diversity: bool = True) -> bool:
        if len(pairs) >= max_combinations:
            return False
        if id_a not in by_id or id_b not in by_id:
            return False
        if (id_a, id_b) in seen_pairs:
            return False
        if id_a == id_b and id_a in _TRIVIAL_SELF_CASCADE_IDS:
            return False
        if _is_commutative_dup(id_a, id_b):
            return False
        if nel_of[id_a] + nel_of[id_b] > combo_max_elements:
            return False
        if respect_diversity and enforce_diversity:
            cap_a = 5 if by_id[id_a]["class"] == "notch" else 3
            cap_b = 5 if by_id[id_b]["class"] == "notch" else 3
            if usage_count.get(id_a, 0) >= cap_a or usage_count.get(id_b, 0) >= cap_b:
                return False
        seen_pairs.add((id_a, id_b))
        usage_count[id_a] = usage_count.get(id_a, 0) + 1
        usage_count[id_b] = usage_count.get(id_b, 0) + 1
        pairs.append((by_id[id_a], by_id[id_b]))
        return True

    def add_class_pair(cls_a: str, cls_b: str, limit_a: int = 1, limit_b: int = 1,
                       *, allow_same_id: bool = False):
        list_a = top_by_class.get(cls_a) or []
        list_b = top_by_class.get(cls_b) or []
        added_pairs = 0
        max_add = limit_a * limit_b
        for a in list_a:
            added_for_a = 0
            for b in list_b:
                if not allow_same_id and a == b:
                    continue
                if try_add(a, b):
                    added_for_a += 1
                    added_pairs += 1
                    if added_for_a >= limit_b or added_pairs >= max_add or len(pairs) >= max_combinations:
                        break
            if added_pairs >= max_add or len(pairs) >= max_combinations:
                break

    # Complementary RF archetypes in priority order
    # 1. Matching + Notch (passband impedance match + sharp harmonic/interference rejection)
    add_class_pair("matching", "notch", limit_a=2, limit_b=1)
    # 2. Filter + Notch (passband rolloff + sharp transmission zero)
    add_class_pair("filter", "notch", limit_a=1, limit_b=1)
    # 3. Filter + Matching (oriented toward impedance step)
    if load_z0 >= source_z0:
        add_class_pair("filter", "matching", limit_a=1, limit_b=1)
    else:
        add_class_pair("matching", "filter", limit_a=1, limit_b=1)
    # 4. Section + Notch (compact reactive section + notch trap)
    add_class_pair("section", "notch", limit_a=2, limit_b=1)
    # 5. Attenuator + Matching (controlled attenuation + impedance transformation)
    if load_z0 >= source_z0:
        add_class_pair("attenuator", "matching", limit_a=1, limit_b=1)
    else:
        add_class_pair("matching", "attenuator", limit_a=1, limit_b=1)
    # 6. Matching + Section (match + DC block / shunt bias / resonant trap)
    add_class_pair("matching", "section", limit_a=1, limit_b=1)
    # 7. Filter + Filter (e.g. LPF + HPF -> bandpass)
    add_class_pair("filter", "filter", limit_a=2, limit_b=2, allow_same_id=False)
    # 8. Section + Section (2-section reactive ladders / resonators)
    add_class_pair("section", "section", limit_a=2, limit_b=3, allow_same_id=False)
    # 9. Matching + Matching (multi-section broadband matching)
    add_class_pair("matching", "matching", limit_a=2, limit_b=2, allow_same_id=False)
    # 10. Reverse orientation of top matching+notch when source_z0 != load_z0
    if abs(source_z0 - load_z0) > 1e-9:
        add_class_pair("notch", "matching", limit_a=1, limit_b=1)
    # 11. Additional useful cross-class pairings if slots remain
    add_class_pair("attenuator", "notch", limit_a=1, limit_b=1)
    add_class_pair("attenuator", "filter", limit_a=1, limit_b=1)
    add_class_pair("interstage", "matching", limit_a=1, limit_b=1)
    add_class_pair("interstage", "notch", limit_a=1, limit_b=1)

    # Fallback for restricted/small candidate pools (e.g. explicit topology_ids or single class):
    # pair top-scoring distinct candidates (both orders for asymmetric 2-ports), then non-trivial self-pairs.
    if len(pairs) < max_combinations:
        pool = ranked_ids[: min(6, len(ranked_ids))]
        for i, a in enumerate(pool):
            for b in pool[i + 1:]:
                try_add(a, b, respect_diversity=False)
                if len(pairs) >= max_combinations:
                    return pairs
        for i, a in enumerate(pool):
            for b in pool[i + 1:]:
                try_add(b, a, respect_diversity=False)
                if len(pairs) >= max_combinations:
                    return pairs
        for a in pool:
            try_add(a, a, respect_diversity=False)
            if len(pairs) >= max_combinations:
                return pairs

    return pairs


# 互补类别对（与 _select_combination_pairs 的 11 条互补规则同源，无向）
_COMPLEMENTARY_CLASS_PAIRS = frozenset(frozenset(p) for p in (
    ("matching", "notch"), ("filter", "notch"), ("filter", "matching"),
    ("section", "notch"), ("attenuator", "matching"), ("matching", "section"),
    ("filter", "filter"), ("section", "section"), ("matching", "matching"),
    ("attenuator", "notch"), ("attenuator", "filter"),
    ("interstage", "matching"), ("interstage", "notch"),
))


def _classes_complementary(cls_a: str, cls_b: str) -> bool:
    return frozenset((cls_a, cls_b)) in _COMPLEMENTARY_CLASS_PAIRS


def _combo_usage_cap(entry: dict) -> int:
    """单个拓扑在全部组合里的出现次数上限（notch 稀缺，上限放宽）。"""
    return 5 if entry.get("class") == "notch" else 3


def _select_combination_triples(
    entries: list[dict],
    single_candidates: list[dict],
    pair_candidates: list[dict],
    *,
    combo_max_elements: int,
    max_triples: int,
) -> list[tuple[dict, dict, dict]]:
    """Extend top-scoring evaluated 2-stage pairs with a third stage.

    三元组候选规则（max_stages>=3 时启用）：

    - 只从"两节优选结果"（按成绩排序的已评估 pair 候选）扩展，穷举顺序稳定；
    - 第三级来自按 Stage-1 成绩排序的单节池，类别须与两级之一互补
      （同类三连仅保留 matching 多节宽带匹配）；
    - 元件预算 = 两节预算 + 3（默认 6+3=9）；
    - 每个拓扑在全部组合（pairs + triples）里的出现次数沿用 cap 思路；
    - 总数受 max_combinations 剩余预算（max_triples）约束。
    """
    if max_triples <= 0 or combo_max_elements < 2:
        return []

    by_id = {e["id"]: e for e in entries if e.get("ports") == 2}
    if not by_id:
        return []

    nel_of = {tid: topology_lib.element_count(e) for tid, e in by_id.items()}
    triple_max_elements = int(combo_max_elements) + 3

    ranked_single = sorted(
        (c for c in single_candidates if c.get("topology_id") in by_id),
        key=_candidate_rank_key,
    )
    ranked_ids: list[str] = [c["topology_id"] for c in ranked_single]
    for tid in by_id:
        if tid not in ranked_ids:
            ranked_ids.append(tid)

    enforce_diversity = len(by_id) >= 6
    # 出现次数从"全部已评估组合"起步：已评估的两节组合先计入
    usage_count: dict[str, int] = {}
    for cand in pair_candidates:
        for tid in (cand.get("stages") or []):
            usage_count[tid] = usage_count.get(tid, 0) + 1

    triples: list[tuple[dict, dict, dict]] = []
    seen_triples: set[tuple[str, ...]] = set()

    def try_add(id_a: str, id_b: str, id_c: str) -> bool:
        if len(triples) >= max_triples:
            return False
        ids = (id_a, id_b, id_c)
        if any(t not in by_id for t in ids):
            return False
        if len(set(ids)) != 3:  # 三元组要求三个不同拓扑
            return False
        key = tuple(sorted(ids))
        if key in seen_triples:
            return False
        if nel_of[id_a] + nel_of[id_b] + nel_of[id_c] > triple_max_elements:
            return False
        # 全部为纯单元件串/并联的三连 = 一个更大的同类元件，无意义
        if all(t in _PURE_SERIES_1EL for t in ids) or all(t in _PURE_SHUNT_1EL for t in ids):
            return False
        classes = [by_id[t]["class"] for t in ids]
        if len(set(classes)) == 1:
            if classes[0] != "matching":
                return False
        else:
            # 第三级类别须与两级之一互补
            if not (_classes_complementary(classes[2], classes[0])
                    or _classes_complementary(classes[2], classes[1])):
                return False
        if enforce_diversity:
            for t in ids:
                if usage_count.get(t, 0) >= _combo_usage_cap(by_id[t]):
                    return False
        seen_triples.add(key)
        for t in ids:
            usage_count[t] = usage_count.get(t, 0) + 1
        triples.append((by_id[id_a], by_id[id_b], by_id[id_c]))
        return True

    # 穷举顺序：两节成绩优先（可行优先、目标值优先），随后第三级按单节池排名
    ordered_pairs = sorted(pair_candidates, key=_candidate_rank_key)
    for pair_cand in ordered_pairs:
        stages = pair_cand.get("stages") or []
        if len(stages) != 2:
            continue
        id_a, id_b = stages
        for id_c in ranked_ids:
            if id_c in (id_a, id_b):
                continue
            if try_add(id_a, id_b, id_c):
                break

    return triples


def _candidate_rank_key(cand: dict):
    if cand["feasible"]:
        rpr = (cand.get("sensitivity") or {}).get("robust_pass_rate")
        rpr_key = -float(rpr) if rpr is not None else 0.0
        obj = float(cand["objective"]) if cand["objective"] is not None else math.inf
        # 目标值优先于"是否组合"：2026-11-30 复审前，单拓扑固定排在组合之前，
        # 曾出现目标差 23 dB 的衰减器排在插损 0.2 dB 的组合前面。组合更复杂，
        # 平手时由后面的 n_elements 自然偏好简单结构。
        return (0, rpr_key, obj, cand["n_elements"], cand["topology_id"])
    mv = float(cand["max_violation"]) if cand["max_violation"] is not None else math.inf
    tv = float(cand["total_violation"]) if cand["total_violation"] is not None else math.inf
    obj = float(cand["objective"]) if cand["objective"] is not None else math.inf
    return (1, mv, tv, obj, cand["n_elements"], cand["topology_id"])


def _compact_candidate(cand: dict) -> dict:
    out = {
        "rank": cand["rank"],
        "topology_id": cand["topology_id"],
        "name": cand["name"],
        "class": cand["class"],
        "is_combination": bool(cand.get("is_combination", False)),
        "n_elements": cand["n_elements"],
        "feasible": cand["feasible"],
        "objective": cand["objective"],
        "max_violation": cand["max_violation"],
        "metrics": cand["metrics"],
        "values": cand["values"],
        "units": cand["units"],
        "sensitivity": cand["sensitivity"],
        "snapped": cand["snapped"],
        "snap_series": cand["snap_series"],
        # ADS 批量复核（迭代 4）：默认 False；ads_verify_top_k>0 时按实机结果置位
        "ads_verified": bool(cand.get("ads_verified", False)),
        "ads_mismatch": bool(cand.get("ads_mismatch", False)),
    }
    if cand.get("stages"):
        out["stages"] = list(cand["stages"])
    return out


def _metric_spec_list(obj_items: list, con_items: list) -> list:
    """目标 + 约束 → design_metrics 规格表（带各自频带，供 ADS 批量复核）。"""
    specs = []
    for item in obj_items:
        mspec = {"id": item["_id"], "expr": item["expr"], "kind": item["_kind"],
                 "band": item["_band"]}
        for k in oj.METRIC_HINT_KEYS:
            if k in item and item[k] is not None and k != "band":
                mspec[k] = item[k]
        specs.append(mspec)
    for item in con_items:
        mspec = {"id": item["_id"], "expr": item["expr"], "kind": item["_kind"],
                 "band": item["_band"], "target": item["value"], "comparator": item["op"]}
        for k in oj.METRIC_HINT_KEYS:
            if k in item and item[k] is not None and k != "band":
                mspec[k] = item[k]
        specs.append(mspec)
    return specs


def _ads_verify_top_candidates(candidates: list, freqs_hz, obj_items: list,
                               con_items: list, global_band: dict, top_n: int,
                               timeout_s: float = 120.0) -> dict:
    """对前 top_n 名候选做真实 ADS 网表复核（迭代 4 第一步，2026-12-01）。

    每个候选 IR → ads_batch_eval.ir_to_ads_netlist → default_ads_runner（真实
    CircuitSimulator，无界面）→ design_metrics 逐指标评估（指标各带自己的频带）
    → 与解析指标逐条对拍（单位感知容差）。候选就地获得：
      ads_verify   {ran, ok, status, agreed, ads_metrics, max_metric_dev, elapsed_ms}
      ads_verified True 仅当 ADS 跑成功且全部指标在容差内一致（可当已签核结论引用）
      ads_mismatch True 当 ADS 跑成功但有不一致（解析预筛在这一点上不可信）
    """
    import ads_batch_eval as abe

    specs = _metric_spec_list(obj_items, con_items)
    cands = [c for c in candidates[:top_n] if isinstance(c.get("ir"), dict)]
    if not cands or not specs:
        return {"requested": 0, "succeeded": 0, "agreed": 0}
    payload = [{"id": f"cand{c['rank']}", "ir": c["ir"],
                "analytic_metrics": c.get("metrics") or []} for c in cands]
    batch = abe.verify_candidates_parallel(
        payload, [float(f) for f in freqs_hz], specs, band=global_band,
        max_workers=min(4, max(1, len(payload))), timeout_s=timeout_s)
    by_id = {r["id"]: r for r in batch.get("results") or []}
    for c in cands:
        r = by_id.get(f"cand{c['rank']}")
        if r is None:
            continue
        comp = r.get("comparison") or {}
        c["ads_verify"] = {
            "ran": True,
            "ok": bool(r.get("ok")),
            "status": r.get("status"),
            "agreed": r.get("agreed"),
            "elapsed_ms": r.get("elapsed_ms"),
            "ads_metrics": r.get("ads_metrics") or [],
            "max_metric_dev": comp.get("max_abs_diff"),
        }
        c["ads_verified"] = bool(r.get("ok")) and r.get("agreed") is True
        c["ads_mismatch"] = bool(r.get("ok")) and r.get("agreed") is False
    s = batch.get("summary") or {}
    return {"requested": len(payload), "succeeded": s.get("succeeded", 0),
            "agreed": s.get("agreed", 0), "wall_ms": s.get("elapsed_ms")}


def run_design_search_handler(args: dict | None = None) -> dict:
    """Mode-1 multi-topology analytic design search orchestrator."""
    t0 = time.perf_counter()
    args = dict(args or {})
    np = linsolve._np()

    try:
        global_band = _normalize_band_strict(args.get("band"), "band")
        obj_items, con_items = _prepare_spec_items(
            args.get("objectives"), args.get("constraints"), global_band
        )

        source_z0 = float(args.get("source_z0", 50.0))
        load_z0 = float(args.get("load_z0", 50.0))
        if not (_is_number(source_z0) and source_z0 > 0 and _is_number(load_z0) and load_z0 > 0):
            raise ValueError("source_z0 and load_z0 must be positive finite numbers")

        n_samples = _clamp_int(args.get("n_samples"), 192, 16, 2000)
        refine_rounds = _clamp_int(args.get("refine_rounds"), 2, 0, 5)
        top_k = _clamp_int(args.get("top_k"), 5, 1, 10)
        n_points = _clamp_int(args.get("n_points"), 101, 25, 1001)
        # ADS 批量复核（迭代 4）：>0 时对前 N 名候选跑真实 ADS 网表仿真并逐指标
        # 对拍；默认 0 关闭（保持纯解析预筛的既有行为与耗时）。
        ads_verify_top_k = _clamp_int(args.get("ads_verify_top_k"), 0, 0, 10)
        ads_verify_timeout_s = float(args.get("ads_verify_timeout_s") or 120.0)
        if not (_is_number(ads_verify_timeout_s) and ads_verify_timeout_s > 0):
            ads_verify_timeout_s = 120.0

        tol_raw = args.get("tolerance_pct", 5.0)
        if not _is_number(tol_raw) or float(tol_raw) < 0:
            raise ValueError(f"tolerance_pct must be >= 0, got {tol_raw!r}")
        tolerance_pct = float(tol_raw)

        snap_series = args.get("snap_series")
        if snap_series is not None:
            if not isinstance(snap_series, str) or snap_series.upper() not in topology_lib.SERIES:
                raise ValueError(f"snap_series must be one of {topology_lib.SERIES} or None, got {snap_series!r}")
            snap_series = snap_series.upper()

        seed_raw = args.get("seed")
        if seed_raw is None:
            seed = 1 + secrets.randbelow(2 ** 31 - 2)
        elif isinstance(seed_raw, bool) or not isinstance(seed_raw, int):
            raise ValueError(f"seed must be an integer, got {seed_raw!r}")
        else:
            seed = int(seed_raw)

        # Multi-stage combination settings
        max_stages_raw = args.get("max_stages")
        max_stages = _clamp_int(max_stages_raw, 2, 1, 3)
        max_combinations = _clamp_int(args.get("max_combinations"), 12, 0, 48)
        raw_max_el = args.get("max_elements")
        if raw_max_el is not None:
            if isinstance(raw_max_el, bool) or not isinstance(raw_max_el, int) or raw_max_el < 0:
                raise ValueError(f"max_elements must be a non-negative integer, got {raw_max_el!r}")
        combo_max_elements = int(raw_max_el) if raw_max_el is not None else 6

        if args.get("allow_combinations") is not None:
            allow_combinations = bool(args.get("allow_combinations"))
        elif max_stages_raw is not None:
            allow_combinations = max_stages >= 2
        else:
            has_explicit_ids = args.get("topology_ids") is not None
            el_allows = (raw_max_el is None) or (int(raw_max_el) >= 3)
            allow_combinations = (not has_explicit_ids) and el_allows

        include_learned = bool(args.get("include_learned", True))
        auto_escalate = bool(args.get("auto_escalate", False))

        load_spec = _parse_load_s1p(args.get("load_s1p"))
        _require_s11_only_metrics(obj_items + con_items, load_spec)

        lib = _load_topology_library(include_learned=include_learned)
        entries = _select_topologies(args, lib)
        if not entries:
            return {"error": "No topologies matched the selection criteria"}

        freqs_hz = _build_search_freq_grid(global_band, obj_items + con_items, n_points=n_points)
    except (topology_lib.TopologyError, circuit_ir.CircuitIRError,
            linsolve.LinsolveError, ValueError) as exc:
        return {"error": str(exc)}
    except Exception as exc:  # noqa: BLE001
        return {"error": f"{type(exc).__name__}: {exc}"}

    rng = np.random.default_rng(seed)
    single_candidates: list[dict] = []
    single_best_vals: dict[str, dict] = {}
    candidate_failures: list[dict] = []
    total_evals = 0

    for entry in entries:
        try:
            cand, n_ev = _search_single_topology(
                entry,
                freqs_hz,
                global_band,
                obj_items,
                con_items,
                source_z0=source_z0,
                load_z0=load_z0,
                n_samples=n_samples,
                refine_rounds=refine_rounds,
                tolerance_pct=tolerance_pct,
                snap_series=snap_series,
                load_spec=load_spec,
                rng=rng,
            )
            single_candidates.append(cand)
            single_best_vals[entry["id"]] = cand.get("values") or {}
            total_evals += n_ev
        except Exception as exc:  # noqa: BLE001 — 单拓扑失败不拖垮整轮，但必须留痕
            candidate_failures.append({
                "topology_id": entry["id"],
                "error": f"{type(exc).__name__}: {exc}",
            })
            continue

    combo_candidates: list[dict] = []
    combo_pairs_evaluated: list[str] = []
    ports_req = args.get("ports", 2)
    run_combos = (
        allow_combinations
        and max_stages >= 2
        and max_combinations > 0
        and ports_req == 2
        and combo_max_elements >= 2
    )
    if run_combos:
        # max_stages >= 3 时为三元组保留约 1/4 的组合名额（总数仍 <= max_combinations）；
        # 默认 max_stages=2 的两节行为完全不变。
        pair_budget = max_combinations
        if max_stages >= 3:
            pair_budget = min(max_combinations, max(3, max_combinations * 3 // 4))
        combo_pairs = _select_combination_pairs(
            entries,
            single_candidates,
            combo_max_elements=combo_max_elements,
            max_combinations=pair_budget,
            source_z0=source_z0,
            load_z0=load_z0,
        )
        combo_n_samples = min(n_samples, 160)
        combo_refine_rounds = min(refine_rounds, 2)
        for entry_a, entry_b in combo_pairs:
            try:
                cand, n_ev = _search_cascaded_topology(
                    [entry_a, entry_b],
                    [single_best_vals.get(entry_a["id"]), single_best_vals.get(entry_b["id"])],
                    freqs_hz,
                    global_band,
                    obj_items,
                    con_items,
                    source_z0=source_z0,
                    load_z0=load_z0,
                    n_samples=combo_n_samples,
                    refine_rounds=combo_refine_rounds,
                    tolerance_pct=tolerance_pct,
                    snap_series=snap_series,
                    load_spec=load_spec,
                    rng=rng,
                )
                combo_candidates.append(cand)
                combo_pairs_evaluated.append(cand["topology_id"])
                total_evals += n_ev
            except Exception as exc:  # noqa: BLE001 — 同上，留痕不中断
                candidate_failures.append({
                    "topology_id": f"{entry_a['id']} + {entry_b['id']}",
                    "error": f"{type(exc).__name__}: {exc}",
                })
                continue

        # max_stages >= 3：从两节优选结果 + 单节池扩展三元组候选。
        # 总预算仍受 max_combinations 约束：三元组只占用两节组合没用完的剩余名额。
        if max_stages >= 3:
            triple_budget = max(0, max_combinations - len(combo_pairs))
            combo_triples = (
                _select_combination_triples(
                    entries,
                    single_candidates,
                    combo_candidates,
                    combo_max_elements=combo_max_elements,
                    max_triples=triple_budget,
                )
                if triple_budget > 0 else []
            )
            triple_n_samples = min(n_samples, 96)  # 三节联合寻优维度更高，压采样防超时
            triple_refine_rounds = min(refine_rounds, 2)
            for triple_entries in combo_triples:
                try:
                    cand, n_ev = _search_cascaded_topology(
                        triple_entries,
                        [single_best_vals.get(e["id"]) for e in triple_entries],
                        freqs_hz,
                        global_band,
                        obj_items,
                        con_items,
                        source_z0=source_z0,
                        load_z0=load_z0,
                        n_samples=triple_n_samples,
                        refine_rounds=triple_refine_rounds,
                        tolerance_pct=tolerance_pct,
                        snap_series=snap_series,
                        load_spec=load_spec,
                        rng=rng,
                    )
                    combo_candidates.append(cand)
                    combo_pairs_evaluated.append(cand["topology_id"])
                    total_evals += n_ev
                except Exception as exc:  # noqa: BLE001 — 留痕不中断
                    candidate_failures.append({
                        "topology_id": " + ".join(e["id"] for e in triple_entries),
                        "error": f"{type(exc).__name__}: {exc}",
                    })
                    continue

    candidates = single_candidates + combo_candidates
    if not candidates:
        return {
            "error": "All candidate topologies failed during evaluation",
            "candidate_failures": candidate_failures[:20],
        }

    candidates.sort(key=_candidate_rank_key)
    for idx, cand in enumerate(candidates, start=1):
        cand["rank"] = idx

    best = candidates[0]

    # 退化规格守卫（2026-11-30）：约束松到 1 mΩ 直通都满足、且库内最优的目标值
    # 不优于直通时，"可达"没有意义（直通即答案，库帮不上忙）。此时如实判
    # unreachable_in_library，auto 模式会照常升级模式二去探索。
    baseline = None
    if best["feasible"]:
        try:
            baseline = _through_line_baseline(
                source_z0, load_z0, load_spec, freqs_hz, obj_items, con_items)
        except Exception:  # noqa: BLE001 — 基线算不出来就不做退化判定
            baseline = None
    baseline_degenerate = bool(
        baseline is not None and baseline["feasible"]
        and best["objective"] is not None and baseline["objective"] is not None
        and float(best["objective"]) >= float(baseline["objective"])
        - max(1e-9, 0.01 * max(abs(float(baseline["objective"])), 1.0))
    )
    # 改善门槛取 0.01（目标值口径）：理想元件的直通损耗可以比 1 mΩ 电阻还低
    # （实测 dc_block 只好约 1e-5），那不构成"库带来了改善"。

    if baseline_degenerate:
        verdict = "unreachable_in_library"
        verdict_note = (
            f"库内最优可行候选（{best['topology_id']}，目标值 {best['objective']}）不优于 "
            f"1 mΩ 直通基线（目标值 {baseline['objective']}）：当前约束松到一根导线都满足，"
            "库内没有能带来改善的结构。若确需频率选择/匹配能力，请补充带内插损或回波损耗约束；"
            "若直通确实满足需求，则无需拓扑。"
        )
    elif best["feasible"]:
        verdict = "reachable"
        verdict_note = (
            f"Found {sum(1 for c in candidates if c['feasible'])} feasible topology(ies) "
            f"in library (best: {best['topology_id']}). Proceed to ADS build & verification."
        )
    elif best["max_violation"] is not None and best["max_violation"] <= _MARGINAL_VIOLATION_THRESHOLD:
        verdict = "marginal"
        verdict_note = (
            f"No strictly feasible topology, but {best['topology_id']} is close "
            f"(max normalized violation {best['max_violation']:.3f} <= {_MARGINAL_VIOLATION_THRESHOLD}). "
            "Consider finer search, higher order, or slight constraint relaxation."
        )
    else:
        verdict = "unreachable_in_library"
        verdict_note = (
            "No library topology satisfied the specifications within tolerance "
            f"(best max normalized violation: {best['max_violation']}). "
            "Consider Mode-2 custom topology exploration, higher element budget, or relaxing constraints."
        )

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    search_id = _new_search_id()

    # ADS 批量复核（迭代 4）：在前 top 名候选上跑真实 ADS 并逐指标对拍。
    # 失败不拖垮整轮搜索：错误装进 summary，候选不带 ads_verified 标志。
    ads_verify_summary = None
    if ads_verify_top_k > 0 and candidates:
        try:
            ads_verify_summary = _ads_verify_top_candidates(
                candidates, freqs_hz, obj_items, con_items, global_band,
                ads_verify_top_k, timeout_s=ads_verify_timeout_s)
        except Exception as exc:  # noqa: BLE001 — 复核失败如实记录，不影响解析结果
            ads_verify_summary = {"requested": ads_verify_top_k,
                                  "error": f"{type(exc).__name__}: {exc}"}
        if ads_verify_summary.get("error"):
            log.warning("run_design_search ADS 复核失败: %s", ads_verify_summary["error"])
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    ads_all_agreed = bool(
        ads_verify_summary and ads_verify_summary.get("requested")
        and ads_verify_summary.get("succeeded") == ads_verify_summary.get("requested")
        and ads_verify_summary.get("agreed") == ads_verify_summary.get("requested"))

    frozen_spec = {
        "band": global_band,
        "objectives": [
            {k: v for k, v in it.items() if not k.startswith("_")}
            for it in obj_items
        ],
        "constraints": [
            {k: v for k, v in it.items() if not k.startswith("_")}
            for it in con_items
        ],
        "source_z0": source_z0,
        "load_z0": load_z0,
        "n_samples": n_samples,
        "refine_rounds": refine_rounds,
        "tolerance_pct": tolerance_pct,
        "snap_series": snap_series,
        "seed": seed,
        "top_k": top_k,
        "allow_combinations": run_combos,
        "max_stages": max_stages,
        "max_combinations": max_combinations,
        "include_learned": include_learned,
        "auto_escalate": auto_escalate,
        "load_s1p": load_spec,
        "ads_verify_top_k": ads_verify_top_k,
        "topology_ids_evaluated": [e["id"] for e in entries],
        "combinations_evaluated": combo_pairs_evaluated,
    }

    record = {
        "schema": SEARCH_SCHEMA,
        "schema_version": SEARCH_SCHEMA_VERSION,
        "search_id": search_id,
        "created_at": _utc_now(),
        "analytic_prescreen_only": True,
        "ads_verified": ads_all_agreed,
        "note": ANALYTIC_PRESCREEN_NOTE,
        "spec": frozen_spec,
        "verdict": verdict,
        "verdict_note": verdict_note,
        "ads_verify": ads_verify_summary,
        "topologies_evaluated": len(candidates),
        "combinations_evaluated": len(combo_candidates),
        "candidates_failed": len(candidate_failures),
        "candidate_failures": candidate_failures[:50],
        "baseline_thru": None if baseline is None else {
            "feasible": baseline["feasible"],
            "objective": baseline["objective"],
            "degenerate_spec": baseline_degenerate,
        },
        "total_evals": total_evals,
        "elapsed_ms": elapsed_ms,
        "candidates": candidates,
    }
    _save_search_record(record)

    compact_top = [_compact_candidate(c) for c in candidates[:top_k]]
    note = ANALYTIC_PRESCREEN_NOTE
    if ads_all_agreed:
        note += (
            f" 前 {ads_verify_summary.get('requested')} 名候选已经过真实 ADS 网表仿真"
            "逐指标复核（见 ads_verify），ads_verified=true 的候选可当作已签核结论引用；"
            "未复核的候选仍只是解析预筛。"
        )
    response = {
        "ok": True,
        "search_id": search_id,
        "analytic_prescreen_only": True,
        "ads_verified": ads_all_agreed,
        "note": note,
        "verdict": verdict,
        "verdict_note": verdict_note,
        "ads_verify": ads_verify_summary,
        "top_candidates": compact_top,
        "topologies_evaluated": len(candidates),
        "combinations_evaluated": len(combo_candidates),
        "candidates_failed": len(candidate_failures),
        "candidate_failures": candidate_failures[:20],
        "baseline_thru": None if baseline is None else {
            "feasible": baseline["feasible"],
            "objective": baseline["objective"],
            "degenerate_spec": baseline_degenerate,
        },
        "total_evals": total_evals,
        "elapsed_ms": elapsed_ms,
        "escalated_to_explore": False,
    }

    # Auto-escalation to Mode-2 boundary exploration when Mode-1 is unreachable
    if auto_escalate and verdict == "unreachable_in_library":
        mode1_summary = {
            "search_id": search_id,
            "verdict": verdict,
            "verdict_note": verdict_note,
            "topologies_evaluated": len(candidates),
            "combinations_evaluated": len(combo_candidates),
            "total_evals": total_evals,
            "elapsed_ms": elapsed_ms,
            "best_topology_id": best["topology_id"],
            "best_max_violation": best["max_violation"],
            "top_candidates": compact_top,
        }
        explore_args: dict = {
            "band": args.get("band"),
            "objectives": args.get("objectives"),
            "constraints": args.get("constraints") or [],
            "source_z0": source_z0,
            "load_z0": load_z0,
            "seed": seed,
            "tolerance_pct": tolerance_pct,
            "top_k": top_k,
        }
        if raw_max_el is not None:
            explore_args["max_elements"] = int(raw_max_el)
            if int(raw_max_el) < 2:
                explore_args["min_elements"] = max(1, int(raw_max_el))
        if snap_series is not None:
            explore_args["snap_series"] = snap_series

        try:
            import boundary_explore  # type: ignore[import-not-found]
            explore_fn = getattr(boundary_explore, "run_boundary_exploration_handler", None)
            if not callable(explore_fn):
                raise AttributeError(
                    "boundary_explore module does not define run_boundary_exploration_handler"
                )
        except Exception as exc:  # noqa: BLE001
            response["escalated_to_explore"] = False
            response["escalation_error"] = f"boundary_explore unavailable: {exc}"
            response["mode1_summary"] = mode1_summary
            return response

        try:
            exp_res = explore_fn(explore_args)
        except Exception as exc:  # noqa: BLE001
            response["escalated_to_explore"] = False
            response["escalation_error"] = f"boundary_explore failed: {type(exc).__name__}: {exc}"
            response["mode1_summary"] = mode1_summary
            return response

        response["escalated_to_explore"] = True
        response["exploration_result"] = exp_res
        response["mode1_summary"] = mode1_summary
        response["mode1_search_id"] = search_id

        if isinstance(exp_res, dict) and not exp_res.get("error"):
            exp_sid = exp_res.get("search_id") or exp_res.get("explore_id")
            if exp_sid:
                response["search_id"] = exp_sid
            if exp_res.get("verdict"):
                response["verdict"] = exp_res["verdict"]
            if exp_res.get("verdict_note"):
                response["verdict_note"] = exp_res["verdict_note"]
            if exp_res.get("top_candidates"):
                response["top_candidates"] = exp_res["top_candidates"]
        elif isinstance(exp_res, dict) and exp_res.get("error"):
            response["escalation_error"] = str(exp_res["error"])

        response["elapsed_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)

    return response
