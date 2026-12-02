# -*- coding: utf-8 -*-
"""Tests for backend/rf_invariants.py (RF Signal-Path Theory & Physical Invariants)."""

from __future__ import annotations

from _harness import add_path, contains, eq, ok, run

add_path("backend")

import rf_invariants  # noqa: E402
import topology_lib  # noqa: E402


def _make_ir(elements: list[dict], ports: list[dict] | None = None) -> dict:
    if ports is None:
        ports = [
            {"num": 1, "node": "P1", "z0": 50.0},
            {"num": 2, "node": "P2", "z0": 50.0},
        ]
    return {
        "schema": "ads-agent-circuit-linear",
        "schema_version": "0.1",
        "ports": ports,
        "elements": elements,
    }


def test_element_effects_table_and_query():
    expected_ids = {
        "series_L", "shunt_L", "series_C", "shunt_C", "series_R", "shunt_R",
        "lc_series_shunt", "lc_parallel_shunt", "lc_series_series", "lc_parallel_series",
        "lr_shunt", "bias_choke_shunt",
    }
    eq(set(rf_invariants.ELEMENT_EFFECTS.keys()), expected_ids, "all 12 RF element cards must exist")

    required_fields = (
        "id", "name", "placement", "dc_effect", "low_freq_effect",
        "high_freq_effect", "phase_effect", "signal_risk", "placement_effects",
    )
    for eid, card in rf_invariants.ELEMENT_EFFECTS.items():
        for field in required_fields:
            ok(field in card and bool(card[field]), f"{eid} missing field {field}")
        eq(card["id"], eid, f"{eid} id consistency")
        ok(card["placement"] in ("series", "shunt"), f"{eid} bad placement {card['placement']}")
        ok(card["phase_effect"] in ("lead", "lag", "zero", "resonant_flip"),
           f"{eid} bad phase_effect {card['phase_effect']}")
        pe = card["placement_effects"]
        ok(isinstance(pe, dict), f"{eid} placement_effects must be dict")
        eq(set(pe.keys()), {"input", "output", "interstage"}, f"{eid} placement_effects keys mismatch")
        for loc in ("input", "output", "interstage"):
            ok(isinstance(pe[loc], str) and len(pe[loc].strip()) >= 30,
               f"{eid} placement_effects[{loc}] too short or non-str")
        # 三个位置的描述必须互不相同，体现不同物理环境差异
        eq(len({pe["input"], pe["output"], pe["interstage"]}), 3,
           f"{eid} placement_effects entries must differ across input/output/interstage")

    all_res = rf_invariants.explain_element_effects("")
    eq(all_res["ok"], True, "empty query ok")
    eq(all_res["count"], 12, "empty query returns all 12 cards")
    # explain_element_effects 返回深拷贝：修改返回卡片里的 placement_effects 不得污染原表
    all_res["cards"][0]["placement_effects"]["input"] = "MUTATED"
    ok(rf_invariants.ELEMENT_EFFECTS[all_res["cards"][0]["id"]]["placement_effects"]["input"] != "MUTATED",
       "explain_element_effects must deep-copy placement_effects")

    exact = rf_invariants.explain_element_effects("bias_choke_shunt")
    eq(exact["count"], 1, "exact id query returns 1 card")
    eq(exact["cards"][0]["id"], "bias_choke_shunt", "exact id matches")
    contains(exact["cards"][0]["signal_risk"], "SRF", "bias choke card explains SRF risk")
    ok(set(exact["cards"][0]["placement_effects"].keys()) == {"input", "output", "interstage"},
       "exact query card carries placement_effects")

    zh_q = rf_invariants.explain_element_effects("陷波")
    ok(zh_q["count"] >= 2, f"Chinese notch query should match >=2 cards, got {zh_q['count']}")
    ids_zh = {c["id"] for c in zh_q["cards"]}
    ok("lc_series_shunt" in ids_zh and "lc_parallel_series" in ids_zh, f"notch cards expected, got {ids_zh}")

    miss = rf_invariants.explain_element_effects("nonexistent_xyz_token")
    eq(miss["count"], 0, "unmatched query returns 0 cards")
    ok("note" in miss, "unmatched query provides helpful note")


