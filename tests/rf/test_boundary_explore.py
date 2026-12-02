# -*- coding: utf-8 -*-
"""Tests for backend/boundary_explore.py (Mode-2 Boundary Exploration & Learned Promotion)."""

from __future__ import annotations

import json
import os
import tempfile

from _harness import add_path, contains, eq, ok, run

add_path("backend")

import boundary_explore  # noqa: E402
import circuit_ir  # noqa: E402
import design_search  # noqa: E402
import paths  # noqa: E402
import rf_invariants  # noqa: E402
import topology_lib  # noqa: E402


def test_grammar_generation_and_deduplication():
    templates = boundary_explore.generate_candidate_topologies(
        min_elements=2,
        max_elements=5,
        max_structures=40,
        allow_resonant=True,
        allow_lossy=False,
        seed=42,
    )
    ok(20 <= len(templates) <= 40, f"expected 20..40 templates, got {len(templates)}")

    seen_ids = set()
    counts_by_n = {}
    for tpl in templates:
        for key in ("structure_id", "description", "blocks", "n_elements", "ir_template", "variables"):
            ok(key in tpl, f"missing key {key} in template")
        sid = tpl["structure_id"]
        ok(sid not in seen_ids, f"duplicate structure_id: {sid}")
        seen_ids.add(sid)

        n_el = tpl["n_elements"]
        ok(2 <= n_el <= 5, f"n_elements out of range: {n_el}")
        counts_by_n[n_el] = counts_by_n.get(n_el, 0) + 1

        # No redundant adjacent identical simple blocks
        blocks = tpl["blocks"]
        for a, b in zip(blocks, blocks[1:]):
            ok(not (a == b and a in ("series_L", "series_C", "series_R", "shunt_L", "shunt_C", "shunt_R")),
               f"redundant adjacent blocks {a}+{b} in {sid}: {blocks}")
        # Lossless mode must exclude lossy blocks
        for b in blocks:
            ok(b not in ("series_R", "shunt_R", "shunt_lr"), f"unexpected lossy block {b} when allow_lossy=False")

        # Every generated template must instantiate cleanly to a valid circuit IR
        ir = boundary_explore._instantiate_template(tpl, tpl["variables"])
        ir_ok, problems = circuit_ir.validate_ir(ir)
        ok(ir_ok, f"generated template {sid} failed IR validation: {problems}")

    for n in (2, 3, 4, 5):
        ok(counts_by_n.get(n, 0) >= 4, f"expected >=4 structures for n={n}, got {counts_by_n}")

    # Non-resonant & lossy option test
    lossy_tpls = boundary_explore.generate_candidate_topologies(
        min_elements=2, max_elements=3, max_structures=24, allow_resonant=False, allow_lossy=True, seed=7
    )
    ok(len(lossy_tpls) > 0, "lossy non-resonant generation produced templates")
    for tpl in lossy_tpls:
        for b in tpl["blocks"]:
            ok(b not in ("shunt_lc_series", "shunt_lc_parallel", "series_lc_series", "series_lc_parallel"),
               f"resonant block {b} should be excluded when allow_resonant=False")


def test_grammar_skeleton_s2p_embedding():
    # Create a tiny valid dummy S2P path (template generation only embeds the reference)
    tpls = boundary_explore.generate_candidate_topologies(
        min_elements=2,
        max_elements=3,
        max_structures=12,
        allow_resonant=False,
        allow_lossy=False,
        skeleton_s2p="dummy_device.s2p",
        seed=5,
    )
    ok(len(tpls) >= 4, f"expected >=4 S2P-embedded templates, got {len(tpls)}")
    for tpl in tpls:
        ok("s2p_device" in tpl["blocks"], f"expected s2p_device in blocks: {tpl['blocks']}")
        ir = boundary_explore._instantiate_template(tpl, tpl["variables"])
        ir_ok, problems = circuit_ir.validate_ir(ir)
        ok(ir_ok, f"S2P template {tpl['structure_id']} failed IR validation: {problems}")
        ok(any(e["kind"] == "S2P" for e in ir["elements"]), "IR must contain S2P element")


