# -*- coding: utf-8 -*-
"""两种设计模式（拓扑库模式 + 探索边界模式）工具接线与模式路由集成测试。

验证 9 个本地工具在 tools.py / agent.py 的完整闭环：
  1. TOOLS schema、LOCAL_TOOLS、TIMEOUTS 注册完整；
  2. 只读并行白名单与三态模式（auto / library / explore）工具可见性隔离；
  3. library 模式强制屏蔽 run_boundary_exploration / save_learned_topology；
  4. explore 模式端到端：explain_rf_effects → check_circuit_invariants →
     run_boundary_exploration → save_learned_topology → generate_build_plan；
  5. auto 模式端到端：search_topologies → get_topology → evaluate_circuit →
     run_design_search → generate_build_plan；
  6. 诚实红线：解析结果必须显式携带 analytic_prescreen_only=True 与 ads_verified=False；
  7. 动态系统提示词随 design_mode 正确切换。
"""

from __future__ import annotations

import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from _harness import add_path, contains, eq, ok, run  # noqa: E402

add_path()
add_path("backend")

import agent  # noqa: E402
import tools as tools_mod  # noqa: E402

TWO_MODE_TOOLS = {
    "search_topologies",
    "get_topology",
    "evaluate_circuit",
    "run_design_search",
    "generate_build_plan",
    "explain_rf_effects",
    "check_circuit_invariants",
    "run_boundary_exploration",
    "save_learned_topology",
}


def test_two_mode_tools_registered_in_schema_and_local():
    names = {t["function"]["name"] for t in tools_mod.TOOLS}
    missing = TWO_MODE_TOOLS - names
    eq(missing, set(), f"TOOLS 缺少设计模式工具: {missing}")
    for name in TWO_MODE_TOOLS:
        ok(tools_mod.is_local(name), f"{name} 必须归入 LOCAL_TOOLS")
        ok(name in tools_mod.TIMEOUTS, f"{name} 必须有 TIMEOUTS 配置")
        ok(tools_mod.TIMEOUTS[name] > 0, f"{name} 超时必须为正")


def test_parallel_safe_whitelist():
    for name in ("search_topologies", "get_topology", "evaluate_circuit",
                 "generate_build_plan", "explain_rf_effects", "check_circuit_invariants"):
        ok(agent._parallel_safe_tool(name), f"{name} 应允许并行只读执行")
    for name in ("run_design_search", "run_boundary_exploration", "save_learned_topology"):
        ok(not agent._parallel_safe_tool(name), f"{name} 有落盘或重计算，不应进并行只读白名单")


def test_parallel_safe_whitelist_is_explicit():
    """前缀规则已废除：只认显式白名单，且集合与 TOOLS 全表对得上（2026-12-01）。"""
    # a) 假前缀名不得自动获得并行资格——未来新增同前缀写工具不会被误并行
    for name in ("list_future_tool", "get_something_new", "search_not_yet_whitelisted"):
        ok(not agent._parallel_safe_tool(name), f"{name} 未显式入白名单，不得并行")
    ok(not agent._parallel_safe_tool(""), "空工具名不得并行")
    ok(not agent._parallel_safe_tool("list_designs_typo"), "拼错的工具名不得并行")

    # b) 对照 tools_mod.TOOLS 全表：集合内每个名字都真实存在
    names = {t["function"]["name"] for t in tools_mod.TOOLS}
    unknown = agent._PARALLEL_READ_ONLY_TOOLS - names
    eq(unknown, set(), f"并行白名单里有 TOOLS 表不存在的工具: {unknown}")

    # c) 集合不得含写/仿真/导入/会话态类工具
    banned = {
        "build_schematic", "set_design_variables", "run_simulation", "run_python",
        "run_optimization", "run_design_optimization", "run_compute",
        "annotate_rf_chain", "create_workspace", "build_data_display",
        "repair_model_includes", "validate_model_import", "place_device_component",
    }
    ok(not (agent._PARALLEL_READ_ONLY_TOOLS & banned),
       f"并行白名单混入了写/仿真类工具: {agent._PARALLEL_READ_ONLY_TOOLS & banned}")
    for prefix in ("open_", "publish_", "import_", "save_", "run_", "build_", "set_"):
        leaked = {n for n in agent._PARALLEL_READ_ONLY_TOOLS if n.startswith(prefix)}
        eq(leaked, set(), f"并行白名单不得含 {prefix}* 工具: {leaked}")

    # d) 行为不缩：TOOLS 表里所有 list_* / get_* / search_* 只读检索工具
    #    必须一个不少地留在白名单里（过去前缀规则让它们全部并行）
    readonly_by_prefix = {n for n in names if n.startswith(("list_", "get_", "search_"))}
    missing = readonly_by_prefix - agent._PARALLEL_READ_ONLY_TOOLS
    eq(missing, set(), f"只读检索类工具掉出并行白名单（行为回缩）: {missing}")