def test_disconnected_signal_path_blocked():
    # Two grounded shunts with NO P1->P2 non-ground path
    ir_split = _make_ir([
        {"id": "R1", "kind": "R", "nodes": ["P1", "0"], "params": {"R": 100.0}},
        {"id": "R2", "kind": "R", "nodes": ["P2", "0"], "params": {"R": 100.0}},
    ])
    res = rf_invariants.check_invariants(ir_split, {"start": 1.0, "stop": 2.0, "unit": "GHz"})
    eq(res["ok"], False, "disconnected 2-port must fail ok")
    eq(res["severity"], "block", "disconnected 2-port severity must be block")
    rules = [v["rule"] for v in res["violations"]]
    ok("signal_path_connectivity" in rules, f"expected signal_path_connectivity violation, got {rules}")

    # Port 2 completely unconnected (fails validate_ir too; must not crash)
    ir_open = _make_ir([
        {"id": "R1", "kind": "R", "nodes": ["P1", "0"], "params": {"R": 100.0}},
    ])
    res2 = rf_invariants.check_invariants(ir_open, {"start_hz": 1e9, "stop_hz": 2e9})
    eq(res2["ok"], False, "isolated port 2 must be blocked")
    ok(any(v["rule"] == "signal_path_connectivity" for v in res2["violations"]),
       f"expected signal_path_connectivity, got {res2['violations']}")


def test_shunt_low_impedance_blocks():
    band = {"start": 1.0, "stop": 2.0, "unit": "GHz"}

    # Shunt low L: at 1 GHz, L = 0.5 nH => |XL| = 3.14 Ohm < 0.2*50 = 10 Ohm
    ir_low_l = _make_ir([
        {"id": "W1", "kind": "R", "nodes": ["P1", "P2"], "params": {"R": 1e-3}},
        {"id": "L1", "kind": "L", "nodes": ["P1", "0"], "params": {"L": 0.5e-9}},
    ])
    res_l = rf_invariants.check_invariants(ir_low_l, band, z0=50.0)
    eq(res_l["ok"], False, "shunt low-L must be blocked")
    eq(res_l["severity"], "block", "shunt low-L severity block")
    v_l = [v for v in res_l["violations"] if v["rule"] == "shunt_high_impedance_in_band"]
    ok(len(v_l) == 1 and "L1" in v_l[0]["elements"], f"expected L1 violation, got {res_l['violations']}")

    # Shunt large C: at 2 GHz, C = 50 pF => |XC| = 1.59 Ohm < 10 Ohm
    ir_big_c = _make_ir([
        {"id": "W1", "kind": "R", "nodes": ["P1", "P2"], "params": {"R": 1e-3}},
        {"id": "C1", "kind": "C", "nodes": ["P2", "0"], "params": {"C": 50e-12}},
    ])
    res_c = rf_invariants.check_invariants(ir_big_c, band, z0=50.0)
    eq(res_c["ok"], False, "shunt large-C must be blocked")
    v_c = [v for v in res_c["violations"] if v["rule"] == "shunt_high_impedance_in_band"]
    ok(len(v_c) == 1 and "C1" in v_c[0]["elements"], f"expected C1 violation, got {res_c['violations']}")

    # Shunt low R: R = 5 Ohm < 10 Ohm
    ir_low_r = _make_ir([
        {"id": "W1", "kind": "R", "nodes": ["P1", "P2"], "params": {"R": 1e-3}},
        {"id": "R1", "kind": "R", "nodes": ["P1", "0"], "params": {"R": 5.0}},
    ])
    res_r = rf_invariants.check_invariants(ir_low_r, band, z0=50.0)
    eq(res_r["ok"], False, "shunt low-R must be blocked")
    v_r = [v for v in res_r["violations"] if v["rule"] == "shunt_high_impedance_in_band"]
    ok(len(v_r) == 1 and "R1" in v_r[0]["elements"], f"expected R1 violation, got {res_r['violations']}")
    contains(v_r[0]["message"], "分流", "low-R message explains signal shunting")