def test_invariant_pruning_with_dc_path():
    # Require DC path: topologies containing series_C / series_lc_series MUST be pruned
    res = boundary_explore.run_boundary_exploration_handler({
        "band": {"start": 0.5, "stop": 2.0, "unit": "GHz"},
        "objectives": [
            {"expr": "dB(S(1,1))", "direction": "minimize", "band": {"start": 0.5, "stop": 1.0, "unit": "GHz"}},
        ],
        "constraints": [
            {"expr": "dB(S(2,1))", "op": ">=", "value": -1.0, "band": {"start": 0.5, "stop": 1.0, "unit": "GHz"}},
        ],
        "min_elements": 2,
        "max_elements": 4,
        "max_structures": 24,
        "n_samples": 32,
        "refine_rounds": 1,
        "require_dc_path": True,
        "tolerance_pct": 0.0,
        "seed": 13,
    })
    ok(res.get("ok") is True, f"DC-path exploration failed: {res}")
    ok(res["structures_pruned"] > 0, f"expected >0 pruned structures for require_dc_path=True: {res}")
    ps = res["pruning_summary"]
    ok(ps["pruned_count"] == res["structures_pruned"], "pruned_count matches structures_pruned")
    ok(ps["by_rule"].get("dc_path_continuity", 0) > 0, f"expected dc_path_continuity pruning: {ps}")
    ok(len(ps["pruning_reasons"]) > 0, "pruning_reasons must include sample explanations")

    # Verify every surviving candidate truly satisfies DC continuity
    loaded = design_search.load_search_result(res["search_id"])
    ok(loaded is not None and len(loaded["candidates"]) > 0, "surviving candidates expected")
    for cand in loaded["candidates"]:
        inv = rf_invariants.check_invariants(
            cand["ir"], {"start": 0.5, "stop": 1.0, "unit": "GHz"}, require_dc_path=True
        )
        eq(inv["dc_path_connected"], True, f"surviving candidate {cand['structure_id']} broke DC path!")


