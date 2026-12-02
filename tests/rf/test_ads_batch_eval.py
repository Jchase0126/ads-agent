# -*- coding: utf-8 -*-
"""Unit tests for backend/ads_batch_eval.py (Parallel ADS Netlist Batch Verification Engine).

Run: python tests/test_ads_batch_eval.py
"""

from __future__ import annotations

import math
import sys
import threading
import time

from _harness import add_path, contains, eq, not_contains, ok, raises, run

add_path("backend")

import ads_batch_eval as abe  # noqa: E402
import circuit_ir  # noqa: E402
import design_metrics  # noqa: E402


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_rlc_ir(r_val: float = 50.0, l_val: float = 2e-9, c_val: float = 1e-12, *,
                 l_r: float = 0.0, c_r: float = 0.0) -> dict:
    return {
        "schema": circuit_ir.SCHEMA,
        "schema_version": circuit_ir.SCHEMA_VERSION,
        "name": "rlc_match",
        "ports": [
            {"num": 1, "node": "P1", "z0": 50.0},
            {"num": 2, "node": "P2", "z0": 75.0},
        ],
        "elements": [
            {"id": "R1", "kind": "R", "nodes": ["P1", "n1"], "params": {"R": r_val}},
            {"id": "L1", "kind": "L", "nodes": ["n1", "P2"], "params": {"L": l_val, "R": l_r}},
            {"id": "C1", "kind": "C", "nodes": ["n1", "0"], "params": {"C": c_val, "R": c_r}},
        ],
    }


def _make_tlin_sxp_ir() -> dict:
    return {
        "schema": circuit_ir.SCHEMA,
        "schema_version": circuit_ir.SCHEMA_VERSION,
        "name": "tlin_sxp",
        "ports": [
            {"num": 1, "node": "P1", "z0": 50.0},
            {"num": 2, "node": "P2", "z0": 50.0},
        ],
        "elements": [
            {"id": "TL1", "kind": "TLIN", "nodes": ["P1", "n1"],
             "params": {"Z0": 70.7, "E": 90.0, "F": 2.4e9, "A": 0.0}},
            {"id": "S1", "kind": "S1P", "nodes": ["n1"],
             "params": {"file": r"C:\models\load.s1p", "interp": "magphase"}},
            {"id": "S2", "kind": "S2P", "nodes": ["n1", "P2"],
             "params": {"file": r"C:\models\amp.s2p", "interp": "ri"}},
        ],
    }


def _make_band(start_hz: float = 1e9, stop_hz: float = 3e9) -> dict:
    return {
        "start_hz": start_hz,
        "stop_hz": stop_hz,
        "unit": "GHz",
        "label": f"{start_hz / 1e9:g}-{stop_hz / 1e9:g} GHz",
    }


def _make_traces(freqs_hz: list[float], s21_db: float, s11_db: float) -> dict:
    return {
        "dB(S(2,1))": {
            "x": list(freqs_hz),
            "y": [s21_db for _ in freqs_hz],
            "x_name": "freq",
            "y_name": "dB(S(2,1))",
            "x_unit": "Hz",
            "y_unit": "dB",
            "truncated": False,
            "source": "fake_ads",
        },
        "dB(S(1,1))": {
            "x": list(freqs_hz),
            "y": [s11_db for _ in freqs_hz],
            "x_name": "freq",
            "y_name": "dB(S(1,1))",
            "x_unit": "Hz",
            "y_unit": "dB",
            "truncated": False,
            "source": "fake_ads",
        },
    }


# ---------------------------------------------------------------------------
# 1. Pure stdlib import check
# ---------------------------------------------------------------------------

def test_no_keysight_or_numpy_top_level():
    ok("keysight" not in sys.modules, "ads_batch_eval must not import keysight at top level")
    ok("keysight.edatoolbox" not in sys.modules, "ads_batch_eval must not import keysight.edatoolbox at top level")


# ---------------------------------------------------------------------------
# 2. ir_to_ads_netlist tests
# ---------------------------------------------------------------------------

