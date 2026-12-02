# -*- coding: utf-8 -*-
"""Tests for Mode-1 Topology Retrieval, Analytic Fast-Eval & Design Search."""

from __future__ import annotations

import os
import sys
import tempfile
import types

from _harness import add_path, contains, eq, not_contains, ok, run

add_path("backend")

import circuit_ir  # noqa: E402
import design_search  # noqa: E402
import linsolve  # noqa: E402
import paths  # noqa: E402
import topology_lib  # noqa: E402


def test_search_topologies_handler():
    res = design_search.search_topologies_handler({})
    ok(res.get("ok") is True, "empty search should succeed")
    ok(res["count"] >= 20, f"expected >=20 topologies, got {res['count']}")
    first = res["topologies"][0]
    for key in ("id", "class", "name", "summary", "ports", "n_elements", "n_series", "tags", "behavior"):
        ok(key in first, f"missing key {key} in compact summary")
    ok("circuit" not in first, "compact summary must not dump raw circuit")
    ok("dc_path" in first["behavior"] and "hf_path" in first["behavior"], "behavior summary expected")

    filt = design_search.search_topologies_handler({"class": "filter", "tags": ["lowpass"], "max_elements": 3})
    ok(filt.get("ok") is True, "filtered search should succeed")
    ids = [t["id"] for t in filt["topologies"]]
    ok("filter.lpf_3rd" in ids, f"filter.lpf_3rd should match, got {ids}")

    bad = design_search.search_topologies_handler({"unknown_filter": 123})
    ok("error" in bad, "unknown filter key must return error")


def test_get_topology_handler():
    res1 = design_search.get_topology_handler({"id": "filter.lpf_3rd"})
    ok(res1.get("ok") is True, "get by id should succeed")
    eq(res1["topology"]["id"], "filter.lpf_3rd", "topology id matches")

    res2 = design_search.get_topology_handler({"topology_id": "matching.l_lowpass"})
    ok(res2.get("ok") is True, "get by topology_id alias should succeed")
    eq(res2["topology"]["id"], "matching.l_lowpass", "topology_id matches")

    missing = design_search.get_topology_handler({"id": "does.not_exist"})
    ok("error" in missing, "unknown id must return error")

    empty = design_search.get_topology_handler({})
    ok("error" in empty, "missing id must return error")


def test_evaluate_circuit_topology_id():
    res = design_search.evaluate_circuit_handler({
        "topology_id": "filter.lpf_3rd",
        "seed_id": "butterworth_fc",
        "seed_context": {"fc": 1e9, "Z0": 50.0},
        "band": {"start": 0.1, "stop": 5.0, "unit": "GHz"},
        "n_points": 101,
        "metrics": [
            {
                "id": "pb_s21",
                "expr": "dB(S(2,1))",
                "kind": "min_in_band",
                "target": -1.0,
                "comparator": ">=",
                "band": {"start": 0.1, "stop": 0.5, "unit": "GHz"},
            },
            {
                "id": "sb_s21",
                "expr": "dB(S(2,1))",
                "kind": "max_in_band",
                "target": -20.0,
                "comparator": "<=",
                "band": {"start": 2.5, "stop": 5.0, "unit": "GHz"},
            },
        ],
    })
    ok(res.get("ok") is True, f"evaluate failed: {res}")
    eq(res["analytic_prescreen_only"], True, "must flag analytic_prescreen_only=True")
    eq(res["ads_verified"], False, "must flag ads_verified=False")
    ok(bool(res.get("note")), "must include honesty note")
    eq(res["n_ports"], 2, "2-port circuit")
    eq(res["n_points"], 101, "101 frequency points")

    stats = res["trace_stats"]
    for key in ("S11_dB", "S21_dB", "S22_dB"):
        ok(key in stats, f"missing {key} in trace_stats")
        ok(isinstance(stats[key]["min"], float), f"{key}.min must be float")
        ok(isinstance(stats[key]["max"], float), f"{key}.max must be float")
        ok(isinstance(stats[key]["mean"], float), f"{key}.mean must be float")
    ok("S" not in res and "traces" not in res, "must not return raw large trace arrays")

    stab = res["stability"]
    ok(stab is not None, "2-port must include stability summary")
    ok("K_min" in stab and "mu_min" in stab and "unconditionally_stable" in stab, "stability keys")
    eq(res["metrics"]["summary"]["verdict"], "pass", "1 GHz Butterworth LPF must pass passband & stopband")


def test_evaluate_circuit_raw_ir():
    # 50-ohm series resistor between two 50-ohm ports: S21 = 2/3 => -3.5218 dB
    ir = {
        "schema": "ads-agent-circuit-linear",
        "schema_version": "0.1",
        "ports": [
            {"num": 1, "node": "P1", "z0": 50.0},
            {"num": 2, "node": "P2", "z0": 50.0},
        ],
        "elements": [
            {"id": "R1", "kind": "R", "nodes": ["P1", "P2"], "params": {"R": 50.0}},
        ],
    }
    res = design_search.evaluate_circuit_handler({
        "circuit": ir,
        "freqs_hz": [1e8, 5e8, 1e9, 2e9, 5e9],
    })
    ok(res.get("ok") is True, f"raw IR evaluate failed: {res}")
    eq(res["analytic_prescreen_only"], True, "analytic_prescreen_only=True")
    eq(res["ads_verified"], False, "ads_verified=False")
    s21_mean = res["trace_stats"]["S21_dB"]["mean"]
    ok(abs(s21_mean - (-3.5218)) < 0.01, f"expected S21 ~ -3.5218 dB, got {s21_mean}")

    err_both = design_search.evaluate_circuit_handler({"topology_id": "series_R", "circuit": ir, "freqs_hz": [1e9]})
    ok("error" in err_both, "providing both topology_id and circuit must error")

    err_none = design_search.evaluate_circuit_handler({"freqs_hz": [1e9]})
    ok("error" in err_none, "providing neither topology_id nor circuit must error")