def test_mode2_end_to_end_passband_plus_notch_and_envelope():
    # Combined passband (0.1-0.8 GHz, IL <= 1.5 dB) + deep notch (<= -25 dB @ 2.4 GHz) + high-band rolloff
    res = boundary_explore.run_boundary_exploration_handler({
        "band": {"start": 0.1, "stop": 4.0, "unit": "GHz"},
        "objectives": [
            {
                "expr": "dB(S(1,1))",
                "direction": "minimize",
                "band": {"start": 0.1, "stop": 0.8, "unit": "GHz"},
            }
        ],
        "constraints": [
            {
                "expr": "dB(S(2,1))",
                "op": ">=",
                "value": -1.5,
                "band": {"start": 0.1, "stop": 0.8, "unit": "GHz"},
            },
            {
                "expr": "dB(S(2,1))",
                "op": "<=",
                "value": -25.0,
                "at": 2.4,
                "at_unit": "GHz",
            },
            {
                "expr": "dB(S(2,1))",
                "op": "<=",
                "value": -15.0,
                "band": {"start": 2.6, "stop": 4.0, "unit": "GHz"},
            },
        ],
        "min_elements": 2,
        "max_elements": 5,
        "max_structures": 36,
        "n_samples": 96,
        "refine_rounds": 2,
        "tolerance_pct": 5.0,
        "seed": 42,
        "top_k": 5,
    })
    ok(res.get("ok") is True, f"Mode-2 exploration failed: {res}")
    eq(res["mode"], "explore", "mode must be explore")
    eq(res["analytic_prescreen_only"], True, "analytic_prescreen_only=True")
    eq(res["ads_verified"], False, "ads_verified=False")
    ok(res["search_id"].startswith("expl_"), f"expected expl_* search_id, got {res['search_id']}")
    eq(res["verdict"], "reachable", f"combined passband+notch should be reachable: {res}")
    ok(res["total_evals"] > 0, "total_evals > 0")
    ok(res["elapsed_ms"] >= 0, "elapsed_ms >= 0")

    # Compact top_candidates check
    top = res["top_candidates"]
    ok(len(top) >= 1, "top_candidates non-empty")
    best = top[0]
    eq(best["rank"], 1, "top candidate rank=1")
    eq(best["feasible"], True, f"top candidate must be feasible: {best}")
    ok("ir" not in best and "ir_template" not in best, "compact response must omit raw IR")
    ok(best["sensitivity"] is not None, "sensitivity summary expected")
    ok(best["invariants"]["ok"] is True, "top candidate invariants must pass")

    # Envelope by element count check
    env = res["envelope_by_n_elements"]
    for n_key in ("2", "3", "4", "5"):
        ok(n_key in env, f"envelope_by_n_elements missing key {n_key}: {env.keys()}")
        entry = env[n_key]
        for f in ("structures_tried", "any_feasible", "best_objective", "best_structure_id", "best_metrics"):
            ok(f in entry, f"envelope[{n_key}] missing field {f}")
        ok(entry["structures_tried"] > 0, f"envelope[{n_key}] tried 0 structures")
    # Higher element budget (4 or 5) must achieve feasibility, and envelope should improve with n
    eq(env["2"]["any_feasible"], False, f"2-element network cannot satisfy combined passband+notch+stopband: {env}")
    ok(env["4"]["any_feasible"] and env["5"]["any_feasible"],
       f"expected n=4 and n=5 feasible in envelope: {env}")
    ok(env["5"]["best_objective"] <= env["3"]["best_objective"] + 1e-6,
       f"5-element envelope should beat 3-element envelope: {env}")

    # Verify persistence compatibility with design_search.load_search_result / get_search_candidate
    saved_path = os.path.join(paths.data_root(), "design_searches", f"{res['search_id']}.json")
    ok(os.path.isfile(saved_path), f"exploration record not persisted at {saved_path}")

    loaded = design_search.load_search_result(res["search_id"])
    ok(loaded is not None, "design_search.load_search_result must load expl_* record")
    eq(loaded["search_id"], res["search_id"], "loaded search_id matches")

    cand1 = design_search.get_search_candidate(res["search_id"], rank=1)
    ok(cand1 is not None, "design_search.get_search_candidate must work on expl_* record")
    eq(cand1["structure_id"], best["structure_id"], "candidate 1 matches top candidate")
    eq(cand1["analytic_prescreen_only"], True, "candidate carries analytic_prescreen_only=True")
    eq(cand1["ads_verified"], False, "candidate carries ads_verified=False")
    ir_ok, problems = circuit_ir.validate_ir(cand1["ir"])
    ok(ir_ok, f"persisted candidate IR failed validation: {problems}")

    # ---- Promote candidate 1 into learned_topologies/ ----
    promo = boundary_explore.save_learned_topology_handler({
        "search_id": res["search_id"],
        "rank": 1,
        "id": "learned.pb_notch_test",
        "name": "测试通带加2.4GHz陷波拓扑",
    })
    ok(promo.get("ok") is True, f"save_learned_topology_handler failed: {promo}")
    eq(promo["status"], "draft", "learned topology status must be draft")
    ok("learned" in promo["tags"], f"learned tag missing: {promo['tags']}")
    eq(promo["analytic_prescreen_only"], True, "honesty flag analytic_prescreen_only=True")
    eq(promo["ads_verified"], False, "honesty flag ads_verified=False")

    learned_dir = os.path.join(paths.data_root(), "learned_topologies")
    saved_topo_path = os.path.join(learned_dir, "learned.pb_notch_test.json")
    ok(os.path.isfile(saved_topo_path), f"learned topology file missing at {saved_topo_path}")
    # Verify NEVER written into app_root/backend/topologies/
    app_topo_path = os.path.join(topology_lib.LIBRARY_DIR, "learned.pb_notch_test.json")
    ok(not os.path.exists(app_topo_path), "MUST NEVER write learned topology into app_root/backend/topologies/")

    # Strict validation via topology_lib.load_library on learned_topologies dir
    learned_lib = topology_lib.load_library(learned_dir)
    ok("learned.pb_notch_test" in learned_lib, f"learned topology not loaded by topology_lib: {learned_lib.keys()}")
    entry_loaded = learned_lib["learned.pb_notch_test"]
    eq(entry_loaded["status"], "draft", "loaded status is draft")
    ok(entry_loaded["behavior"]["dc_path"] in topology_lib.PATH_VALUES, "valid dc_path")
    ok(entry_loaded["behavior"]["hf_path"] in topology_lib.PATH_VALUES, "valid hf_path")
    inst_ir = topology_lib.instantiate(entry_loaded)
    inst_ok, inst_probs = circuit_ir.validate_ir(inst_ir)
    ok(inst_ok, f"instantiated learned topology failed circuit_ir.validate_ir: {inst_probs}")