def test_series_high_impedance_blocks():
    band = {"start": 1.0, "stop": 2.0, "unit": "GHz"}

    # Series huge L: at 1 GHz, L = 300 nH => |XL| = 1885 Ohm > 20*50 = 1000 Ohm
    ir_big_l = _make_ir([
        {"id": "L1", "kind": "L", "nodes": ["P1", "P2"], "params": {"L": 300e-9}},
    ])
    res_l = rf_invariants.check_invariants(ir_big_l, band, z0=50.0)
    eq(res_l["ok"], False, "series huge-L must be blocked")
    v_l = [v for v in res_l["violations"] if v["rule"] == "series_low_impedance_in_band"]
    ok(len(v_l) == 1 and "L1" in v_l[0]["elements"], f"expected L1 violation, got {res_l['violations']}")

    # Series tiny C: at 2 GHz, C = 0.01 pF => |XC| = 7958 Ohm > 1000 Ohm
    ir_tiny_c = _make_ir([
        {"id": "C1", "kind": "C", "nodes": ["P1", "P2"], "params": {"C": 0.01e-12}},
    ])
    res_c = rf_invariants.check_invariants(ir_tiny_c, band, z0=50.0)
    eq(res_c["ok"], False, "series tiny-C must be blocked")
    v_c = [v for v in res_c["violations"] if v["rule"] == "series_low_impedance_in_band"]
    ok(len(v_c) == 1 and "C1" in v_c[0]["elements"], f"expected C1 violation, got {res_c['violations']}")

    # Series huge R: R = 800 Ohm > 10*50 = 500 Ohm
    ir_big_r = _make_ir([
        {"id": "R1", "kind": "R", "nodes": ["P1", "P2"], "params": {"R": 800.0}},
    ])
    res_r = rf_invariants.check_invariants(ir_big_r, band, z0=50.0)
    eq(res_r["ok"], False, "series huge-R must be blocked")
    v_r = [v for v in res_r["violations"] if v["rule"] == "series_low_impedance_in_band"]
    ok(len(v_r) == 1 and "R1" in v_r[0]["elements"], f"expected R1 violation, got {res_r['violations']}")


def test_valid_l_match_and_lpf_pass():
    # Valid L-match at 1 GHz (50 -> 120 Ohm): L1 = 9.4 nH, C1 = 1.6 pF
    l_entry = topology_lib.get("matching.l_lowpass")
    l_ir = topology_lib.instantiate(l_entry, {"L1": 9.4, "C1": 1.6})
    res_lm = rf_invariants.check_invariants(
        l_ir, {"start": 0.95, "stop": 1.05, "unit": "GHz"}, z0=50.0, require_dc_path=True
    )
    eq(res_lm["ok"], True, f"valid L-match must pass: {res_lm}")
    eq(res_lm["severity"], "pass", f"valid L-match should have zero warnings: {res_lm}")
    eq(res_lm["dc_path_connected"], True, "lowpass L-match has DC path")

    # Valid 3rd-order Butterworth LPF (fc = 1 GHz) checked on passband 0.1-0.5 GHz
    lpf_entry = topology_lib.get("filter.lpf_3rd")
    seeds = topology_lib.seed_values(lpf_entry, "butterworth_fc", {"fc": 1e9, "Z0": 50.0})
    lpf_ir = topology_lib.instantiate(lpf_entry, seeds)
    res_lpf = rf_invariants.check_invariants(
        lpf_ir, {"start": 0.1, "stop": 0.5, "unit": "GHz"}, z0=50.0, require_dc_path=True
    )
    eq(res_lpf["ok"], True, f"valid 3rd-order LPF must pass: {res_lpf}")
    eq(res_lpf["severity"], "pass", f"valid 3rd-order LPF should pass cleanly: {res_lpf}")


def test_dc_path_continuity_check():
    band = {"start": 1.0, "stop": 2.0, "unit": "GHz"}
    # Series DC-blocking cap: valid RF path, no DC path
    ir_cap = _make_ir([
        {"id": "C1", "kind": "C", "nodes": ["P1", "P2"], "params": {"C": 100e-12}},
    ])
    res_info = rf_invariants.check_invariants(ir_cap, band, require_dc_path=False)
    eq(res_info["ok"], True, "series C passes when require_dc_path=False")
    eq(res_info["dc_path_connected"], False, "dc_path_connected must report False")
    ok("dc_path_continuity" in res_info["checked_rules"], "dc_path_continuity checked")

    res_req = rf_invariants.check_invariants(ir_cap, band, require_dc_path=True)
    eq(res_req["ok"], False, "series C must BLOCK when require_dc_path=True")
    eq(res_req["severity"], "block", "severity block")
    ok(any(v["rule"] == "dc_path_continuity" for v in res_req["violations"]),
       f"expected dc_path_continuity violation, got {res_req['violations']}")

    # Series L passes require_dc_path=True
    ir_ind = _make_ir([
        {"id": "L1", "kind": "L", "nodes": ["P1", "P2"], "params": {"L": 5e-9}},
    ])
    res_ind = rf_invariants.check_invariants(ir_ind, band, require_dc_path=True)
    eq(res_ind["ok"], True, "series L passes require_dc_path=True")
    eq(res_ind["dc_path_connected"], True, "series L has DC continuity")