def test_run_design_search_lpf_3rd():
    res = design_search.run_design_search_handler({
        "band": {"start": 0.1, "stop": 5.0, "unit": "GHz"},
        "objectives": [
            {
                "expr": "dB(S(1,1))",
                "direction": "minimize",
                "band": {"start": 0.1, "stop": 0.5, "unit": "GHz"},
            }
        ],
        "constraints": [
            {
                "expr": "dB(S(2,1))",
                "op": ">=",
                "value": -1.0,
                "band": {"start": 0.1, "stop": 0.5, "unit": "GHz"},
            },
            {
                "expr": "dB(S(2,1))",
                "op": "<=",
                "value": -20.0,
                "band": {"start": 2.5, "stop": 5.0, "unit": "GHz"},
            },
        ],
        "n_samples": 128,
        "refine_rounds": 2,
        "tolerance_pct": 5.0,
        "seed": 42,
        "top_k": 5,
    })
    ok(res.get("ok") is True, f"design search failed: {res}")
    eq(res["analytic_prescreen_only"], True, "analytic_prescreen_only=True")
    eq(res["ads_verified"], False, "ads_verified=False")
    eq(res["verdict"], "reachable", f"expected reachable verdict, got {res.get('verdict')}")
    ok(res["search_id"].startswith("srch_"), f"bad search_id: {res['search_id']}")
    ok(res["topologies_evaluated"] >= 5, "should evaluate multiple passive topologies")
    ok(res["total_evals"] > 0, "total_evals must be > 0")
    ok(res["elapsed_ms"] >= 0, "elapsed_ms must be >= 0")

    top = res["top_candidates"]
    ok(len(top) >= 1, "must return top candidates")
    feasible_ids = [c["topology_id"] for c in top if c["feasible"]]
    # 2026-11-30 排序修正后，目标值更好的 lpf_5th（及其组合）会排在 lpf_3rd 前面；
    # 断言放宽为"可行列表里必须有低通滤波器（单体或组合）"。
    ok(any("lpf" in tid for tid in feasible_ids),
       f"expected a feasible LPF (single or combo) in top, got {feasible_ids}")

    best = top[0]
    eq(best["rank"], 1, "top candidate rank=1")
    ok(best["feasible"] is True, "top candidate must be feasible")
    ok("ir" not in best, "compact LLM response must not include raw ir")
    sens = best["sensitivity"]
    ok(sens is not None, "sensitivity check should be present")
    eq(sens["n_trials"], 16, "sensitivity uses 16 trials")
    ok(0.0 <= sens["robust_pass_rate"] <= 1.0, "robust_pass_rate in [0, 1]")
    ok(sens["worst_objective"] is not None, "worst_objective computed")

    # Verify disk persistence in isolated temp ADS_AGENT_DATA_DIR
    saved_path = os.path.join(paths.data_root(), "design_searches", f"{res['search_id']}.json")
    ok(os.path.isfile(saved_path), f"search result not persisted at {saved_path}")

    loaded = design_search.load_search_result(res["search_id"])
    ok(loaded is not None, "load_search_result should load persisted record")
    eq(loaded["search_id"], res["search_id"], "loaded search_id matches")
    # Default must exclude active amplifier skeletons
    evaluated_ids = loaded["spec"]["topology_ids_evaluated"]
    ok(not any(tid.startswith("amplifier.") for tid in evaluated_ids),
       f"default search must exclude amplifier.* skeletons, got {evaluated_ids}")

    cand1 = design_search.get_search_candidate(res["search_id"], rank=1)
    ok(cand1 is not None, "get_search_candidate(rank=1) should return candidate")
    eq(cand1["topology_id"], best["topology_id"], "candidate 1 matches top candidate")
    eq(cand1["analytic_prescreen_only"], True, "candidate carries analytic_prescreen_only=True")
    eq(cand1["ads_verified"], False, "candidate carries ads_verified=False")
    ir_ok, problems = circuit_ir.validate_ir(cand1["ir"])
    ok(ir_ok, f"persisted candidate IR failed validation: {problems}")


def test_run_design_search_e12_snapping():
    res = design_search.run_design_search_handler({
        "band": {"start": 0.1, "stop": 5.0, "unit": "GHz"},
        "topology_ids": ["filter.lpf_3rd"],
        "objectives": [
            {
                "expr": "dB(S(1,1))",
                "direction": "minimize",
                "band": {"start": 0.1, "stop": 0.5, "unit": "GHz"},
            }
        ],
        "constraints": [
            {
                "expr": "dB(S(2,1))",
                "op": ">=",
                "value": -1.0,
                "band": {"start": 0.1, "stop": 0.5, "unit": "GHz"},
            },
            {
                "expr": "dB(S(2,1))",
                "op": "<=",
                "value": -20.0,
                "band": {"start": 2.5, "stop": 5.0, "unit": "GHz"},
            },
        ],
        "n_samples": 128,
        "refine_rounds": 2,
        "snap_series": "E12",
        "tolerance_pct": 5.0,
        "seed": 7,
    })
    ok(res.get("ok") is True, f"E12 search failed: {res}")
    eq(res["verdict"], "reachable", "E12-snapped 3rd-order LPF should still be reachable")
    best = res["top_candidates"][0]
    eq(best["snapped"], True, "snapped must be True")
    eq(best["snap_series"], "E12", "snap_series must be E12")
    for vname, val in best["values"].items():
        snapped = topology_lib.snap_value(val, "E12")
        ok(abs(val - snapped) <= 1e-6 * max(1.0, abs(snapped)),
           f"value {vname}={val} is not on E12 grid (nearest {snapped})")


def test_run_design_search_unreachable():
    # Impossible for passive 2-port: gain S21 >= +10 dB
    res = design_search.run_design_search_handler({
        "band": {"start": 1.0, "stop": 2.0, "unit": "GHz"},
        "classes": ["filter", "matching"],
        "objectives": [{"expr": "dB(S(2,1))", "direction": "maximize"}],
        "constraints": [{"expr": "dB(S(2,1))", "op": ">=", "value": 10.0}],
        "n_samples": 48,
        "refine_rounds": 1,
        "tolerance_pct": 0.0,
        "seed": 11,
    })
    ok(res.get("ok") is True, f"unreachable search should still return ok=True: {res}")
    eq(res["analytic_prescreen_only"], True, "analytic_prescreen_only=True")
    eq(res["ads_verified"], False, "ads_verified=False")
    eq(res["verdict"], "unreachable_in_library", f"expected unreachable_in_library, got {res['verdict']}")
    ok(all(not c["feasible"] for c in res["top_candidates"]), "no candidate should be feasible")
    eq(res["top_candidates"][0]["sensitivity"], None, "tolerance_pct=0 disables sensitivity")


def test_run_design_search_matching_custom_z0():
    res = design_search.run_design_search_handler({
        "band": {"start": 0.95, "stop": 1.05, "unit": "GHz"},
        "classes": ["matching"],
        "source_z0": 50.0,
        "load_z0": 120.0,
        "objectives": [{"expr": "dB(S(1,1))", "direction": "minimize"}],
        "constraints": [{"expr": "dB(S(1,1))", "op": "<=", "value": -15.0}],
        "n_samples": 96,
        "refine_rounds": 2,
        "tolerance_pct": 5.0,
        "seed": 19,
    })
    ok(res.get("ok") is True, f"matching search failed: {res}")
    eq(res["verdict"], "reachable", f"50->120 Ohm matching at 1 GHz should be reachable: {res}")
    ok(res["top_candidates"][0]["feasible"] is True, "best matching network must be feasible")


def test_load_and_get_missing():
    eq(design_search.load_search_result("srch_does_not_exist"), None, "missing search returns None")
    eq(design_search.get_search_candidate("srch_does_not_exist", rank=1), None, "missing candidate returns None")
    eq(design_search.get_search_candidate("", rank=0), None, "invalid rank returns None")


def _s_to_abcd(S, z1: float, z2: float):
    """Convert 2-port S (F,2,2) with port impedances (z1, z2) to ABCD (F,2,2)."""
    np = linsolve._np()
    s11, s12, s21, s22 = S[:, 0, 0], S[:, 0, 1], S[:, 1, 0], S[:, 1, 1]
    denom = 2.0 * s21
    rt_ratio = (z1 / z2) ** 0.5
    rt_prod = (z1 * z2) ** 0.5
    A = ((1.0 + s11) * (1.0 - s22) + s12 * s21) / denom * rt_ratio
    B = ((1.0 + s11) * (1.0 + s22) - s12 * s21) / denom * rt_prod
    C = ((1.0 - s11) * (1.0 - s22) - s12 * s21) / denom / rt_prod
    D = ((1.0 - s11) * (1.0 + s22) + s12 * s21) / denom / rt_ratio
    out = np.zeros_like(S)
    out[:, 0, 0] = A
    out[:, 0, 1] = B
    out[:, 1, 0] = C
    out[:, 1, 1] = D
    return out