def test_save_learned_topology_from_explicit_circuit():
    # Explicit raw IR promotion into temp ADS_AGENT_DATA_DIR/learned_topologies/
    raw_ir = {
        "schema": "ads-agent-circuit-linear",
        "schema_version": "0.1",
        "ports": [
            {"num": 1, "node": "P1", "z0": 50.0},
            {"num": 2, "node": "P2", "z0": 50.0},
        ],
        "elements": [
            {"id": "C1", "kind": "C", "nodes": ["P1", "0"], "params": {"C": 3.2e-12}},
            {"id": "L1", "kind": "L", "nodes": ["P1", "P2"], "params": {"L": 15.9e-9}},
            {"id": "C2", "kind": "C", "nodes": ["P2", "0"], "params": {"C": 3.2e-12}},
        ],
    }
    res = boundary_explore.save_learned_topology_handler({
        "circuit": raw_ir,
        "id": "learned.explicit_pi_lpf",
        "name": "显式三阶低通拓扑",
        "class": "filter",
    })
    ok(res.get("ok") is True, f"explicit promotion failed: {res}")
    eq(res["behavior"]["dc_path"], "through", "Pi LPF DC path is through")
    eq(res["behavior"]["hf_path"], "shunt_short", "Pi LPF HF path is shunt_short")
    eq(res["status"], "draft", "status must be draft")
    ok("learned" in res["tags"], "must carry learned tag")

    learned_dir = boundary_explore.learned_topologies_dir()
    lib = topology_lib.load_library(learned_dir)
    ok("learned.explicit_pi_lpf" in lib, "explicit learned topology loads cleanly via topology_lib")

    # Auto-generated id error handling checks
    err_missing = boundary_explore.save_learned_topology_handler({"search_id": "expl_nonexistent", "rank": 1})
    ok("error" in err_missing, "unknown search_id must return error")
    err_empty = boundary_explore.save_learned_topology_handler({})
    ok("error" in err_empty, "empty args must return error")


