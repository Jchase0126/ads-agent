# -*- coding: utf-8 -*-
"""Offline tests for backend/ir_to_ads.py (Circuit IR -> ADS build_schematic plan)."""

from __future__ import annotations

import math

from _harness import add_path, contains, eq, ne, ok, raises, run

add_path("backend")
add_path("addon", "ads_agent")

import ads_ops  # noqa: E402
import circuit_ir  # noqa: E402
import ir_to_ads  # noqa: E402
import topology_lib  # noqa: E402


def _make_ir(ports, elements, name="test_ckt"):
    return {
        "schema": circuit_ir.SCHEMA,
        "schema_version": circuit_ir.SCHEMA_VERSION,
        "name": name,
        "ports": ports,
        "elements": elements,
    }


def _inst_by_name(plan):
    return {inst["name"]: inst for inst in plan["instances"]}


def test_format_eng_units():
    eq(ir_to_ads.format_eng(50.0, "resistance"), "50 Ohm")
    eq(ir_to_ads.format_eng(1200.0, "resistance"), "1.2 kOhm")
    eq(ir_to_ads.format_eng(1e6, "resistance"), "1 megOhm")
    eq(ir_to_ads.format_eng(1e-3, "resistance"), "1 mOhm")
    eq(ir_to_ads.format_eng(10e-9, "inductance"), "10 nH")
    eq(ir_to_ads.format_eng(2.2e-12, "capacitance"), "2.2 pF")
    eq(ir_to_ads.format_eng(2.4e9, "frequency"), "2.4 GHz")
    eq(ir_to_ads.format_eng(100e6, "frequency"), "100 MHz")
    eq(ir_to_ads.format_eng(90.0, "angle"), "90")
    eq(ir_to_ads.format_eng(0.0, "resistance"), "0 Ohm")
    # Verify mega-ohm parses back as 1e6, NOT milli-ohm (1e-3)
    ok(math.isclose(circuit_ir.parse_quantity(ir_to_ads.format_eng(1e6, "resistance"), "resistance"), 1e6))


def test_rlc_parameterized_and_literal():
    ir = _make_ir(
        ports=[{"num": 1, "node": "P1", "z0": 50.0}, {"num": 2, "node": "P2", "z0": 50.0}],
        elements=[
            {"id": "R1", "kind": "R", "nodes": ["P1", "n1"], "params": {"R": 10.0}},
            {"id": "L1", "kind": "L", "nodes": ["n1", "P2"], "params": {"L": 10e-9, "R": 0.5}},
            {"id": "C1", "kind": "C", "nodes": ["P2", "0"], "params": {"C": 2.2e-12, "R": 0.1}},
        ],
    )
    # Parameterized mode
    plan_p = ir_to_ads.ir_to_build_plan(
        ir,
        parameterize_vars=True,
        sim_band={"start_hz": 0.1e9, "stop_hz": 2.0e9},
        n_points=201,
    )
    eq(plan_p["layout"], "auto")
    eq(plan_p["warnings"], [])
    by_name = _inst_by_name(plan_p)
    eq(by_name["PORT1"]["master"], "ads_simulation:TermG")
    eq(by_name["PORT1"]["params"], {"Num": "1", "Z": "50 Ohm"})
    eq(by_name["PORT2"]["params"], {"Num": "2", "Z": "50 Ohm"})
    eq(by_name["R1"]["master"], "ads_rflib:R")
    eq(by_name["R1"]["params"], {"R": "R1"})
    eq(by_name["L1"]["master"], "ads_rflib:L")
    eq(by_name["L1"]["params"], {"L": "L1", "R": "500 mOhm"})
    eq(by_name["C1"]["master"], "ads_rflib:C")
    eq(by_name["C1"]["params"], {"C": "C1", "R": "100 mOhm"})
    eq(plan_p["variables"], {"R1": "10 Ohm", "L1": "10 nH", "C1": "2.2 pF"})
    eq(plan_p["var"], {"name": "VAR1", "values": {"R1": "10 Ohm", "L1": "10 nH", "C1": "2.2 pF"}})
    # S_Param controller
    eq(by_name["SP1"]["master"], "ads_simulation:S_Param")
    eq(by_name["SP1"]["params"]["CalcS"], "yes")
    eq(by_name["SP1"]["params"]["Start"], "100 MHz")
    eq(by_name["SP1"]["params"]["Stop"], "2 GHz")
    eq(by_name["SP1"]["params"]["Step"], "9.5 MHz")
    eq(plan_p["simulation_setup"]["n_points"], 201)
    # TermG only has pin 1, never pin 2
    for conn in plan_p["connections"]:
        for side in ("a", "b"):
            inst, pin = conn[side]
            if inst in ("PORT1", "PORT2"):
                eq(pin, "1", "TermG must only connect pin 1")

    # Literal mode with var_values override
    plan_l = ir_to_ads.ir_to_build_plan(
        ir,
        parameterize_vars=False,
        var_values={"L1": 15e-9, "C1": "3.3 pF"},
    )
    eq(plan_l["variables"], {})
    ok("var" not in plan_l, "literal plan should omit empty var block")
    by_name_l = _inst_by_name(plan_l)
    eq(by_name_l["R1"]["params"], {"R": "10 Ohm"})
    eq(by_name_l["L1"]["params"], {"L": "15 nH", "R": "500 mOhm"})
    eq(by_name_l["C1"]["params"], {"C": "3.3 pF", "R": "100 mOhm"})