def test_cascade_irs_and_cascade_topologies():
    np = linsolve._np()
    entry_a = topology_lib.get("matching.l_lowpass")
    entry_b = topology_lib.get("notch.lc_series_shunt")
    entry_c = topology_lib.get("series_R")

    # Stage 1: matching.l_lowpass (note non-standard port 2 node "n1", elements L1, C1)
    # Stage 2: notch.lc_series_shunt (has through wire W1, internal node "n1", colliding IDs L1, C1)
    ir1 = topology_lib.instantiate(entry_a, {"L1": 9.4, "C1": 1.6})
    ir2 = topology_lib.instantiate(entry_b, {"L1": 14.0, "C1": 0.8})
    ir2["ports"][1]["z0"] = 120.0  # unequal load impedance on outer port 2

    casc = design_search.cascade_irs([ir1, ir2])
    valid, probs = circuit_ir.validate_ir(casc)
    ok(valid, f"cascaded IR invalid: {probs}")
    eq(len(casc["ports"]), 2, "cascaded IR has 2 ports")
    eq(casc["ports"][0]["z0"], 50.0, "outer port 1 preserves stage 1 z0")
    eq(casc["ports"][1]["z0"], 120.0, "outer port 2 preserves last stage z0")
    eids = {el["id"] for el in casc["elements"]}
    ok({"s1_L1", "s1_C1", "s2_W1", "s2_L1", "s2_C1"}.issubset(eids), f"prefixed IDs expected, got {eids}")

    # Verify cascaded S-parameters match Redheffer star product AND ABCD matrix product
    freqs = np.array([2e8, 5e8, 1.0e9, 1.8e9, 2.5e9], dtype=float)
    r1 = linsolve.solve(ir1, freqs)
    r2 = linsolve.solve(ir2, freqs)
    rc = linsolve.solve(casc, freqs)

    # Redheffer star product (internal junction Z0 = 50 Ohm matches both stages)
    S1, S2, Sc = r1["S"], r2["S"], rc["S"]
    denom = 1.0 - S1[:, 1, 1] * S2[:, 0, 0]
    S_star = np.zeros_like(Sc)
    S_star[:, 0, 0] = S1[:, 0, 0] + (S1[:, 0, 1] * S1[:, 1, 0] * S2[:, 0, 0]) / denom
    S_star[:, 1, 0] = (S1[:, 1, 0] * S2[:, 1, 0]) / denom
    S_star[:, 0, 1] = (S1[:, 0, 1] * S2[:, 0, 1]) / denom
    S_star[:, 1, 1] = S2[:, 1, 1] + (S2[:, 0, 1] * S2[:, 1, 0] * S1[:, 1, 1]) / denom
    err_s = float(np.max(np.abs(Sc - S_star)))
    ok(err_s < 1e-10, f"cascaded S differs from Redheffer star product: max err={err_s}")

    # ABCD matrix product check
    abcd1 = _s_to_abcd(S1, 50.0, 50.0)
    abcd2 = _s_to_abcd(S2, 50.0, 120.0)
    abcd_c = _s_to_abcd(Sc, 50.0, 120.0)
    abcd_prod = np.matmul(abcd1, abcd2)
    err_abcd = float(np.max(np.abs(abcd_c - abcd_prod)))
    ok(err_abcd < 1e-8, f"cascaded ABCD differs from ABCD1 @ ABCD2: max err={err_abcd}")

    # 3-stage cascade check
    ir3 = topology_lib.instantiate(entry_c, {"R1": 25.0})
    ir3["ports"][0]["z0"] = 120.0
    ir3["ports"][1]["z0"] = 75.0
    casc3 = design_search.cascade_irs([ir1, ir2, ir3], name="three_stage_test")
    eq(casc3["name"], "three_stage_test", "explicit cascade name preserved")
    eq(casc3["ports"][1]["z0"], 75.0, "3-stage preserves last port z0")
    r3 = linsolve.solve(ir3, freqs)
    rc3 = linsolve.solve(casc3, freqs)
    abcd3 = _s_to_abcd(r3["S"], 120.0, 75.0)
    abcd_c3 = _s_to_abcd(rc3["S"], 50.0, 75.0)
    err_abcd3 = float(np.max(np.abs(abcd_c3 - np.matmul(abcd_prod, abcd3))))
    ok(err_abcd3 < 1e-7, f"3-stage cascaded ABCD mismatch: max err={err_abcd3}")

    # cascade_topologies + joint solve_batch across both stages
    combo_ir, meta = design_search.cascade_topologies(entry_a, entry_b)
    for k in ("s1_L1", "s1_C1", "s2_L1", "s2_C1"):
        ok(k in meta, f"missing prefixed variable {k} in cascade_topologies meta")
        ok(bool(meta[k].get("bindings")), f"variable {k} missing element bindings")
    ov_batch = [
        {"s1_L1": {"L": 8e-9}, "s2_C1": {"C": 1.0e-12}},
        {"s1_L1": {"L": 12e-9}, "s2_C1": {"C": 2.0e-12}},
    ]
    S_batch = linsolve.solve_batch(combo_ir, freqs, ov_batch)
    eq(S_batch.shape, (2, len(freqs), 2, 2), "joint solve_batch on cascaded IR shape")
    ok(np.all(np.isfinite(S_batch)), "joint solve_batch produced finite S-parameters")

    # Error checks: <2 stages or 1-port circuit
    raised = False
    try:
        design_search.cascade_irs([ir1])
    except ValueError:
        raised = True
    ok(raised, "cascade_irs must reject <2 stages")

    one_port = topology_lib.instantiate(topology_lib.get("feed.rf_choke_bypass"))
    raised_1p = False
    try:
        design_search.cascade_irs([ir1, one_port])
    except ValueError:
        raised_1p = True
    ok(raised_1p, "cascade_irs must reject non-2-port IR")