def test_save_learned_topology_refuses_implicit_overwrite():
    """入库保护（默认不覆盖）：同 id 二次入库必须显式 overwrite=True 才放行。"""
    raw_ir = {
        "schema": "ads-agent-circuit-linear",
        "schema_version": "0.1",
        "ports": [
            {"num": 1, "node": "P1", "z0": 50.0},
            {"num": 2, "node": "P2", "z0": 50.0},
        ],
        "elements": [
            {"id": "C1", "kind": "C", "nodes": ["P1", "0"], "params": {"C": 3.2e-12}},
            {"id": "L1", "kind": "L", "nodes": ["P1", "P2"], "params": {"L": 15.9e-9}},
            {"id": "C2", "kind": "C", "nodes": ["P2", "0"], "params": {"C": 3.2e-12}},
        ],
    }
    args = {"circuit": raw_ir, "id": "learned.overwrite_guard",
            "name": "覆盖保护拓扑", "class": "filter"}
    res = boundary_explore.save_learned_topology_handler(dict(args))
    ok(res.get("ok") is True, f"first save failed: {res}")

    again = boundary_explore.save_learned_topology_handler(dict(args))
    ok("error" in again, "same-id re-save without explicit overwrite must fail")
    contains(again["error"], "already exists", "error 应指向已存在的文件并提示换 id 或显式覆盖")

    # 显式 overwrite=True 才允许替换同 id 的 draft
    res2 = boundary_explore.save_learned_topology_handler(dict(args, overwrite=True))
    ok(res2.get("ok") is True, f"explicit overwrite of a draft must be allowed: {res2}")


def test_save_learned_topology_refuses_downgrading_verified_entry():
    """已 verified 的条目只能升级不能降级：显式 overwrite=True 也拒绝覆盖。"""
    raw_ir = {
        "schema": "ads-agent-circuit-linear",
        "schema_version": "0.1",
        "ports": [
            {"num": 1, "node": "P1", "z0": 50.0},
            {"num": 2, "node": "P2", "z0": 50.0},
        ],
        "elements": [
            {"id": "C1", "kind": "C", "nodes": ["P1", "0"], "params": {"C": 3.2e-12}},
            {"id": "L1", "kind": "L", "nodes": ["P1", "P2"], "params": {"L": 15.9e-9}},
            {"id": "C2", "kind": "C", "nodes": ["P2", "0"], "params": {"C": 3.2e-12}},
        ],
    }
    args = {"circuit": raw_ir, "id": "learned.verified_guard",
            "name": "已验证保护拓扑", "class": "filter"}
    res = boundary_explore.save_learned_topology_handler(dict(args))
    ok(res.get("ok") is True, f"first save failed: {res}")

    # 直接改盘上 JSON：把既有条目标成 verified（模拟人工/ADS 验证后的升级）
    path = os.path.join(boundary_explore.learned_topologies_dir(),
                        "learned.verified_guard.json")
    with open(path, encoding="utf-8") as fh:
        entry = json.load(fh)
    eq(entry["status"], "draft", "freshly saved entry must be draft")
    entry["status"] = "verified"
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(entry, fh, ensure_ascii=False)

    blocked = boundary_explore.save_learned_topology_handler(dict(args, overwrite=True))
    ok("error" in blocked, "verified entry must refuse overwrite even with overwrite=True")
    contains(blocked["error"], "verified", "error 应说明 verified 条目不可降级覆盖")

    without_ow = boundary_explore.save_learned_topology_handler(dict(args))
    ok("error" in without_ow, "verified entry must also refuse implicit re-save")

    with open(path, encoding="utf-8") as fh:
        eq(json.load(fh)["status"], "verified", "盘上的 verified 条目必须原样保留")