def test_tlin_conversion():
    ir = _make_ir(
        ports=[{"num": 1, "node": "P1", "z0": 50.0}, {"num": 2, "node": "P2", "z0": 50.0}],
        elements=[
            {"id": "T1", "kind": "TLIN", "nodes": ["P1", "P2"],
             "params": {"Z0": 70.7, "E": 90.0, "F": 2.4e9, "A": 0.0}},
        ],
    )
    plan_p = ir_to_ads.ir_to_build_plan(ir, parameterize_vars=True)
    by_name = _inst_by_name(plan_p)
    eq(by_name["T1"]["master"], "ads_tlines:TLIN")
    eq(by_name["T1"]["params"], {"Z": "T1_Z", "E": "T1_E", "F": "2.4 GHz"})
    eq(plan_p["variables"], {"T1_Z": "70.7 Ohm", "T1_E": "90"})
    eq(plan_p["warnings"], [])

    plan_l = ir_to_ads.ir_to_build_plan(ir, parameterize_vars=False)
    by_name_l = _inst_by_name(plan_l)
    eq(by_name_l["T1"]["params"], {"Z": "70.7 Ohm", "E": "90", "F": "2.4 GHz"})
    eq(plan_l["variables"], {})


def test_s1p_s2p_conversion():
    ir = _make_ir(
        ports=[{"num": 1, "node": "P1", "z0": 50.0}, {"num": 2, "node": "P2", "z0": 50.0}],
        elements=[
            {"id": "U1", "kind": "S2P", "nodes": ["P1", "n1"],
             "params": {"file": "models/amp.s2p", "interp": "ri"}},
            {"id": "Z1", "kind": "S1P", "nodes": ["n1"],
             "params": {"file": "models/load.s1p", "interp": "magphase"}},
            {"id": "R1", "kind": "R", "nodes": ["n1", "P2"], "params": {"R": 50.0}},
        ],
    )
    plan = ir_to_ads.ir_to_build_plan(ir, parameterize_vars=False)
    by_name = _inst_by_name(plan)
    eq(by_name["U1"]["master"], "ads_datacmps:S2P")
    eq(by_name["U1"]["params"], {"File": "models/amp.s2p", "Type": "Touchstone", "InterpDom": "ri"})
    eq(by_name["Z1"]["master"], "ads_datacmps:S1P")
    eq(by_name["Z1"]["params"], {"File": "models/load.s1p", "Type": "Touchstone"})
    # U1 pin 3 and Z1 pin 2 should each have a dedicated GROUND instance
    eq(plan["summary"]["n_grounds"], 2)
    # Verify exact pin-level connections for S2P (pin 1=P1, pin 2=n1, pin 3=GROUND)
    edges = {(tuple(c["a"]), tuple(c["b"])) for c in plan["connections"]}
    edges |= {(b, a) for a, b in edges}
    ok((("PORT1", "1"), ("U1", "1")) in edges, "U1.1 must connect to PORT1.1")
    ok((("U1", "2"), ("Z1", "1")) in edges, "U1.2 must connect to n1 net")
    gnd_names = {i["name"] for i in plan["instances"] if i["master"] == "ads_rflib:GROUND"}
    ok(any((("U1", "3"), (g, "1")) in edges for g in gnd_names), "U1.3 must connect to GROUND")
    ok(any((("Z1", "2"), (g, "1")) in edges for g in gnd_names), "Z1.2 must connect to GROUND")