def test_run_design_search_combinations_passband_plus_notch():
    # Simultaneous 50->120 Ohm passband match (0.95-1.05 GHz) + sharp -25 dB notch at 1.5 GHz.
    # No single topology in the library satisfies all three constraints simultaneously;
    # combining matching/section + notch.lc_series_shunt solves it cleanly.
    spec = {
        "band": {"start": 0.8, "stop": 2.2, "unit": "GHz"},
        "source_z0": 50.0,
        "load_z0": 120.0,
        "max_elements": 4,
        "objectives": [
            {
                "expr": "dB(S(1,1))",
                "direction": "minimize",
                "band": {"start": 0.95, "stop": 1.05, "unit": "GHz"},
            }
        ],
        "constraints": [
            {
                "expr": "dB(S(1,1))",
                "op": "<=",
                "value": -15.0,
                "band": {"start": 0.95, "stop": 1.05, "unit": "GHz"},
            },
            {
                "expr": "dB(S(2,1))",
                "op": ">=",
                "value": -1.0,
                "band": {"start": 0.95, "stop": 1.05, "unit": "GHz"},
            },
            {
                "expr": "dB(S(2,1))",
                "op": "<=",
                "value": -25.0,
                "at": 1.5,
                "at_unit": "GHz",
            },
        ],
        "n_samples": 128,
        "refine_rounds": 2,
        "tolerance_pct": 0.0,
        "seed": 42,
        "top_k": 5,
    }

    single_only = design_search.run_design_search_handler({**spec, "allow_combinations": False})
    ok(single_only.get("ok") is True, f"single-only search failed: {single_only}")
    eq(single_only["verdict"], "unreachable_in_library",
       f"single topologies alone should not satisfy passband+sharp notch, got {single_only['verdict']}")
    eq(single_only["combinations_evaluated"], 0, "allow_combinations=False must evaluate 0 combos")

    combo_res = design_search.run_design_search_handler({**spec, "allow_combinations": True})
    ok(combo_res.get("ok") is True, f"combination search failed: {combo_res}")
    eq(combo_res["verdict"], "reachable",
       f"2-stage combination search should solve passband+notch, got {combo_res}")
    ok(combo_res["combinations_evaluated"] >= 1, "must evaluate 2-stage combinations")
    ok(combo_res["elapsed_ms"] < 5000.0, f"combination search too slow: {combo_res['elapsed_ms']}ms")

    best = combo_res["top_candidates"][0]
    ok(best["feasible"] is True, f"top combination candidate must be feasible: {best}")
    eq(best["is_combination"], True, "top candidate must be flagged is_combination=True")
    ok(" + " in best["topology_id"], f"combination topology_id must contain ' + ', got {best['topology_id']}")
    ok("notch.lc_series_shunt" in best["topology_id"],
       f"expected notch.lc_series_shunt in winning combo, got {best['topology_id']}")
    ok(best["n_elements"] <= 4, f"combined n_elements must respect max_elements=4, got {best['n_elements']}")

    cand1 = design_search.get_search_candidate(combo_res["search_id"], rank=1)
    ok(cand1 is not None, "persisted combination candidate must be retrievable")
    eq(cand1["is_combination"], True, "persisted candidate carries is_combination=True")
    valid, probs = circuit_ir.validate_ir(cand1["ir"])
    ok(valid, f"persisted combination IR failed validation: {probs}")


def test_evaluate_circuit_phase_summary():
    # 1. 3rd-order Butterworth LPF -> "lag" phase trend and positive group delay
    res_lpf = design_search.evaluate_circuit_handler({
        "topology_id": "filter.lpf_3rd",
        "seed_id": "butterworth_fc",
        "seed_context": {"fc": 1e9, "Z0": 50.0},
        "band": {"start": 0.1, "stop": 5.0, "unit": "GHz"},
        "n_points": 101,
    })
    ok(res_lpf.get("ok") is True, f"LPF evaluate failed: {res_lpf}")
    ps = res_lpf.get("phase_summary")
    ok(isinstance(ps, dict), f"phase_summary missing or not dict: {ps}")
    for key in (
        "s21_phase_deg_start",
        "s21_phase_deg_stop",
        "s21_unwrapped_delta_deg",
        "phase_trend",
        "group_delay_ns_mean",
        "group_delay_flatness_ns",
    ):
        ok(key in ps, f"missing {key} in phase_summary")
    eq(ps["phase_trend"], "lag", f"LPF must show lag phase_trend, got {ps}")
    ok(ps["s21_unwrapped_delta_deg"] < -100.0, f"LPF should have strong negative phase delta: {ps}")
    ok(ps["group_delay_ns_mean"] is not None and ps["group_delay_ns_mean"] > 0.0,
       f"LPF must have positive group delay, got {ps}")
    ok(ps["group_delay_flatness_ns"] is not None and ps["group_delay_flatness_ns"] >= 0.0,
       f"LPF group_delay_flatness_ns must be >= 0, got {ps}")

    # 2. Purely resistive series_R -> "flat" phase trend and ~0 group delay
    res_r = design_search.evaluate_circuit_handler({
        "topology_id": "series_R",
        "values": {"R1": 50.0},
        "band": {"start": 0.5, "stop": 2.5, "unit": "GHz"},
        "n_points": 51,
    })
    ok(res_r.get("ok") is True, f"series_R evaluate failed: {res_r}")
    ps_r = res_r["phase_summary"]
    eq(ps_r["phase_trend"], "flat", f"pure resistor must show flat phase_trend, got {ps_r}")
    ok(abs(ps_r["group_delay_ns_mean"]) < 1e-6, f"pure resistor must have ~0 group delay: {ps_r}")

    # 3. Quarter-wave 50-Ohm TLIN (E=90 deg @ 1 GHz) -> constant 0.25 ns group delay
    tlin_ir = {
        "schema": "ads-agent-circuit-linear",
        "schema_version": "0.1",
        "ports": [
            {"num": 1, "node": "P1", "z0": 50.0},
            {"num": 2, "node": "P2", "z0": 50.0},
        ],
        "elements": [
            {"id": "TL1", "kind": "TLIN", "nodes": ["P1", "P2"],
             "params": {"Z0": 50.0, "E": 90.0, "F": 1e9, "A": 0.0}},
        ],
    }
    res_tl = design_search.evaluate_circuit_handler({
        "circuit": tlin_ir,
        "band": {"start": 0.1, "stop": 1.1, "unit": "GHz"},
        "n_points": 51,
    })
    ok(res_tl.get("ok") is True, f"TLIN evaluate failed: {res_tl}")
    ps_tl = res_tl["phase_summary"]
    eq(ps_tl["phase_trend"], "lag", "TLIN must show lag trend")
    ok(abs(ps_tl["group_delay_ns_mean"] - 0.25) < 1e-3,
       f"quarter-wave@1GHz TLIN group delay should be 0.25 ns, got {ps_tl}")
    ok(ps_tl["group_delay_flatness_ns"] < 1e-3,
       f"lossless matched TLIN group delay should be flat, got {ps_tl}")

    # 4. 1-port circuit -> phase_summary is None
    res_1p = design_search.evaluate_circuit_handler({
        "topology_id": "feed.rf_choke_bypass",
        "band": {"start": 1.0, "stop": 2.0, "unit": "GHz"},
        "n_points": 21,
    })
    ok(res_1p.get("ok") is True, f"1-port evaluate failed: {res_1p}")
    eq(res_1p["phase_summary"], None, "1-port circuit should have phase_summary=None")

    # 5. Verify numpy fallback path when linsolve.phase_summary is absent
    orig_ps_fn = getattr(linsolve, "phase_summary", None)
    try:
        if orig_ps_fn is not None:
            delattr(linsolve, "phase_summary")
        res_fb = design_search.evaluate_circuit_handler({
            "topology_id": "filter.lpf_3rd",
            "seed_id": "butterworth_fc",
            "seed_context": {"fc": 1e9, "Z0": 50.0},
            "band": {"start": 0.1, "stop": 5.0, "unit": "GHz"},
            "n_points": 101,
        })
        ok(res_fb.get("ok") is True, f"fallback evaluate failed: {res_fb}")
        eq(res_fb["phase_summary"]["phase_trend"], "lag", "fallback LPF phase_trend must be lag")
        ok(res_fb["phase_summary"]["group_delay_ns_mean"] > 0.0, "fallback LPF group delay > 0")
    finally:
        if orig_ps_fn is not None:
            linsolve.phase_summary = orig_ps_fn