def test_feed_resonance_below_band_guard():
    band = {"start": 0.5, "stop": 1.0, "unit": "GHz"}
    feed_entry = topology_lib.get("feed.rf_choke_bypass")
    # Valid seeded feed at f_low = 0.5 GHz (L ~ 159 nH, C ~ 63.7 pF => f_res = 50 MHz, XL = 500 Ohm)
    vals = topology_lib.seed_values(feed_entry, "band_edges", {"f_low": 0.5e9, "Z0": 50.0})
    good_ir = topology_lib.instantiate(feed_entry, vals)
    res_good = rf_invariants.check_invariants(good_ir, band, z0=50.0, check_srf=False)
    eq(res_good["ok"], True, f"valid RF choke feed must pass: {res_good}")
    eq(res_good["severity"], "pass", f"valid RF choke feed should have no warnings: {res_good}")

    # Bad feed #1: resonance inside operating band (L=20 nH, C=2 pF => f_res = 796 MHz in 0.5-1 GHz)
    bad_res_ir = _make_ir(
        [
            {"id": "L1", "kind": "L", "nodes": ["P1", "nvdd"], "params": {"L": 20e-9}},
            {"id": "C1", "kind": "C", "nodes": ["nvdd", "0"], "params": {"C": 2e-12}},
        ],
        ports=[{"num": 1, "node": "P1", "z0": 50.0}],
    )
    res_bad = rf_invariants.check_invariants(bad_res_ir, band, z0=50.0, check_srf=False)
    eq(res_bad["ok"], False, f"in-band feed resonance must block: {res_bad}")
    ok(any(v["rule"] == "feed_resonance_below_band" for v in res_bad["violations"]),
       f"expected feed_resonance_below_band violation, got {res_bad['violations']}")

    # Bad feed #2: f_res < f_low, but |XL(f_low)| < 3*Z0 (L=15 nH, C=100 pF => f_res=130 MHz, XL=47 Ohm < 150)
    weak_choke_ir = _make_ir(
        [
            {"id": "W1", "kind": "R", "nodes": ["P1", "P2"], "params": {"R": 1e-3}},
            {"id": "L1", "kind": "L", "nodes": ["P1", "n_bias"], "params": {"L": 15e-9}},
            {"id": "C1", "kind": "C", "nodes": ["n_bias", "0"], "params": {"C": 100e-12}},
        ]
    )
    res_weak = rf_invariants.check_invariants(weak_choke_ir, band, z0=50.0, check_srf=False)
    ok(any(w["rule"] == "feed_resonance_below_band" for w in res_weak["warnings"]),
       f"weak choke should emit feed_resonance_below_band warning, got {res_weak}")


def test_self_resonance_srf_warning():
    # L = 40 nH at f_high = 2.5 GHz => L_nH * f_GHz^2 = 40 * 6.25 = 250 > 120 -> WARN
    ir_srf_l = _make_ir([
        {"id": "L1", "kind": "L", "nodes": ["P1", "P2"], "params": {"L": 40e-9}},
    ])
    res_l = rf_invariants.check_invariants(
        ir_srf_l, {"start": 1.0, "stop": 2.5, "unit": "GHz"}, z0=50.0, check_srf=True
    )
    eq(res_l["ok"], True, "SRF risk is a warning, not a hard block")
    eq(res_l["severity"], "warn", f"expected warn severity, got {res_l}")
    ok(any(w["rule"] == "self_resonance_above_band" and "L1" in w["elements"] for w in res_l["warnings"]),
       f"expected SRF warning on L1, got {res_l['warnings']}")

    # check_srf=False suppresses SRF check
    res_no_srf = rf_invariants.check_invariants(
        ir_srf_l, {"start": 1.0, "stop": 2.5, "unit": "GHz"}, z0=50.0, check_srf=False
    )
    eq(res_no_srf["severity"], "pass", "check_srf=False should suppress SRF warning")

    # C = 2000 pF at f_high = 2.5 GHz (> 1000 pF & > 2 GHz) -> WARN
    ir_srf_c = _make_ir([
        {"id": "C1", "kind": "C", "nodes": ["P1", "P2"], "params": {"C": 2000e-12}},
    ])
    res_c = rf_invariants.check_invariants(
        ir_srf_c, {"start": 1.0, "stop": 2.5, "unit": "GHz"}, z0=50.0, check_srf=True
    )
    ok(any(w["rule"] == "self_resonance_above_band" and "C1" in w["elements"] for w in res_c["warnings"]),
       f"expected SRF warning on C1, got {res_c['warnings']}")