def test_roundtrip_rlc_and_s1p_via_from_build_plan():
    """ir_to_build_plan(..., parameterize_vars=False) -> circuit_ir.from_build_plan preserves topology & values."""
    ir = _make_ir(
        ports=[{"num": 1, "node": "P1", "z0": 50.0}, {"num": 2, "node": "P2", "z0": 75.0}],
        elements=[
            {"id": "R1", "kind": "R", "nodes": ["P1", "n1"], "params": {"R": 1200.0}},
            {"id": "L1", "kind": "L", "nodes": ["n1", "n2"], "params": {"L": 8.2e-9, "R": 0.25}},
            {"id": "C1", "kind": "C", "nodes": ["n2", "0"], "params": {"C": 3.9e-12, "R": 0.0}},
            {"id": "R2", "kind": "R", "nodes": ["n2", "P2"], "params": {"R": 50.0}},
            {"id": "Z1", "kind": "S1P", "nodes": ["n1", "0"],
             "params": {"file": "shunt.s1p", "interp": "ri"}},
        ],
        name="roundtrip_rf",
    )
    plan = ir_to_ads.ir_to_build_plan(
        ir,
        parameterize_vars=False,
        sim_band={"start": 0.5, "stop": 2.5, "unit": "GHz"},
    )
    rt = circuit_ir.from_build_plan(plan)

    eq(len(rt["ports"]), 2)
    eq([p["num"] for p in rt["ports"]], [1, 2])
    ok(math.isclose(rt["ports"][0]["z0"], 50.0, rel_tol=1e-6))
    ok(math.isclose(rt["ports"][1]["z0"], 75.0, rel_tol=1e-6))

    el_by_id = {e["id"]: e for e in rt["elements"]}
    eq(set(el_by_id), {"R1", "L1", "C1", "R2", "Z1"})
    eq(el_by_id["R1"]["kind"], "R")
    ok(math.isclose(el_by_id["R1"]["params"]["R"], 1200.0, rel_tol=1e-5))
    ok(math.isclose(el_by_id["L1"]["params"]["L"], 8.2e-9, rel_tol=1e-5))
    ok(math.isclose(el_by_id["L1"]["params"]["R"], 0.25, rel_tol=1e-5))
    ok(math.isclose(el_by_id["C1"]["params"]["C"], 3.9e-12, rel_tol=1e-5))
    eq(el_by_id["C1"]["nodes"][1], "0")
    ok(math.isclose(el_by_id["R2"]["params"]["R"], 50.0, rel_tol=1e-5))
    eq(el_by_id["Z1"]["kind"], "S1P")
    eq(el_by_id["Z1"]["params"]["file"], "shunt.s1p")
    eq(el_by_id["Z1"]["params"]["interp"], "ri")
    eq(el_by_id["Z1"]["nodes"][1], "0")
    # Topological adjacency preserved
    eq(el_by_id["R1"]["nodes"][0], rt["ports"][0]["node"])
    eq(el_by_id["R1"]["nodes"][1], el_by_id["L1"]["nodes"][0])
    eq(el_by_id["Z1"]["nodes"][0], el_by_id["R1"]["nodes"][1])
    eq(el_by_id["L1"]["nodes"][1], el_by_id["C1"]["nodes"][0])
    eq(el_by_id["L1"]["nodes"][1], el_by_id["R2"]["nodes"][0])
    eq(el_by_id["R2"]["nodes"][1], rt["ports"][1]["node"])