def test_run_design_search_auto_escalate():
    had_mod = "boundary_explore" in sys.modules
    orig_mod = sys.modules.get("boundary_explore")
    captured_calls = []

    fake_mod = types.ModuleType("boundary_explore")

    def fake_explore(args=None):
        captured_calls.append(dict(args or {}))
        return {
            "ok": True,
            "search_id": "expl_mock_123456",
            "mode": "explore",
            "analytic_prescreen_only": True,
            "ads_verified": False,
            "verdict": "reachable",
            "verdict_note": "Mock Mode-2 exploration found a custom structure.",
            "top_candidates": [
                {
                    "rank": 1,
                    "structure_id": "custom_mock_3el",
                    "n_elements": 3,
                    "feasible": True,
                    "objective": -18.5,
                    "max_violation": 0.0,
                }
            ],
        }

    fake_mod.run_boundary_exploration_handler = fake_explore

    try:
        sys.modules["boundary_explore"] = fake_mod

        # Case A: unreachable_in_library + auto_escalate=True -> MUST trigger escalation
        unreachable_args = {
            "band": {"start": 1.0, "stop": 2.0, "unit": "GHz"},
            "classes": ["filter", "matching"],
            "objectives": [{"expr": "dB(S(2,1))", "direction": "maximize"}],
            "constraints": [{"expr": "dB(S(2,1))", "op": ">=", "value": 10.0}],
            "max_elements": 4,
            "source_z0": 50.0,
            "load_z0": 75.0,
            "n_samples": 32,
            "refine_rounds": 1,
            "tolerance_pct": 0.0,
            "seed": 17,
            "allow_combinations": False,
            "auto_escalate": True,
            "include_learned": True,
        }
        res_esc = design_search.run_design_search_handler(unreachable_args)
        ok(res_esc.get("ok") is True, f"auto_escalate search failed: {res_esc}")
        eq(len(captured_calls), 1, f"expected exactly 1 escalation call, got {len(captured_calls)}")
        call = captured_calls[0]
        eq(call["band"], unreachable_args["band"], "escalated band matches")
        eq(call["objectives"], unreachable_args["objectives"], "escalated objectives match")
        eq(call["constraints"], unreachable_args["constraints"], "escalated constraints match")
        eq(call["max_elements"], 4, "escalated max_elements matches")
        eq(call["source_z0"], 50.0, "escalated source_z0 matches")
        eq(call["load_z0"], 75.0, "escalated load_z0 matches")
        eq(call["seed"], 17, "escalated seed matches")

        eq(res_esc["escalated_to_explore"], True, "escalated_to_explore must be True")
        ok(isinstance(res_esc.get("exploration_result"), dict), "exploration_result must be present")
        eq(res_esc["search_id"], "expl_mock_123456", "promoted search_id from exploration")
        eq(res_esc["verdict"], "reachable", "promoted verdict from exploration")
        eq(res_esc["top_candidates"][0]["structure_id"], "custom_mock_3el", "promoted top_candidates")
        ok(isinstance(res_esc.get("mode1_summary"), dict), "mode1_summary must be preserved")
        eq(res_esc["mode1_summary"]["verdict"], "unreachable_in_library",
           "mode1_summary must preserve why Mode 1 escalated")

        # Case B: reachable + auto_escalate=True -> MUST NOT trigger escalation
        captured_calls.clear()
        res_reach = design_search.run_design_search_handler({
            "band": {"start": 0.1, "stop": 5.0, "unit": "GHz"},
            "topology_ids": ["filter.lpf_3rd"],
            "objectives": [
                {"expr": "dB(S(1,1))", "direction": "minimize",
                 "band": {"start": 0.1, "stop": 0.5, "unit": "GHz"}},
            ],
            "constraints": [
                {"expr": "dB(S(2,1))", "op": ">=", "value": -1.0,
                 "band": {"start": 0.1, "stop": 0.5, "unit": "GHz"}},
                {"expr": "dB(S(2,1))", "op": "<=", "value": -20.0,
                 "band": {"start": 2.5, "stop": 5.0, "unit": "GHz"}},
            ],
            "n_samples": 96,
            "refine_rounds": 1,
            "tolerance_pct": 0.0,
            "seed": 42,
            "auto_escalate": True,
        })
        ok(res_reach.get("ok") is True, f"reachable search failed: {res_reach}")
        eq(res_reach["verdict"], "reachable", "expected reachable verdict")
        eq(len(captured_calls), 0, "auto_escalate must NOT trigger when Mode 1 is reachable")
        eq(res_reach["escalated_to_explore"], False, "escalated_to_explore must be False")
        ok("exploration_result" not in res_reach, "no exploration_result when not escalated")

        # Case C: boundary_explore unavailable -> graceful non-crashing report
        sys.modules["boundary_explore"] = None  # forces ImportError on import
        res_missing = design_search.run_design_search_handler(unreachable_args)
        ok(res_missing.get("ok") is True, f"missing boundary_explore must not crash: {res_missing}")
        eq(res_missing["escalated_to_explore"], False, "escalated_to_explore False when unavailable")
        ok("escalation_error" in res_missing, "escalation_error must report unavailable module")
        ok(isinstance(res_missing.get("mode1_summary"), dict), "mode1_summary preserved on fallback")
    finally:
        if had_mod:
            sys.modules["boundary_explore"] = orig_mod
        else:
            sys.modules.pop("boundary_explore", None)


def test_rank_key_prefers_better_objective_over_single_topologies():
    """排序修正（2026-11-30 复审）：可行且稳健率相同时，目标值优先于"单拓扑优先"。"""
    single = {"feasible": True, "sensitivity": {"robust_pass_rate": 1.0},
              "objective": 23.4, "n_elements": 3, "topology_id": "attenuator.pi",
              "is_combination": False}
    combo = {"feasible": True, "sensitivity": {"robust_pass_rate": 1.0},
             "objective": 0.2, "n_elements": 5, "topology_id": "a + b",
             "is_combination": True}
    ranked = sorted([single, combo], key=design_search._candidate_rank_key)
    eq(ranked[0]["topology_id"], "a + b", "目标值更好的组合必须排在单拓扑前面")
    # 平手时（目标值相同），仍偏好元件数少的简单结构
    combo2 = dict(combo, objective=23.4)
    ranked_tie = sorted([single, combo2], key=design_search._candidate_rank_key)
    eq(ranked_tie[0]["topology_id"], "attenuator.pi", "平手时偏好更简单的结构")