def test_unreachable_within_budget_and_e12_snap():
    # Impossible passive gain >= +10 dB
    res = boundary_explore.run_boundary_exploration_handler({
        "band": {"start": 1.0, "stop": 2.0, "unit": "GHz"},
        "objectives": [{"expr": "dB(S(2,1))", "direction": "maximize"}],
        "constraints": [{"expr": "dB(S(2,1))", "op": ">=", "value": 10.0}],
        "min_elements": 2,
        "max_elements": 3,
        "max_structures": 8,
        "n_samples": 24,
        "refine_rounds": 1,
        "tolerance_pct": 0.0,
        "seed": 11,
    })
    ok(res.get("ok") is True, f"unreachable search should return ok=True: {res}")
    eq(res["verdict"], "unreachable_within_budget", f"expected unreachable_within_budget, got {res['verdict']}")
    eq(res["analytic_prescreen_only"], True, "analytic_prescreen_only=True")
    eq(res["ads_verified"], False, "ads_verified=False")

    # E12 snapping + allow_lossy check (matching 50 -> 100 Ohm at 1 GHz)
    res_snap = boundary_explore.run_boundary_exploration_handler({
        "band": {"start": 0.95, "stop": 1.05, "unit": "GHz"},
        "source_z0": 50.0,
        "load_z0": 100.0,
        "objectives": [{"expr": "dB(S(1,1))", "direction": "minimize"}],
        "constraints": [{"expr": "dB(S(1,1))", "op": "<=", "value": -12.0}],
        "min_elements": 2,
        "max_elements": 3,
        "max_structures": 10,
        "n_samples": 48,
        "refine_rounds": 2,
        "snap_series": "E12",
        "allow_lossy": False,
        "tolerance_pct": 5.0,
        "seed": 23,
    })
    ok(res_snap.get("ok") is True, f"E12 explore failed: {res_snap}")
    eq(res_snap["verdict"], "reachable", f"50->100 Ohm match with E12 should be reachable: {res_snap}")
    best = res_snap["top_candidates"][0]
    eq(best["snapped"], True, "snapped must be True")
    eq(best["snap_series"], "E12", "snap_series must be E12")
    for vname, val in best["values"].items():
        sn = topology_lib.snap_value(val, "E12")
        ok(abs(val - sn) <= 1e-6 * max(1.0, abs(sn)), f"{vname}={val} not on E12 grid ({sn})")

    # Auto-id learned promotion without passing explicit id/name
    promo_auto = boundary_explore.save_learned_topology_handler({
        "search_id": res_snap["search_id"],
        "rank": 1,
    })
    ok(promo_auto.get("ok") is True, f"auto-id promotion failed: {promo_auto}")
    ok(promo_auto["id"].startswith("learned."), f"auto-id should start with learned.: {promo_auto['id']}")
    lib = topology_lib.load_library(boundary_explore.learned_topologies_dir())
    ok(promo_auto["id"] in lib, "auto-id learned topology loads cleanly")


def test_end_to_end_s2p_skeleton_exploration():
    # Create a physically passive mismatched 2-port .s2p file (|S11 +/- S21| = sqrt(0.4^2+0.7^2)=0.806 < 1, K > 1)
    s2p_text = "\n".join([
        "# GHz S MA R 50",
        "0.5 0.35  90.0 0.72   0.0 0.72   0.0 0.35  90.0",
        "1.0 0.40  90.0 0.70   0.0 0.70   0.0 0.40  90.0",
        "2.0 0.45  90.0 0.65   0.0 0.65   0.0 0.45  90.0",
    ])
    with tempfile.TemporaryDirectory(prefix="s2p_m2_") as td:
        s2p_path = os.path.join(td, "pad_mismatched.s2p")
        with open(s2p_path, "w", encoding="utf-8") as fh:
            fh.write(s2p_text)
        res = boundary_explore.run_boundary_exploration_handler({
            "band": {"start": 0.9, "stop": 1.1, "unit": "GHz"},
            "objectives": [{"expr": "dB(S(1,1))", "direction": "minimize"}],
            "constraints": [{"expr": "dB(S(1,1))", "op": "<=", "value": -12.0}],
            "min_elements": 2,
            "max_elements": 2,
            "max_structures": 8,
            "n_samples": 48,
            "refine_rounds": 2,
            "allow_resonant": False,
            "skeleton_s2p": s2p_path,
            "tolerance_pct": 0.0,
            "seed": 31,
        })
        ok(res.get("ok") is True, f"S2P skeleton exploration failed: {res}")
        eq(res["verdict"], "reachable", f"matching around mismatched S2P should be reachable: {res}")
        ok("s2p_device" in res["top_candidates"][0]["blocks"], "top candidate embeds s2p_device")
        # Attempting to promote an S2P candidate into topology_lib must return a clean error (unsupported kind)
        promo_err = boundary_explore.save_learned_topology_handler({
            "search_id": res["search_id"],
            "rank": 1,
        })
        ok("error" in promo_err, "promoting S2P skeleton into topology_lib should cleanly report unsupported kind")