def test_roundtrip_sub_pf_and_sub_nh_values():
    """小于 1 pF 的电容写成 fF、小于 1 nH 的电感写成 pH —— 吉赫兹匹配/滤波里最常见的取值。

    2026-11-30 回归：circuit_ir 把 "433 fF" 静默解析成 433 F（电容单位表里词头 f
    被按"法拉"解释），寻优候选经建图计划读回后与原电路相差 10^15。
    """
    c_small, c_mid, l_small = 433.423e-15, 814.015e-15, 0.8e-9
    eq(ir_to_ads.format_eng(c_small, "capacitance"), "433.423 fF")
    eq(ir_to_ads.format_eng(c_mid, "capacitance"), "814.015 fF")
    eq(ir_to_ads.format_eng(l_small, "inductance"), "800 pH")
    ir = _make_ir(
        ports=[{"num": 1, "node": "P1", "z0": 50.0}, {"num": 2, "node": "P2", "z0": 50.0}],
        elements=[
            {"id": "L1", "kind": "L", "nodes": ["P1", "P2"], "params": {"L": l_small}},
            {"id": "C1", "kind": "C", "nodes": ["P1", "0"], "params": {"C": c_small}},
            {"id": "C2", "kind": "C", "nodes": ["P2", "0"], "params": {"C": c_mid}},
        ],
        name="sub_pf_ladder",
    )
    plan = ir_to_ads.ir_to_build_plan(ir, parameterize_vars=False)
    eq(_inst_by_name(plan)["C1"]["params"]["C"], "433.423 fF")
    rt = {e["id"]: e for e in circuit_ir.from_build_plan(plan)["elements"]}
    ok(math.isclose(rt["C1"]["params"]["C"], c_small, rel_tol=1e-5),
       f"C1 读回应为 {c_small:g} F，实际 {rt['C1']['params']['C']!r}")
    ok(math.isclose(rt["C2"]["params"]["C"], c_mid, rel_tol=1e-5),
       f"C2 读回应为 {c_mid:g} F，实际 {rt['C2']['params']['C']!r}")
    ok(math.isclose(rt["L1"]["params"]["L"], l_small, rel_tol=1e-5),
       f"L1 读回应为 {l_small:g} H，实际 {rt['L1']['params']['L']!r}")