def test_design_mode_prompt_and_tool_visibility():
    t_auto = agent.Turn({"llm_model": "test", "design_mode": "auto"}, [], turn_id="m_auto")
    t_lib = agent.Turn({"llm_model": "test", "design_mode": "library"}, [], turn_id="m_lib")
    t_exp = agent.Turn({"llm_model": "test", "design_mode": "explore"}, [], turn_id="m_exp")
    t_bad = agent.Turn({"llm_model": "test", "design_mode": "invalid"}, [], turn_id="m_bad")

    eq(t_auto.design_mode, "auto")
    eq(t_lib.design_mode, "library")
    eq(t_exp.design_mode, "explore")
    eq(t_bad.design_mode, "auto", "非法 design_mode 应安全回落 auto")

    # library 模式物理屏蔽模式二工具，且拦截直接调用
    lib_names = {t["function"]["name"] for t in t_lib._tool_schemas(t_lib.cfg)}
    ok("run_design_search" in lib_names, "library 模式应保留 run_design_search")
    ok("run_boundary_exploration" not in lib_names, "library 模式应屏蔽 run_boundary_exploration")
    ok("save_learned_topology" not in lib_names, "library 模式应屏蔽 save_learned_topology")

    blocked = t_lib._run_local_tool("run_boundary_exploration", {}, lambda _e: None)
    ok("error" in blocked, "library 模式直接调用 run_boundary_exploration 应被拒")

    # auto / explore 模式可见全部探索工具
    exp_names = {t["function"]["name"] for t in t_exp._tool_schemas(t_exp.cfg)}
    ok("run_boundary_exploration" in exp_names, "explore 模式应可见 run_boundary_exploration")
    ok("save_learned_topology" in exp_names, "explore 模式应可见 save_learned_topology")

    # 动态提示词随模式切换
    contains(t_auto._system_prompt(t_auto.cfg), "自动模式（auto）")
    contains(t_lib._system_prompt(t_lib.cfg), "拓扑库模式（library）")
    contains(t_exp._system_prompt(t_exp.cfg), "探索边界模式（explore）")
    contains(agent.SYSTEM_PROMPT, "analytic_prescreen_only")


def test_mode1_end_to_end_search_to_build_plan():
    old_data = os.environ.get("ADS_AGENT_DATA_DIR")
    with tempfile.TemporaryDirectory() as tmp:
        os.environ["ADS_AGENT_DATA_DIR"] = tmp
        try:
            turn = agent.Turn({"llm_model": "test", "design_mode": "library"}, [], turn_id="t_mode1")
            emit = lambda _ev: None

            sres = turn._run_local_tool("search_topologies", {"class": "filter"}, emit)
            ok(sres.get("ok"), f"search_topologies 应成功: {sres}")
            ok(sres.get("count", 0) >= 3, "扩充后 filter 类应至少有 3 个拓扑")

            gres = turn._run_local_tool("get_topology", {"id": "filter.lpf_5th"}, emit)
            ok(gres.get("ok"), f"get_topology 应能读取新增 5 阶低通: {gres}")
            eq(gres["topology"]["id"], "filter.lpf_5th")

            eres = turn._run_local_tool("evaluate_circuit", {
                "topology_id": "filter.lpf_3rd",
                "band": {"start_hz": 1e8, "stop_hz": 5e9},
                "n_points": 51,
            }, emit)
            ok(eres.get("ok"), f"evaluate_circuit 应成功: {eres}")
            eq(eres.get("analytic_prescreen_only"), True)
            eq(eres.get("ads_verified"), False)
            ok(isinstance(eres.get("phase_summary"), dict), "evaluate_circuit 应含 phase_summary")

            dres = turn._run_local_tool("run_design_search", {
                "band": {"start_hz": 1e8, "stop_hz": 5e9},
                "topology_ids": ["filter.lpf_3rd"],
                "objectives": [
                    {"expr": "dB(S(2,1))", "direction": "maximize",
                     "kind": "min_in_band", "band": {"start_hz": 1e8, "stop_hz": 5e8}},
                ],
                "constraints": [
                    {"expr": "dB(S(2,1))", "op": ">=", "value": -1.5,
                     "kind": "min_in_band", "band": {"start_hz": 1e8, "stop_hz": 5e8}},
                    {"expr": "dB(S(2,1))", "op": "<=", "value": -15.0,
                     "kind": "max_in_band", "band": {"start_hz": 2.5e9, "stop_hz": 5e9}},
                ],
                "n_samples": 64,
                "refine_rounds": 1,
                "seed": 42,
            }, emit)
            ok(dres.get("ok"), f"run_design_search 应成功: {dres}")
            eq(dres.get("analytic_prescreen_only"), True)
            eq(dres.get("ads_verified"), False)
            search_id = dres.get("search_id")
            ok(search_id and search_id.startswith("srch_"), f"应返回有效 search_id: {search_id}")

            pres = turn._run_local_tool("generate_build_plan", {
                "search_id": search_id,
                "rank": 1,
                "parameterize_vars": True,
            }, emit)
            ok(pres.get("ok"), f"generate_build_plan 应成功: {pres}")
            plan = pres.get("plan") or {}
            eq(plan.get("layout"), "auto")
            ok(bool(plan.get("variables")), "parameterize_vars=True 应产出 VAR 字典")
        finally:
            if old_data is None:
                os.environ.pop("ADS_AGENT_DATA_DIR", None)
            else:
                os.environ["ADS_AGENT_DATA_DIR"] = old_data