def test_active_stability_k_gt_1():
    band = {"start": 1.0, "stop": 3.0, "unit": "GHz"}
    # Passive reciprocal lossless/lossy circuit is unconditionally stable
    ir_pass = _make_ir([
        {"id": "R1", "kind": "R", "nodes": ["P1", "P2"], "params": {"R": 20.0}},
    ])
    res_p = rf_invariants.check_invariants(ir_pass, band, active_stability=True)
    eq(res_p["ok"], True, f"passive resistor must pass active stability: {res_p}")
    ok("stability_k_gt_1" in res_p["checked_rules"], "stability_k_gt_1 must be in checked_rules")

    # Unstabilized high-gm common-source FET with feedback cgd has K < 1
    ir_fet = _make_ir([
        {
            "id": "M1",
            "kind": "FET3",
            "nodes": ["P1", "P2", "0"],
            "params": {
                "gm": 0.12,
                "gds": 0.002,
                "cgs": 0.6e-12,
                "cgd": 0.12e-12,
                "cds": 0.15e-12,
                "tau": 2e-12,
            },
        }
    ])
    res_f = rf_invariants.check_invariants(ir_fet, band, active_stability=True)
    eq(res_f["ok"], False, f"potentially unstable FET must be blocked: {res_f}")
    v_stab = [v for v in res_f["violations"] if v["rule"] == "stability_k_gt_1"]
    ok(len(v_stab) == 1 and "M1" in v_stab[0]["elements"], f"expected stability violation on M1, got {res_f}")


def test_lc_shunt_notch_vs_fullband_short():
    # Narrowband notch inside 0.5-2.0 GHz at f0=1.0 GHz with Zch=100 Ohm -> WARN, not full-band BLOCK
    # L = 100/(2*pi*1e9) = 15.9 nH, C = 1/(2*pi*1e9*100) = 1.59 pF
    ir_notch = _make_ir([
        {"id": "W1", "kind": "R", "nodes": ["P1", "P2"], "params": {"R": 1e-3}},
        {"id": "L1", "kind": "L", "nodes": ["P2", "n1"], "params": {"L": 15.9e-9}},
        {"id": "C1", "kind": "C", "nodes": ["n1", "0"], "params": {"C": 1.59e-12}},
    ])
    res_n = rf_invariants.check_invariants(ir_notch, {"start": 0.5, "stop": 2.0, "unit": "GHz"}, check_srf=False)
    eq(res_n["ok"], True, f"narrowband LC notch should warn, not block: {res_n}")
    eq(res_n["severity"], "warn", "narrowband LC notch severity is warn")
    ok(any(w["rule"] == "shunt_high_impedance_in_band" for w in res_n["warnings"]),
       f"expected shunt_high_impedance_in_band warning, got {res_n['warnings']}")

    # Full-band destructive short: tiny Zch=1 Ohm across narrow band 0.9-1.1 GHz -> BLOCK
    # L = 1/(2*pi*1e9) = 0.159 nH, C = 1/(2*pi*1e9*1) = 159 pF => max |Z| in band ~ 0.2 Ohm << 10 Ohm
    ir_short = _make_ir([
        {"id": "W1", "kind": "R", "nodes": ["P1", "P2"], "params": {"R": 1e-3}},
        {"id": "L1", "kind": "L", "nodes": ["P2", "n1"], "params": {"L": 0.159e-9}},
        {"id": "C1", "kind": "C", "nodes": ["n1", "0"], "params": {"C": 159e-12}},
    ])
    res_s = rf_invariants.check_invariants(ir_short, {"start": 0.9, "stop": 1.1, "unit": "GHz"}, check_srf=False)
    eq(res_s["ok"], False, f"full-band LC short must block: {res_s}")
    eq(res_s["severity"], "block", "full-band LC short severity is block")