def test_vacuous_spec_reports_unreachable_via_thru_baseline():
    """退化规格守卫：一根 1 mΩ 直通都满足全部约束、且库内最优不优于直通时，
    "可达"没有意义，必须如实判 unreachable_in_library（auto 模式据此升级模式二）。"""
    band = {"start": 0.5, "stop": 2.0, "unit": "GHz"}
    res = design_search.run_design_search_handler({
        "band": band,
        "objectives": [{"expr": "dB(S(2,1))", "direction": "maximize", "kind": "min_in_band",
                        "band": band}],
        "constraints": [{"expr": "dB(S(2,1))", "op": ">=", "value": -3.0, "kind": "min_in_band",
                         "band": band}],
        "topology_ids": ["dc_block", "series_C"],
        "n_samples": 32, "refine_rounds": 0, "tolerance_pct": 0.0, "seed": 5, "top_k": 3,
    })
    ok(res.get("ok") is True, f"search failed: {res}")
    eq(res["verdict"], "unreachable_in_library",
       f"vacuous spec must not be reachable, got {res['verdict']}")
    contains(res["verdict_note"], "直通", "note 必须解释是按直通基线判的")
    eq((res.get("baseline_thru") or {}).get("degenerate_spec"), True)


def test_load_s1p_single_port_search_and_validation():
    band = {"start": 0.5, "stop": 2.0, "unit": "GHz"}
    with tempfile.TemporaryDirectory(prefix="m1_load_") as td:
        s1p = os.path.join(td, "ant.s1p")
        rows = "\n".join(f"{f} {re_} {im_}" for f, re_, im_ in
                         ((0.5, -0.20, -0.30), (1.0, -0.10, -0.50), (2.0, 0.05, -0.60)))
        with open(s1p, "w", encoding="utf-8") as fp:
            fp.write("# GHz S RI R 50\n" + rows + "\n")
        base = {
            "band": band,
            "objectives": [{"expr": "dB(S(1,1))", "direction": "minimize", "kind": "min_in_band",
                            "band": band}],
            "constraints": [{"expr": "dB(S(1,1))", "op": "<=", "value": -6.0, "kind": "max_in_band",
                             "band": band}],
            "load_s1p": s1p, "n_samples": 48, "refine_rounds": 1,
            "tolerance_pct": 0.0, "seed": 11, "top_k": 3, "max_combinations": 4,
        }
        res = design_search.run_design_search_handler(base)
        ok(res.get("ok") is True, f"load_s1p search failed: {res}")
        # 2026-12-01：对数维往返落到变量下界外一两个 ulp 的取值已在出对数空间后夹回，
        # 全库不允许任何候选因范围检查失败（失败清单必须为空）。
        eq(res.get("candidates_failed"), 0,
           f"no candidate may fail: {res.get('candidate_failures')}")
        for f_item in res.get("candidate_failures") or []:
            ok(f_item.get("topology_id") and f_item.get("error"),
               f"failure entries must carry id+reason: {f_item}")
        rec = design_search.load_search_result(res["search_id"])
        eq((rec["spec"].get("load_s1p") or {}).get("file"), s1p, "spec 必须冻结负载路径")
        ok(len(rec["candidates"]) >= 1, "at least one candidate must be evaluated")
        cand = rec["candidates"][0]
        eq(len(cand["ir"]["ports"]), 1, "接固定负载后候选 IR 必须是单端口形态")
        ok(any(el["kind"] == "S1P" for el in cand["ir"]["elements"]),
           "候选 IR 必须带 S1P 负载元件")
        bad = design_search.run_design_search_handler(
            dict(base, objectives=[{"expr": "dB(S(2,1))", "direction": "maximize",
                                    "kind": "min_in_band", "band": band}]))
        ok("error" in bad and "单端口" in bad["error"], f"负载形态下 S21 指标必须报错: {bad}")


def test_evaluate_circuit_with_fixed_load():
    with tempfile.TemporaryDirectory(prefix="m1_eval_") as td:
        s1p = os.path.join(td, "load.s1p")
        with open(s1p, "w", encoding="utf-8") as fp:
            fp.write("# GHz S RI R 50\n0.5 -0.2 -0.3\n1.0 -0.1 -0.5\n2.0 0.05 -0.6\n")
        res = design_search.evaluate_circuit_handler({
            "topology_id": "series_L", "values": {"L1": 10.0},
            "band": {"start": 0.5, "stop": 2.0, "unit": "GHz"}, "n_points": 21,
            "load_s1p": s1p, "source_z0": 50.0,
        })
        ok(res.get("ok") is True, f"evaluate with load failed: {res}")
        eq(res["n_ports"], 1, "固定负载快评是单端口形态")
        ok("load_s1p" in res, "结果必须回显负载 spec")


def test_candidate_failures_are_surfaced():
    """单拓扑失败不再静默：失败清单必须带拓扑 ID 与原因。"""
    original = design_search._search_single_topology

    def flaky(entry, *a, **k):
        if entry["id"] == "series_R":
            raise RuntimeError("boom-for-test")
        return original(entry, *a, **k)

    design_search._search_single_topology = flaky
    try:
        res = design_search.run_design_search_handler({
            "band": {"start": 1.0, "stop": 2.0, "unit": "GHz"},
            "objectives": [{"expr": "dB(S(1,1))", "direction": "minimize", "kind": "min_in_band",
                            "band": {"start": 1.0, "stop": 2.0, "unit": "GHz"}}],
            "topology_ids": ["series_R", "series_C"],
            "n_samples": 16, "refine_rounds": 0, "tolerance_pct": 0.0, "seed": 3,
        })
    finally:
        design_search._search_single_topology = original
    ok(res.get("ok") is True, f"一个拓扑失败不能拖垮整轮: {res}")
    eq(res.get("candidates_failed"), 1, f"expected 1 failure, got {res.get('candidate_failures')}")
    eq(res["candidate_failures"][0]["topology_id"], "series_R")
    contains(res["candidate_failures"][0]["error"], "boom-for-test")