def test_mode2_end_to_end_invariants_explore_learn_and_build():
    old_data = os.environ.get("ADS_AGENT_DATA_DIR")
    with tempfile.TemporaryDirectory() as tmp:
        os.environ["ADS_AGENT_DATA_DIR"] = tmp
        try:
            turn = agent.Turn({"llm_model": "test", "design_mode": "explore"}, [], turn_id="t_mode2")
            emit = lambda _ev: None

            # 1. explain_rf_effects
            ef = turn._run_local_tool("explain_rf_effects", {"query": "shunt_L"}, emit)
            ok(ef.get("ok"), f"explain_rf_effects 应成功: {ef}")
            ok(ef.get("count", 0) >= 1, "应查到 shunt_L 物理效应卡")

            # 2. check_circuit_invariants (检测串联大电感阻断信号)
            blocked_ir = {
                "schema": "ads-agent-circuit-linear", "schema_version": "0.1",
                "ports": [{"num": 1, "node": "P1", "z0": 50.0},
                          {"num": 2, "node": "P2", "z0": 50.0}],
                "elements": [{"id": "L1", "kind": "L", "nodes": ["P1", "P2"],
                              "params": {"L": 1e-5}}],  # 10 uH @ 1 GHz >> 20*Z0
            }
            inv = turn._run_local_tool("check_circuit_invariants", {
                "circuit": blocked_ir,
                "band": {"start_hz": 1e9, "stop_hz": 2e9},
            }, emit)
            ok(inv.get("severity") == "block", f"串联 10 uH 阻断信号应判 block: {inv}")

            # 3. run_boundary_exploration
            exp = turn._run_local_tool("run_boundary_exploration", {
                "band": {"start_hz": 5e8, "stop_hz": 3e9},
                "objectives": [
                    {"expr": "dB(S(2,1))", "direction": "maximize",
                     "kind": "min_in_band", "band": {"start_hz": 5e8, "stop_hz": 1e9}},
                ],
                "constraints": [
                    {"expr": "dB(S(2,1))", "op": ">=", "value": -2.0,
                     "kind": "min_in_band", "band": {"start_hz": 5e8, "stop_hz": 1e9}},
                    {"expr": "dB(S(2,1))", "op": "<=", "value": -12.0,
                     "kind": "min_in_band", "band": {"start_hz": 2.3e9, "stop_hz": 2.5e9}},
                ],
                "min_elements": 2,
                "max_elements": 4,
                "max_structures": 10,
                "n_samples": 48,
                "refine_rounds": 1,
                "seed": 7,
            }, emit)
            ok(exp.get("ok"), f"run_boundary_exploration 应成功: {exp}")
            eq(exp.get("analytic_prescreen_only"), True)
            eq(exp.get("ads_verified"), False)
            ok(isinstance(exp.get("envelope_by_n_elements"), dict), "应返回 envelope_by_n_elements")
            expl_id = exp.get("search_id")
            ok(expl_id and expl_id.startswith("expl_"), f"应返回 expl_* search_id: {expl_id}")

            # 4. save_learned_topology
            saved = turn._run_local_tool("save_learned_topology", {
                "search_id": expl_id,
                "rank": 1,
                "id": "learned.test_mode2_net",
                "name": "测试习得网络",
                "class": "filter",
            }, emit)
            ok(saved.get("ok"), f"save_learned_topology 应成功: {saved}")

            # 5. generate_build_plan directly from expl_* search_id
            plan_res = turn._run_local_tool("generate_build_plan", {
                "search_id": expl_id,
                "rank": 1,
            }, emit)
            ok(plan_res.get("ok"), f"expl_* 候选应能直接转建图计划: {plan_res}")
            ok(len((plan_res.get("plan") or {}).get("instances") or []) >= 4)
        finally:
            if old_data is None:
                os.environ.pop("ADS_AGENT_DATA_DIR", None)
            else:
                os.environ["ADS_AGENT_DATA_DIR"] = old_data


def test_generate_build_plan_rejects_bad_inputs():
    turn = agent.Turn({"llm_model": "test"}, [], turn_id="t_mode1_err")
    res = turn._run_local_tool("generate_build_plan", {}, lambda _ev: None)
    ok("error" in res, "空参数应报错")
    res2 = turn._run_local_tool("generate_build_plan", {"search_id": "srch_nonexistent"}, lambda _ev: None)
    ok("error" in res2, "不存在的 search_id 应报错")


if __name__ == "__main__":
    raise SystemExit(run(globals(), title="两种设计模式工具接线与三态路由"))