def test_netlist_rlc_and_ports_uniform_sweep():
    ir = _make_rlc_ir(r_val=50.0, l_val=2e-9, c_val=1e-12, l_r=0.5, c_r=0.2)
    freqs = [1e9, 1.5e9, 2e9, 2.5e9, 3e9]
    nl = abe.ir_to_ads_netlist(ir, freqs, sim_name="SP_MAIN")

    contains(nl, "R:R1 P1 n1 R=50 Ohm", "R element syntax")
    contains(nl, "L:L1 n1 P2 L=2e-09 H R=0.5 Ohm", "L element with series R")
    contains(nl, "C:C1 n1 _C1_esr C=1e-12 F", "C element with ESR split")
    contains(nl, "R:C1_ESR _C1_esr 0 R=0.2 Ohm", "C ESR resistor to ground 0")
    contains(nl, "Port:TermG1 P1 0 Num=1 Z=50 Ohm", "Port 1 TermG with ground 0")
    contains(nl, "Port:TermG2 P2 0 Num=2 Z=75 Ohm", "Port 2 TermG with Z=75")
    # 2026-12-01 实机（hpeesofsim 650）拒收 S_Param 自带的 Start/Stop/Pts 并静默坍缩
    # 成单点仿真；均匀扫频必须发 SweepPlan 实例（Start/Stop/Lin）再由 S_Param 引用。
    contains(nl, "SweepPlan:SP_MAIN_plan Start=1000000000 Hz Stop=3000000000 Hz Lin=5",
             "Uniform sweep as SweepPlan (hpeesofsim-verified syntax)")
    not_contains(nl, "Pts=", "S_Param 自带的 Pts 形态已被实机否决，不得再出现")
    contains(nl, 'S_Param:SP_MAIN CalcS=yes SweepVar="freq" SweepPlan="SP_MAIN_plan"',
             "S_Param references the SweepPlan")


def test_netlist_tlin_s1p_s2p_and_nonuniform_freqs():
    ir = _make_tlin_sxp_ir()
    freqs = [1e9, 1.2e9, 2.4e9, 5.8e9]
    nl = abe.ir_to_ads_netlist(ir, freqs)

    contains(nl, "TLIN:TL1 P1 n1 Z=70.7 Ohm E=90 F=2400000000 Hz", "TLIN syntax")
    contains(nl, 'S1P:S1 n1 0 File="C:\\\\models\\\\load.s1p" Type="touchstone"', "S1P implicit ground 0")
    contains(nl, 'InterpDom="ma"', "S1P magphase -> ma")
    contains(nl, 'S2P:S2 n1 P2 0 File="C:\\\\models\\\\amp.s2p" Type="touchstone"', "S2P common ground 0")
    contains(nl, 'InterpDom="ri"', "S2P ri -> ri")
    contains(nl, "SweepPlan:SP1_plan", "Non-uniform sweep uses SweepPlan")
    contains(nl, 'S_Param:SP1 CalcS=yes SweepVar="freq" SweepPlan="SP1_plan"', "S_Param references SweepPlan")


def test_netlist_single_freq():
    ir = _make_rlc_ir()
    nl = abe.ir_to_ads_netlist(ir, [2.4e9])
    contains(nl, "S_Param:SP1 CalcS=yes Freq=2400000000 Hz", "Single-point S_Param")
    not_contains(nl, "SweepPlan", "No SweepPlan for single point")


def test_netlist_rejects_unsupported_active_kinds():
    base_ports = [{"num": 1, "node": "P1", "z0": 50.0}, {"num": 2, "node": "P2", "z0": 50.0}]

    fet_ir = {
        "schema": circuit_ir.SCHEMA, "schema_version": circuit_ir.SCHEMA_VERSION,
        "ports": base_ports,
        "elements": [{"id": "M1", "kind": "FET3", "nodes": ["P1", "P2", "0"], "params": {"gm": 0.05}}],
    }
    err_fet = raises(abe.BatchEvalError, lambda: abe.ir_to_ads_netlist(fet_ir, [1e9, 2e9]), "Reject FET3")
    eq(err_fet.reason, "unsupported_kind", "FET3 reason")

    bjt_ir = {
        "schema": circuit_ir.SCHEMA, "schema_version": circuit_ir.SCHEMA_VERSION,
        "ports": base_ports,
        "elements": [{"id": "Q1", "kind": "BJT3", "nodes": ["P1", "P2", "0"],
                      "params": {"gm": 0.1, "rpi": 500.0}}],
    }
    err_bjt = raises(abe.BatchEvalError, lambda: abe.ir_to_ads_netlist(bjt_ir, [1e9, 2e9]), "Reject BJT3")
    eq(err_bjt.reason, "unsupported_kind", "BJT3 reason")

    vccs_ir = {
        "schema": circuit_ir.SCHEMA, "schema_version": circuit_ir.SCHEMA_VERSION,
        "ports": base_ports,
        "elements": [
            {"id": "G1", "kind": "VCCS", "nodes": ["P2", "0", "P1", "0"], "params": {"gm": 0.02}},
            {"id": "R1", "kind": "R", "nodes": ["P1", "0"], "params": {"R": 50.0}},
        ],
    }
    err_vccs = raises(abe.BatchEvalError, lambda: abe.ir_to_ads_netlist(vccs_ir, [1e9, 2e9]), "Reject VCCS")
    eq(err_vccs.reason, "unsupported_kind", "VCCS reason")