def test_topology_to_build_plan_passive():
    passive_ids = [
        "matching.l_lowpass",
        "filter.lpf_3rd",
        "attenuator.pi",
        "notch.lc_series_shunt",
        "matching.quarter_wave",
    ]
    for tid in passive_ids:
        plan = ir_to_ads.topology_to_build_plan(
            tid,
            parameterize_vars=True,
            sim_band={"start_hz": 0.1e9, "stop_hz": 3.0e9},
            n_points=101,
        )
        eq(plan["layout"], "auto", f"{tid}: layout must be auto")
        eq(plan["warnings"], [], f"{tid}: passive topology should have no warnings")
        eq(plan["summary"]["topology_id"], tid)
        eq(plan["summary"]["has_active_devices"], False)
        ok(len(plan["variables"]) >= 1, f"{tid}: expected VAR variables")
        ok("var" in plan, f"{tid}: expected var block")

    # notch.lc_series_shunt has W1 (role=through); W1 must NOT be parameterized
    notch_plan = ir_to_ads.topology_to_build_plan("notch.lc_series_shunt", parameterize_vars=True)
    ok("W1" not in notch_plan["variables"], "through jumper W1 must not become a VAR")
    eq(set(notch_plan["variables"]), {"L1", "C1"})

    # matching.quarter_wave must emit ads_tlines:TLIN with real params, not prose MLIN
    qw_plan = ir_to_ads.topology_to_build_plan("matching.quarter_wave", parameterize_vars=False)
    t1 = _inst_by_name(qw_plan)["T1"]
    eq(t1["master"], "ads_tlines:TLIN")
    contains(t1["params"]["Z"], "Ohm")
    eq(t1["params"]["E"], "90")
    contains(t1["params"]["F"], "GHz")


def test_active_topologies_emit_explicit_warning():
    fet_plan = ir_to_ads.topology_to_build_plan("amplifier.fet_cs", parameterize_vars=False)
    eq(fet_plan["summary"]["has_active_devices"], True)
    ok(len(fet_plan["warnings"]) >= 1, "amplifier.fet_cs must emit explicit warning")
    joined = " ".join(fet_plan["warnings"]).lower()
    contains(joined, "active device")
    contains(joined, "device model")
    q1 = _inst_by_name(fet_plan)["Q1"]
    eq(q1["master"], "ads_rflib:FET")
    # FET3 with ads_rflib:FET should even round-trip through circuit_ir.from_build_plan
    rt = circuit_ir.from_build_plan(fet_plan)
    rt_q1 = next(e for e in rt["elements"] if e["id"] == "Q1")
    eq(rt_q1["kind"], "FET3")

    bjt_plan = ir_to_ads.topology_to_build_plan("amplifier.bjt_ce", parameterize_vars=True)
    eq(bjt_plan["summary"]["has_active_devices"], True)
    ok(len(bjt_plan["warnings"]) >= 1, "amplifier.bjt_ce must emit explicit warning")
    contains(" ".join(bjt_plan["warnings"]).lower(), "placeholder")
    eq(_inst_by_name(bjt_plan)["Q1"]["master"], "device_lib:UserBJT")


def test_ads_ops_auto_layout_and_wire_routes():
    """Generated plans must pass ads_ops.auto_layout_positions and ads_ops.plan_wire_routes cleanly."""
    topo_ids = [
        "matching.l_lowpass",
        "filter.lpf_3rd",
        "attenuator.pi",
        "notch.lc_series_shunt",
        "matching.quarter_wave",
        "amplifier.fet_cs",
    ]
    for tid in topo_ids:
        plan = ir_to_ads.topology_to_build_plan(
            tid,
            parameterize_vars=True,
            sim_band={"start_hz": 0.1e9, "stop_hz": 2.0e9},
            n_points=101,
        )
        placed = ads_ops.auto_layout_positions(
            plan["instances"],
            plan["connections"],
            var_spec=plan.get("var"),
        )
        for inst in plan["instances"]:
            ok(inst["name"] in placed, f"{tid}: {inst['name']} missing from placed")
        if plan.get("var"):
            ok(plan["var"]["name"] in placed, f"{tid}: VAR missing from placed")
        routes = ads_ops.plan_wire_routes(plan["instances"], plan["connections"], placed)
        eq(len(routes), len(plan["connections"]), f"{tid}: wire routes count mismatch")

    # Also test S1P/S2P IR through layout & wire routing
    s_ir = _make_ir(
        ports=[{"num": 1, "node": "P1", "z0": 50.0}, {"num": 2, "node": "P2", "z0": 50.0}],
        elements=[
            {"id": "U1", "kind": "S2P", "nodes": ["P1", "n1"], "params": {"file": "a.s2p"}},
            {"id": "Z1", "kind": "S1P", "nodes": ["n1"], "params": {"file": "b.s1p"}},
            {"id": "C1", "kind": "C", "nodes": ["n1", "P2"], "params": {"C": 10e-12}},
        ],
    )
    s_plan = ir_to_ads.ir_to_build_plan(s_ir, parameterize_vars=True, sim_band={"start_hz": 1e9, "stop_hz": 5e9})
    placed = ads_ops.auto_layout_positions(s_plan["instances"], s_plan["connections"], var_spec=s_plan.get("var"))
    routes = ads_ops.plan_wire_routes(s_plan["instances"], s_plan["connections"], placed)
    eq(len(routes), len(s_plan["connections"]))