def test_cascade_topologies_three_stage_merge():
    """三节 cascade_topologies：变量前缀 s{k}_、bindings、stages 元信息与 IR normalize 都要正确。"""
    entries = [
        topology_lib.get("matching.l_lowpass"),
        topology_lib.get("notch.lc_series_shunt"),
        topology_lib.get("matching.pi_network"),
    ]
    vals = [
        {"L1": 9.4, "C1": 1.6},
        {"L1": 14.0, "C1": 0.8},
        {"C1": 2.0, "L1": 10.0, "C2": 1.5},
    ]
    combo_ir, meta = design_search.cascade_topologies(entries, vals)
    valid, probs = circuit_ir.validate_ir(combo_ir)
    ok(valid, f"3-stage cascaded IR must normalize/validate: {probs}")
    eq(len(combo_ir["ports"]), 2, "3-stage cascade keeps 2 outer ports")
    eq(combo_ir["name"], "matching.l_lowpass + notch.lc_series_shunt + matching.pi_network",
       "3-stage cascade name joins all stage ids")

    eids = {el["id"] for el in combo_ir["elements"]}
    # 各级同名元件靠 s{k}_ 前缀消除冲突
    ok({"s1_L1", "s1_C1", "s2_L1", "s2_C1", "s2_W1", "s3_C1", "s3_L1", "s3_C2"}.issubset(eids),
       f"prefixed stage element IDs expected, got {sorted(eids)}")

    expected_vars = {
        1: ("L1", "C1"),
        2: ("L1", "C1"),
        3: ("C1", "L1", "C2"),
    }
    for k, vnames in expected_vars.items():
        for vname in vnames:
            prefixed = f"s{k}_{vname}"
            ok(prefixed in meta, f"missing prefixed variable {prefixed} in merged meta")
            spec = meta[prefixed]
            eq(spec["stage"], k, f"{prefixed} meta.stage must be {k}")
            eq(spec["orig_var"], vname, f"{prefixed} meta.orig_var must be {vname}")
            eq(spec["topology_id"], entries[k - 1]["id"], f"{prefixed} meta.topology_id")
            ok(bool(spec.get("bindings")), f"{prefixed} must carry element bindings")
            for b in spec["bindings"]:
                ok(b["element_id"] in eids,
                   f"{prefixed} binding target {b['element_id']} must exist in IR")
                ok(b["element_id"].startswith(f"s{k}_"),
                   f"{prefixed} binding must point into stage {k}: {b['element_id']}")

    # 联合 solve_batch：三节变量同时覆写，S 参数有限
    np = linsolve._np()
    freqs = np.array([0.5e9, 1.2e9, 2.4e9, 5.0e9], dtype=float)
    overrides = [{
        "s1_L1": {"L": 9.4e-9}, "s1_C1": {"C": 1.6e-12},
        "s2_L1": {"L": 14e-9}, "s2_C1": {"C": 0.8e-12},
        "s3_C1": {"C": 2e-12}, "s3_L1": {"L": 10e-9}, "s3_C2": {"C": 1.5e-12},
    }]
    S = linsolve.solve_batch(combo_ir, freqs, overrides)
    eq(S.shape, (1, len(freqs), 2, 2), "3-stage joint solve_batch shape")
    ok(np.all(np.isfinite(S)), "3-stage joint solve_batch S must be finite")

    # 列表形式不带 values 时等价于逐级默认值，且与两参旧签名结果一致
    ir_def, meta_def = design_search.cascade_topologies(entries)
    for k, vnames in expected_vars.items():
        for vname in vnames:
            ok(f"s{k}_{vname}" in meta_def, f"default-values list form must keep meta keys")
    raised_len = False
    try:
        design_search.cascade_topologies(entries, vals[:2])
    except ValueError:
        raised_len = True
    ok(raised_len, "values list length mismatch must raise ValueError")


def test_cascade_topologies_legacy_two_arg_signature():
    """旧两参签名 cascade_topologies(a, b[, va, vb]) 回归不破，且与列表形式一致。"""
    entry_a = topology_lib.get("matching.l_lowpass")
    entry_b = topology_lib.get("notch.lc_series_shunt")

    ir_legacy, meta_legacy = design_search.cascade_topologies(entry_a, entry_b)
    ir_list, meta_list = design_search.cascade_topologies([entry_a, entry_b])
    eq(ir_legacy["elements"], ir_list["elements"], "legacy 2-arg IR equals list-form IR")
    eq(meta_legacy, meta_list, "legacy 2-arg meta equals list-form meta")
    ok("s1_L1" in meta_legacy and "s2_L1" in meta_legacy, "legacy meta keeps s1_/s2_ prefixes")

    ir_v, meta_v = design_search.cascade_topologies(
        entry_a, entry_b, {"L1": 9.4, "C1": 1.6}, {"L1": 14.0, "C1": 0.8})
    eids = {el["id"] for el in ir_v["elements"]}
    ok({"s1_L1", "s1_C1", "s2_L1", "s2_C1"}.issubset(eids),
       f"legacy 4-arg call must produce prefixed IDs, got {sorted(eids)}")
    ok("s1_L1" in meta_v and "s2_L1" in meta_v, "legacy 4-arg call keeps merged meta")

    # ID 字符串形式依旧接受
    ir_ids, meta_ids = design_search.cascade_topologies("matching.l_lowpass", "notch.lc_series_shunt")
    eq(ir_ids["elements"], ir_legacy["elements"], "string-ID legacy call resolves same entries")
    ok(bool(meta_ids), "string-ID legacy call returns merged meta")


def test_run_design_search_three_stage_combinations():
    """端到端三节组合搜索：4 拓扑小池 + max_stages=3，评估里必须出现三节组合，且固定 seed 下两次运行结果一致。"""
    spec = {
        "band": {"start": 0.5, "stop": 6.0, "unit": "GHz"},
        "topology_ids": ["filter.lpf_5th", "notch.lc_series_shunt",
                         "matching.l_lowpass", "matching.pi_network"],
        "max_stages": 3,
        "objectives": [
            {"expr": "dB(S(2,1))", "direction": "maximize",
             "band": {"start": 0.5, "stop": 2.4, "unit": "GHz"}},
        ],
        "constraints": [
            {"expr": "dB(S(2,1))", "op": ">=", "value": -1.0,
             "band": {"start": 0.5, "stop": 2.4, "unit": "GHz"}},
            {"expr": "dB(S(1,1))", "op": "<=", "value": -10.0,
             "band": {"start": 0.5, "stop": 2.4, "unit": "GHz"}},
            {"expr": "dB(S(2,1))", "op": "<=", "value": -20.0,
             "band": {"start": 4.8, "stop": 6.0, "unit": "GHz"}},
        ],
        "n_samples": 96,
        "refine_rounds": 1,
        "tolerance_pct": 0.0,
        "seed": 42,
        "top_k": 5,
    }

    res1 = design_search.run_design_search_handler(spec)
    ok(res1.get("ok") is True, f"3-stage combination search failed: {res1}")

    rec = design_search.load_search_result(res1["search_id"])
    ok(rec is not None, "3-stage search record must be persisted")
    combos = [c for c in rec["candidates"] if c.get("is_combination")]
    ok(len(combos) >= 1, f"expected evaluated combinations, got {len(combos)}")
    tri = [c for c in combos if len(c.get("stages") or []) == 3]
    ok(len(tri) >= 1,
       f"expected at least one 3-stage combination, got {[c['topology_id'] for c in combos]}")
    tri_cand = tri[0]
    eq(sorted(tri_cand["stages"]), sorted(set(tri_cand["stages"])),
       "3-stage combo stages must be distinct topology ids")
    for sid in tri_cand["stages"]:
        ok(sid in spec["topology_ids"], f"3-stage combo stage {sid} must come from the pool")
    eq(tri_cand["n_elements"],
       sum(topology_lib.element_count(topology_lib.get(sid)) for sid in tri_cand["stages"]),
       "3-stage combo n_elements must be the sum over stages")
    valid, probs = circuit_ir.validate_ir(tri_cand["ir"])
    ok(valid, f"3-stage combo IR must validate: {probs}")
    ok("s3_" in " ".join(el["id"] for el in tri_cand["ir"]["elements"]),
       "3-stage combo IR must contain stage-3 prefixed elements")

    # 固定 seed：两次运行 verdict 与第一名必须一致（穷举顺序稳定）
    res2 = design_search.run_design_search_handler(spec)
    ok(res2.get("ok") is True, f"second 3-stage run failed: {res2}")
    eq(res2["verdict"], res1["verdict"],
       f"fixed seed must give stable verdict: {res1['verdict']} vs {res2['verdict']}")
    eq(res2["top_candidates"][0]["topology_id"], res1["top_candidates"][0]["topology_id"],
       f"fixed seed must give stable #1: {res1['top_candidates'][0]['topology_id']} "
       f"vs {res2['top_candidates'][0]['topology_id']}")
    eq(res2["combinations_evaluated"], res1["combinations_evaluated"],
       "fixed seed must evaluate the same number of combinations")