def test_netlist_rejects_lossy_tlin_and_bad_inputs():
    lossy_ir = {
        "schema": circuit_ir.SCHEMA, "schema_version": circuit_ir.SCHEMA_VERSION,
        "ports": [{"num": 1, "node": "P1", "z0": 50.0}, {"num": 2, "node": "P2", "z0": 50.0}],
        "elements": [{"id": "TL1", "kind": "TLIN", "nodes": ["P1", "P2"],
                      "params": {"Z0": 50.0, "E": 90.0, "F": 1e9, "A": 0.5}}],
    }
    err = raises(abe.BatchEvalError, lambda: abe.ir_to_ads_netlist(lossy_ir, [1e9]), "Reject lossy TLIN")
    eq(err.reason, "unsupported_param", "Lossy TLIN reason")

    raises(abe.BatchEvalError, lambda: abe.ir_to_ads_netlist(_make_rlc_ir(), []), "Reject empty freqs")
    raises(abe.BatchEvalError, lambda: abe.ir_to_ads_netlist(_make_rlc_ir(), [-1e9]), "Reject negative freq")
    raises(abe.BatchEvalError, lambda: abe.ir_to_ads_netlist(_make_rlc_ir(), [1e9], sim_name="1bad"),
           "Reject invalid sim_name")


# ---------------------------------------------------------------------------
# 3. compare_analytic_vs_ads tests
# ---------------------------------------------------------------------------

def test_compare_within_tolerance():
    analytic = [
        {"id": "s21", "actual": -1.20},
        {"id": "s11", "actual": -15.40},
    ]
    ads = [
        {"id": "s21", "actual": -1.45},
        {"id": "s11", "actual": -15.10},
    ]
    cmp = abe.compare_analytic_vs_ads(analytic, ads, tol_db=0.5)
    eq(cmp["agreed"], True, "Within 0.5 dB tolerance")
    ok(abs(cmp["max_abs_diff"] - 0.30) < 1e-9, f"Expected max_abs_diff=0.30, got {cmp['max_abs_diff']}")
    eq(cmp["tol_db"], 0.5, "tol_db echoed")
    eq(len(cmp["diffs"]), 2, "Two diff entries")
    ok(all(d["within_tol"] and d["status"] == "ok" for d in cmp["diffs"]), "All entries ok")


def test_compare_exceeding_tolerance():
    analytic = [{"id": "s21", "actual": -1.0}, {"id": "s11", "actual": -15.0}]
    ads = [{"id": "s21", "actual": -1.1}, {"id": "s11", "actual": -13.8}]
    cmp = abe.compare_analytic_vs_ads(analytic, ads, tol_db=0.5)
    eq(cmp["agreed"], False, "Exceeds 0.5 dB tolerance")
    ok(abs(cmp["max_abs_diff"] - 1.2) < 1e-9, f"Expected max_abs_diff=1.2, got {cmp['max_abs_diff']}")
    eq(cmp["diffs"][0]["status"], "ok", "First metric within tol")
    eq(cmp["diffs"][1]["status"], "exceeded", "Second metric exceeded")