def test_all_library_topologies_convert():
    """Every topology in backend/topologies/ converts without error."""
    lib = topology_lib.load_library()
    ok(len(lib) >= 20, f"expected >=20 topologies, got {len(lib)}")
    for tid in sorted(lib):
        plan = ir_to_ads.topology_to_build_plan(tid, parameterize_vars=True)
        eq(plan["layout"], "auto")
        ok(len(plan["instances"]) >= 2, f"{tid}: too few instances")
        ok(len(plan["connections"]) >= 1, f"{tid}: too few connections")


def test_validation_errors():
    raises(circuit_ir.CircuitIRError, lambda: ir_to_ads.ir_to_build_plan({"bad": True}))
    valid_ir = _make_ir(
        ports=[{"num": 1, "node": "P1", "z0": 50.0}],
        elements=[{"id": "R1", "kind": "R", "nodes": ["P1", "0"], "params": {"R": 50.0}}],
    )
    raises(ValueError, lambda: ir_to_ads.ir_to_build_plan(
        valid_ir, sim_band={"start_hz": 2e9, "stop_hz": 1e9}))
    raises(ValueError, lambda: ir_to_ads.ir_to_build_plan(
        valid_ir, sim_band={"start_hz": 1e9, "stop_hz": 2e9}, n_points=1))


def test_roundtrip_tlin_via_from_build_plan():
    """ads_tlines:TLIN（2026-11-30 复审补）：含线拓扑生成计划后必须能转回电路。"""
    ir = _make_ir(
        ports=[{"num": 1, "node": "P1", "z0": 50.0}, {"num": 2, "node": "P2", "z0": 50.0}],
        elements=[{"id": "T1", "kind": "TLIN", "nodes": ["P1", "P2"],
                   "params": {"Z0": 75.0, "E": 42.5, "F": 2.4e9}}],
        name="tlin_rt",
    )
    plan = ir_to_ads.ir_to_build_plan(ir, parameterize_vars=False)
    eq(_inst_by_name(plan)["T1"]["master"], "ads_tlines:TLIN")
    rt = {e["id"]: e for e in circuit_ir.from_build_plan(plan)["elements"]}
    eq(rt["T1"]["kind"], "TLIN")
    ok(math.isclose(rt["T1"]["params"]["Z0"], 75.0, rel_tol=1e-6),
       f"Z0 读回不符: {rt['T1']['params']}")
    ok(math.isclose(rt["T1"]["params"]["E"], 42.5, rel_tol=1e-6))
    ok(math.isclose(rt["T1"]["params"]["F"], 2.4e9, rel_tol=1e-6))
    # 库里的四分之一波长线（ads_build 里就是 TLIN/MLIN 话题）也必须能转回
    qw_plan = ir_to_ads.topology_to_build_plan("matching.quarter_wave", parameterize_vars=False)
    rt_qw = circuit_ir.from_build_plan(qw_plan)
    ok(any(el["kind"] == "TLIN" for el in rt_qw["elements"]),
       "quarter_wave 计划必须能读回 TLIN 元件")


if __name__ == "__main__":
    raise SystemExit(run(globals(), title="ir_to_ads 单元测试"))