def test_run_design_search_three_stage_combinations_disabled():
    """max_stages=3 但 max_combinations=0：不选不评任何组合。"""
    band_pb = {"start": 0.5, "stop": 2.4, "unit": "GHz"}
    band_sb = {"start": 4.8, "stop": 6.0, "unit": "GHz"}
    res = design_search.run_design_search_handler({
        "band": {"start": 0.5, "stop": 6.0, "unit": "GHz"},
        "topology_ids": ["filter.lpf_5th", "notch.lc_series_shunt",
                         "matching.l_lowpass", "matching.pi_network"],
        "max_stages": 3,
        "max_combinations": 0,
        "objectives": [{"expr": "dB(S(2,1))", "direction": "maximize", "band": band_pb}],
        "constraints": [
            {"expr": "dB(S(2,1))", "op": ">=", "value": -1.0, "band": band_pb},
            {"expr": "dB(S(1,1))", "op": "<=", "value": -10.0, "band": band_pb},
            {"expr": "dB(S(2,1))", "op": "<=", "value": -20.0, "band": band_sb},
        ],
        "n_samples": 32,
        "refine_rounds": 0,
        "tolerance_pct": 0.0,
        "seed": 7,
    })
    ok(res.get("ok") is True, f"max_combinations=0 search failed: {res}")
    eq(res["combinations_evaluated"], 0, "max_combinations=0 must evaluate 0 combinations")
    rec = design_search.load_search_result(res["search_id"])
    ok(rec is not None, "record must persist for combination-disabled run")
    eq(rec["spec"]["allow_combinations"], False,
       "frozen spec must record combinations disabled when max_combinations=0")
    ok(all(not c.get("is_combination") for c in rec["candidates"]),
       "no candidate may be a combination when max_combinations=0")
    ok(all(len(c.get("stages") or []) == 0 for c in rec["candidates"]),
       "no candidate may carry stages when max_combinations=0")


def test_ads_verify_top_k_wiring_and_flags():
    """迭代 4：ads_verify_top_k 接线——复核就地置位候选标志并贯通记录/响应。"""
    calls = {"n": 0}

    def fake_verify(candidates, freqs_hz, obj_items, con_items, global_band, top_n,
                    timeout_s=120.0):
        calls["n"] += 1
        eq(top_n, 2, "top_n 应取 ads_verify_top_k")
        for c in candidates[:top_n]:
            c["ads_verify"] = {"ran": True, "ok": True, "status": "ok",
                               "agreed": True, "ads_metrics": [], "max_metric_dev": 0.01,
                               "elapsed_ms": 1.0}
            c["ads_verified"] = True
            c["ads_mismatch"] = False
        return {"requested": top_n, "succeeded": top_n, "agreed": top_n, "wall_ms": 5.0}

    original = design_search._ads_verify_top_candidates
    design_search._ads_verify_top_candidates = fake_verify
    try:
        res = design_search.run_design_search_handler({
            "band": {"start": 1.0, "stop": 2.0, "unit": "GHz"},
            "objectives": [{"expr": "dB(S(1,1))", "direction": "minimize", "kind": "min_in_band",
                            "band": {"start": 1.0, "stop": 2.0, "unit": "GHz"}}],
            "topology_ids": ["dc_block", "series_C"],
            "n_samples": 16, "refine_rounds": 0, "tolerance_pct": 0.0, "seed": 3,
            "ads_verify_top_k": 2,
        })
    finally:
        design_search._ads_verify_top_candidates = original
    ok(res.get("ok") is True, f"search failed: {res}")
    eq(calls["n"], 1, "复核函数应被调用一次")
    eq(res.get("ads_verified"), True, "全部复核一致时响应级 ads_verified 应为 True")
    summ = res.get("ads_verify") or {}
    eq(summ.get("requested"), 2)
    contains(res.get("note") or "", "真实 ADS", "note 应注明候选已经过真实 ADS 复核")
    ok(sum((1 for c in res["top_candidates"] if c.get("ads_verified"))) >= 1,
       "compact 候选应带 ads_verified 标志")
    rec = design_search.load_search_result(res["search_id"])
    eq((rec.get("spec") or {}).get("ads_verify_top_k"), 2, "spec 应冻结复核参数")
    ok(rec.get("ads_verify") is not None, "记录应持久化 ads_verify 摘要")


def test_ads_verify_top_k_default_off():
    """默认关闭：不触复核、响应与既有形状完全一致。"""
    res = design_search.run_design_search_handler({
        "band": {"start": 1.0, "stop": 2.0, "unit": "GHz"},
        "objectives": [{"expr": "dB(S(1,1))", "direction": "minimize", "kind": "min_in_band",
                        "band": {"start": 1.0, "stop": 2.0, "unit": "GHz"}}],
        "topology_ids": ["dc_block"],
        "n_samples": 16, "refine_rounds": 0, "tolerance_pct": 0.0, "seed": 3,
    })
    ok(res.get("ok") is True)
    eq(res.get("ads_verify"), None, "默认不跑复核")
    eq(res.get("ads_verified"), False, "默认响应级 ads_verified 保持 False")
    ok(all(not c.get("ads_verified") for c in res["top_candidates"]),
       "未复核候选不得带 ads_verified")


def test_ads_verify_mismatch_marks_candidate():
    """复核跑成功但指标超出容差：ads_verified 保持 False、ads_mismatch=True。"""
    original = design_search._ads_verify_top_candidates

    def disagreeing(candidates, *a, **k):
        for c in candidates[:1]:
            c["ads_verify"] = {"ran": True, "ok": True, "status": "ok",
                               "agreed": False, "ads_metrics": [], "max_metric_dev": 3.3,
                               "elapsed_ms": 1.0}
            c["ads_verified"] = False
            c["ads_mismatch"] = True
        return {"requested": 1, "succeeded": 1, "agreed": 0, "wall_ms": 5.0}

    design_search._ads_verify_top_candidates = disagreeing
    try:
        res = design_search.run_design_search_handler({
            "band": {"start": 1.0, "stop": 2.0, "unit": "GHz"},
            "objectives": [{"expr": "dB(S(1,1))", "direction": "minimize", "kind": "min_in_band",
                            "band": {"start": 1.0, "stop": 2.0, "unit": "GHz"}}],
            "topology_ids": ["dc_block", "series_C"],
            "n_samples": 16, "refine_rounds": 0, "tolerance_pct": 0.0, "seed": 3,
            "ads_verify_top_k": 1,
        })
    finally:
        design_search._ads_verify_top_candidates = original
    ok(res.get("ok") is True)
    eq(res.get("ads_verified"), False, "存在不一致时响应级不得置 True")
    top = res["top_candidates"][0]
    eq(top.get("ads_mismatch"), True, "不一致候选必须带 ads_mismatch")
    not_contains(res.get("note") or "", "已签核", "存在不一致时 note 不得宣称已签核")


if __name__ == "__main__":
    raise SystemExit(run(globals(), title="design_search (Mode-1 拓扑检索与快评搜索)"))