def test_compare_missing_and_unknown_metrics():
    # Missing from ADS
    cmp_missing = abe.compare_analytic_vs_ads(
        [{"id": "s21", "actual": -1.0}, {"id": "s11", "actual": -15.0}],
        [{"id": "s21", "actual": -1.0}],
        tol_db=0.5,
    )
    eq(cmp_missing["agreed"], False, "Missing ADS metric cannot agree")
    eq(cmp_missing["diffs"][1]["status"], "missing_ads", "Missing ADS status")

    # Unknown / None value
    cmp_none = abe.compare_analytic_vs_ads(
        [{"id": "s21", "actual": -1.0}],
        [{"id": "s21", "actual": None}],
        tol_db=0.5,
    )
    eq(cmp_none["agreed"], False, "Unknown ADS actual cannot agree")
    eq(cmp_none["max_abs_diff"], None, "No valid numeric pairs -> max_abs_diff is None")
    eq(cmp_none["diffs"][0]["status"], "missing_value", "Missing value status")

    # Conflicting named keys must NOT be paired by index
    cmp_mismatch = abe.compare_analytic_vs_ads(
        [{"id": "s21", "actual": -1.0}],
        [{"id": "s11", "actual": -1.0}],
        tol_db=0.5,
    )
    eq(cmp_mismatch["agreed"], False, "Different metric keys must not match by index")
    eq(len(cmp_mismatch["diffs"]), 2, "Both unmatched entries reported")


# ---------------------------------------------------------------------------
# 4. verify_candidates_parallel tests
# ---------------------------------------------------------------------------

def test_verify_parallel_speedup_and_order():
    freqs = [1e9, 1.5e9, 2e9, 2.5e9, 3e9]
    band = _make_band(1e9, 3e9)
    metrics = [
        {"id": "s21_min", "kind": "min_in_band", "expr": "dB(S(2,1))", "target": -3.0, "unit": "dB"},
        {"id": "s11_max", "kind": "max_in_band", "expr": "dB(S(1,1))", "target": -10.0, "unit": "dB"},
    ]
    candidates = [
        {
            "id": f"cand_{i}",
            "ir": _make_rlc_ir(r_val=50.0 + i),
            "analytic_metrics": [
                {"id": "s21_min", "actual": -1.0 - 0.1 * i},
                {"id": "s11_max", "actual": -15.0},
            ],
        }
        for i in range(6)
    ]

    lock = threading.Lock()
    active = [0]
    peak = [0]
    delay_s = 0.08

    def fake_runner(netlist_str: str, candidate_id: str, timeout_s: float) -> dict:
        with lock:
            active[0] += 1
            if active[0] > peak[0]:
                peak[0] = active[0]
        try:
            time.sleep(delay_s)
            idx = int(candidate_id.split("_")[1])
            return {"traces": _make_traces(freqs, s21_db=-1.0 - 0.1 * idx, s11_db=-15.0)}
        finally:
            with lock:
                active[0] -= 1

    t0 = time.perf_counter()
    res = abe.verify_candidates_parallel(
        candidates, freqs, metrics, band=band, max_workers=4, runner=fake_runner, tol_db=0.5,
    )
    wall = time.perf_counter() - t0

    eq(res["ok"], True, "All 6 candidates succeeded")
    eq(res["partial"], False, "Not partial")
    eq(res["cancelled"], False, "Not cancelled")
    eq(res["ads_verified"], True, "ADS verified")
    eq(res["summary"]["total"], 6, "Total 6")
    eq(res["summary"]["succeeded"], 6, "Succeeded 6")
    eq(res["summary"]["failed"], 0, "Failed 0")
    eq(res["summary"]["agreed"], 6, "All 6 agreed")
    eq([r["id"] for r in res["results"]], [f"cand_{i}" for i in range(6)], "Candidate order preserved")
    ok(peak[0] >= 2, f"Expected concurrent execution peak >= 2, got {peak[0]}")
    ok(wall < 6 * delay_s * 0.75, f"Expected parallel speedup (< {6 * delay_s * 0.75:.3f}s), got {wall:.3f}s")