def test_handler_wrappers_and_curated_library():
    h_eff = rf_invariants.explain_element_effects_handler({"query": "shunt_L"})
    eq(h_eff["ok"], True, "explain handler ok")
    eq(h_eff["count"], 1, "explain handler matched 1 card")

    err_inv = rf_invariants.check_invariants_handler({})
    ok("error" in err_inv, "missing args must return error")

    # Verify all curated library topologies pass through check_invariants without error
    lib = topology_lib.load_library()
    ok(len(lib) >= 20, f"expected >=20 curated topologies, got {len(lib)}")
    for tid, entry in lib.items():
        ir = topology_lib.instantiate(entry)
        res = rf_invariants.check_invariants(ir, {"start": 0.5, "stop": 1.0, "unit": "GHz"})
        ok(res["severity"] in ("pass", "warn", "block"), f"invalid severity for {tid}: {res}")


def test_series_worst_band_edge_blocked():
    """串联电感在低端直通、高端阻断：只看低端会漏 —— 2026-11-30 复审后两个带边取最差。"""
    import math as _m

    f_lo, f_hi, z0 = 0.1e9, 1.0e9, 50.0
    l_val = 15.0 * z0 / (2 * _m.pi * f_lo)   # |X(f_lo)|=15·Z0（旧判据放行），|X(f_hi)|=150·Z0
    ir = _make_ir([{"id": "L1", "kind": "L", "nodes": ["P1", "P2"], "params": {"L": l_val}}])
    res = rf_invariants.check_invariants(ir, {"start_hz": f_lo, "stop_hz": f_hi}, z0=z0)
    eq(res["ok"], False, "高端阻断的串联电感必须被拦下")
    ok(any(v["rule"] == "series_low_impedance_in_band" for v in res["violations"]),
       f"expected series violation, got {res['violations']}")


def test_feed_resonance_one_tenth_rule():
    """馈电谐振应低于频带下限的十分之一：介于 1/10 与 1 倍之间先提醒（计划口径）。"""
    f_low = 0.5e9

    def feed_ir(l_nh, c_pf):
        return _make_ir([
            {"id": "L1", "kind": "L", "nodes": ["P1", "P2"], "params": {"L": 1e-9}},
            {"id": "RFC1", "kind": "L", "nodes": ["P2", "vdd"], "params": {"L": l_nh * 1e-9}},
            {"id": "CB1", "kind": "C", "nodes": ["vdd", "0"], "params": {"C": c_pf * 1e-12}},
        ])

    # f_res = 130 MHz：介于 f_low/10（50 MHz）与 f_low 之间 → 提醒
    res_weak = rf_invariants.check_invariants(
        feed_ir(15.0, 100.0), {"start_hz": f_low, "stop_hz": 1.0e9}, z0=50.0, check_srf=False)
    ok(any(w["rule"] == "feed_resonance_below_band" and "十分之一" in w["message"]
           for w in res_weak["warnings"]),
       f"expected the 1/10 warning, got {res_weak['warnings']}")
    # f_res = 50 MHz = f_low/10（不大于）→ 不提醒；XL = 500 Ω 达标 → 无该规则告警
    res_good = rf_invariants.check_invariants(
        feed_ir(159.155, 63.662), {"start_hz": f_low, "stop_hz": 1.0e9}, z0=50.0, check_srf=False)
    bad = [w for w in res_good["warnings"] if w["rule"] == "feed_resonance_below_band"]
    eq(bad, [], f"resonance at exactly f_low/10 must not warn: {bad}")


def test_handler_accepts_topology_id():
    """schema 里的 topology_id 必须真的能用（2026-11-30 复审：此前实现只认 circuit）。"""
    res = rf_invariants.check_invariants_handler({
        "topology_id": "shunt_L",
        "band": {"start": 0.1, "stop": 1.0, "unit": "GHz"},
        "values": {"L1": 100.0},
    })
    ok("error" not in res, f"topology_id path failed: {res}")
    ok("shunt_high_impedance_in_band" in res.get("checked_rules", []),
       f"expected executed rules, got {res.get('checked_rules')}")
    both = rf_invariants.check_invariants_handler({
        "topology_id": "shunt_L", "circuit": {"schema": "x"},
        "band": {"start": 1, "stop": 2, "unit": "GHz"}})
    ok("error" in both, "circuit 与 topology_id 同时给出必须报错")
    missing = rf_invariants.check_invariants_handler({"band": {"start": 1, "stop": 2, "unit": "GHz"}})
    ok("error" in missing, "两者都缺必须报错")


if __name__ == "__main__":
    raise SystemExit(run(globals(), title="rf_invariants (射频信号通路理论与可执行不变量)"))