def test_max_structures_up_to_500_and_failure_ledger_keys():
    """结构数上限 200 → 500（模式二验收要求枚举 ≥500）；失败结构必须留痕。"""
    band = {"start": 1.0, "stop": 2.0, "unit": "GHz"}
    res = boundary_explore.run_boundary_exploration_handler({
        "band": band,
        "objectives": [{"expr": "dB(S(2,1))", "direction": "maximize", "kind": "min_in_band",
                        "band": band}],
        "constraints": [{"expr": "dB(S(1,1))", "op": "<=", "value": -10.0, "kind": "max_in_band",
                         "band": band}],
        "min_elements": 2, "max_elements": 8, "max_structures": 500,
        "n_samples": 16, "refine_rounds": 0, "tolerance_pct": 0.0, "seed": 9, "top_k": 3,
    })
    ok(res.get("ok") is True, f"500-structure exploration failed: {res.get('error')}")
    ok(res.get("structures_generated", 0) > 200,
       f"cap must exceed the old 200, got {res.get('structures_generated')}")
    ok("structure_failures" in res and "structures_failed" in res,
       "failure ledger keys expected in the response")


def test_ads_verify_top_k_wiring():
    """迭代 4：boundary_explore 的 ads_verify_top_k 与设计搜索走同一条复核通道。"""
    calls = {"n": 0}
    original = design_search._ads_verify_top_candidates

    def fake_verify(candidates, freqs_hz, obj_items, con_items, global_band, top_n,
                    timeout_s=120.0):
        calls["n"] += 1
        eq(top_n, 1, "top_n 应取 ads_verify_top_k")
        for c in candidates[:top_n]:
            c["ads_verify"] = {"ran": True, "ok": True, "status": "ok", "agreed": True,
                               "ads_metrics": [], "max_metric_dev": 0.01, "elapsed_ms": 1.0}
            c["ads_verified"] = True
            c["ads_mismatch"] = False
        return {"requested": top_n, "succeeded": top_n, "agreed": top_n, "wall_ms": 5.0}

    design_search._ads_verify_top_candidates = fake_verify
    try:
        res = boundary_explore.run_boundary_exploration_handler({
            "band": {"start": 1.0, "stop": 2.0, "unit": "GHz"},
            "objectives": [{"expr": "dB(S(2,1))", "direction": "maximize", "kind": "min_in_band",
                            "band": {"start": 1.0, "stop": 2.0, "unit": "GHz"}}],
            "constraints": [{"expr": "dB(S(1,1))", "op": "<=", "value": -10.0,
                             "kind": "max_in_band",
                             "band": {"start": 1.0, "stop": 2.0, "unit": "GHz"}}],
            "min_elements": 2, "max_elements": 2, "max_structures": 4,
            "n_samples": 16, "refine_rounds": 0, "tolerance_pct": 0.0, "seed": 5,
            "ads_verify_top_k": 1,
        })
    finally:
        design_search._ads_verify_top_candidates = original
    ok(res.get("ok") is True, f"exploration failed: {res}")
    eq(calls["n"], 1, "复核通道应被调用一次")
    eq(res.get("ads_verified"), True, "复核一致时响应级 ads_verified 应为 True")
    ok((res.get("ads_verify") or {}).get("requested") == 1)
    top = (res.get("top_candidates") or [{}])[0]
    eq(top.get("ads_verified"), True, "compact 候选应带 ads_verified")


if __name__ == "__main__":
    raise SystemExit(run(globals(), title="boundary_explore (Mode-2 边界探索与拓扑沉淀)"))