def test_verify_partial_failure_isolation():
    freqs = [1e9, 1.5e9, 2e9, 2.5e9, 3e9]
    band = _make_band(1e9, 3e9)
    metrics = [
        {"id": "s21_min", "kind": "min_in_band", "expr": "dB(S(2,1))", "target": -3.0, "unit": "dB"},
    ]
    candidates = [{"id": f"c{i}", "ir": _make_rlc_ir(r_val=50.0 + i)} for i in range(6)]

    def flaky_runner(netlist_str: str, candidate_id: str, timeout_s: float) -> dict:
        if candidate_id == "c2":
            raise RuntimeError("ADS license checkout failed for c2")
        return _make_traces(freqs, s21_db=-1.5, s11_db=-14.0)

    res = abe.verify_candidates_parallel(
        candidates, freqs, metrics, band=band, max_workers=4, runner=flaky_runner,
    )

    eq(res["ok"], False, "Batch not fully ok due to 1 failure")
    eq(res["partial"], True, "Partial success")
    eq(res["cancelled"], False, "Not cancelled")
    eq(res["ads_verified"], True, "5 candidates still ADS verified")
    eq(res["summary"]["total"], 6, "Total 6")
    eq(res["summary"]["succeeded"], 5, "5 succeeded")
    eq(res["summary"]["failed"], 1, "1 failed")
    eq(res["results"][2]["ok"], False, "c2 failed")
    eq(res["results"][2]["status"], "error", "c2 status=error")
    contains(res["results"][2]["error"], "license checkout failed", "c2 error message preserved")
    ok(all(res["results"][i]["ok"] for i in (0, 1, 3, 4, 5)), "All other 5 candidates succeeded")


def test_verify_cancellation_skips_remaining():
    freqs = [1e9, 1.5e9, 2e9, 2.5e9, 3e9]
    band = _make_band(1e9, 3e9)
    metrics = [
        {"id": "s21_min", "kind": "min_in_band", "expr": "dB(S(2,1))", "target": -3.0, "unit": "dB"},
    ]
    candidates = [{"id": f"c{i}", "ir": _make_rlc_ir(r_val=50.0 + i)} for i in range(6)]

    cancel_ev = threading.Event()
    started = []
    lock = threading.Lock()

    def cancelling_runner(netlist_str: str, candidate_id: str, timeout_s: float) -> dict:
        with lock:
            started.append(candidate_id)
        time.sleep(0.05)
        cancel_ev.set()
        return _make_traces(freqs, s21_db=-1.2, s11_db=-16.0)

    res = abe.verify_candidates_parallel(
        candidates, freqs, metrics, band=band, max_workers=2,
        cancel_event=cancel_ev, runner=cancelling_runner,
    )

    eq(res["cancelled"], True, "Batch marked cancelled=True")
    eq(res["partial"], True, "Batch marked partial=True")
    eq(res["ok"], False, "Cancelled batch is not ok")
    ok(len(started) < 6, f"Expected remaining candidates skipped, but {len(started)} ran")
    ok(res["summary"]["cancelled"] >= 1, "At least one candidate marked cancelled")
    eq(res["summary"]["succeeded"] + res["summary"]["cancelled"] + res["summary"]["failed"], 6,
       "Counts sum to total")


def test_verify_analytic_vs_ads_via_real_design_metrics():
    freqs = [1e9, 1.5e9, 2e9, 2.5e9, 3e9]
    band = _make_band(1e9, 3e9)
    metrics = [
        {"id": "gain_min", "kind": "min_in_band", "expr": "dB(S(2,1))", "target": 10.0, "unit": "dB"},
        {"id": "rl_max", "kind": "max_in_band", "expr": "dB(S(1,1))", "target": -12.0, "unit": "dB"},
    ]

    # Compute analytic baseline using real design_metrics.evaluate
    analytic_traces = design_metrics.normalize_traces(_make_traces(freqs, s21_db=12.0, s11_db=-15.0))
    analytic_eval = design_metrics.evaluate(analytic_traces, metrics, band)
    analytic_metrics = analytic_eval["results"]

    candidates = [
        {"id": "agree_cand", "ir": _make_rlc_ir(r_val=50.0), "analytic_metrics": analytic_metrics},
        {"id": "disagree_cand", "ir": _make_rlc_ir(r_val=60.0), "analytic_metrics": analytic_metrics},
    ]

    def runner(netlist_str: str, candidate_id: str, timeout_s: float) -> dict:
        if candidate_id == "agree_cand":
            # Within 0.5 dB of analytic (12.0 / -15.0)
            return _make_traces(freqs, s21_db=11.75, s11_db=-14.6)
        # Disagrees by 2.5 dB on S21
        return _make_traces(freqs, s21_db=9.5, s11_db=-14.8)

    res = abe.verify_candidates_parallel(
        candidates, freqs, metrics, band=band, max_workers=2, runner=runner, tol_db=0.5,
    )

    eq(res["ok"], True, "Both simulations succeeded")
    eq(res["summary"]["agreed"], 1, "Only 1 candidate agreed with analytic")

    r_agree = res["results"][0]
    eq(r_agree["agreed"], True, "agree_cand agreed")
    eq(r_agree["eval"]["summary"]["verdict"], "pass", "agree_cand passes design_metrics")
    ok(math.isclose(r_agree["comparison"]["max_abs_diff"], 0.4, abs_tol=1e-9), "agree_cand max_abs_diff=0.4")

    r_disagree = res["results"][1]
    eq(r_disagree["agreed"], False, "disagree_cand disagreed")
    eq(r_disagree["eval"]["summary"]["verdict"], "partial", "disagree_cand fails S21 target (<10 dB)")
    ok(math.isclose(r_disagree["comparison"]["max_abs_diff"], 2.5, abs_tol=1e-9), "disagree_cand max_abs_diff=2.5")


def test_compare_unit_aware_tolerances():
    """容差按指标口径区分（2026-11-30 复审：tol_db 不得套在 mag / phase 上）。"""
    # 线性幅度：相对容差 —— 0.10 vs 0.55（差 0.45，相对 0.1 的容差只有 ~0.055）
    cmp_mag = abe.compare_analytic_vs_ads(
        [{"id": "mag(S21)", "actual": 0.10, "unit": "mag"}],
        [{"id": "mag(S21)", "actual": 0.55}], tol_db=0.5)
    eq(cmp_mag["diffs"][0]["status"], "exceeded", "linear magnitude must use relative tolerance")
    ok(cmp_mag["diffs"][0]["abs_diff"] > cmp_mag["diffs"][0]["tolerance"])
    cmp_mag_ok = abe.compare_analytic_vs_ads(
        [{"id": "mag(S21)", "actual": 0.10, "unit": "mag"}],
        [{"id": "mag(S21)", "actual": 0.105}], tol_db=0.5)
    eq(cmp_mag_ok["diffs"][0]["status"], "ok")
    # 相位：度数绝对容差（默认 5°）
    cmp_ph = abe.compare_analytic_vs_ads(
        [{"id": "phase(S21)", "actual": 0.0}], [{"id": "phase(S21)", "actual": 3.0}], tol_db=0.5)
    eq(cmp_ph["diffs"][0]["status"], "ok")
    cmp_ph_bad = abe.compare_analytic_vs_ads(
        [{"id": "phase(S21)", "actual": 0.0}], [{"id": "phase(S21)", "actual": 8.0}], tol_db=0.5)
    eq(cmp_ph_bad["diffs"][0]["status"], "exceeded")
    # 口径未知：退回绝对容差（既有行为不变）
    cmp_abs = abe.compare_analytic_vs_ads(
        [{"id": "s21", "actual": -1.0}], [{"id": "s21", "actual": -2.0}], tol_db=0.5)
    eq(cmp_abs["diffs"][0]["status"], "exceeded")
    eq(cmp_abs["diffs"][0]["unit"], "as-is (abs)")


def test_verify_empty_and_worker_clamping():
    freqs = [1e9, 2e9]
    empty = abe.verify_candidates_parallel([], freqs, [], max_workers=99)
    eq(empty["ok"], True, "Empty batch ok")
    eq(empty["ads_verified"], False, "Empty batch not verified")
    eq(empty["summary"]["total"], 0, "Empty total=0")

    # max_workers clamped to 1..8 (both 0 and 99 accepted without error)
    cands = [{"id": "c0", "ir": _make_rlc_ir()}]
    r0 = abe.verify_candidates_parallel(
        cands, freqs, [], max_workers=0,
        runner=lambda nl, cid, t: _make_traces(freqs, -1.0, -15.0),
    )
    eq(r0["ok"], True, "max_workers=0 clamped to 1")


if __name__ == "__main__":
    raise SystemExit(run(globals(), title="ads_batch_eval 单元测试"))
