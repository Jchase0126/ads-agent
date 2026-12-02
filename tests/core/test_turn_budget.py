"""Budget finalization and repeated-failure regression; no ADS/network calls."""
import os
import sys
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from _harness import add_path, eq, ok, run
add_path("backend")
import agent


def test_budget_exhaustion_summarizes_without_tools_and_keeps_results():
    turn = agent.Turn({"max_tool_steps": 1}, [])
    requests, events = [], []
    def stream(cfg, messages, tools=None, **kw):
        requests.append(tools)
        if tools is not None:
            return {"tool_calls": [{"id": "one", "function": {
                "name": "get_workspace_info", "arguments": "{}"}}]}, None
        ok(any(m.get("role") == "tool" for m in messages))
        return {"content": "已读取工作区，仿真尚未执行。"}, None
    with patch.object(agent.llm, "chat_stream", stream), \
         patch.object(agent.tools_mod, "call", return_value={"ok": True}), \
         patch.object(agent.tools_mod, "is_local", return_value=False):
        turn.run(events.append)
    eq(len(requests), 2)
    eq(requests[-1], None)
    eq(events[-1]["type"], "done")
    ok("仿真尚未执行" in events[-1]["message"])
    ok(not any(e["type"] == "error" for e in events))


def test_cancel_at_final_tool_does_not_start_summary_request():
    turn = agent.Turn({"max_tool_steps": 1}, [])
    def stream(*a, **kw):
        return {"tool_calls": [{"id": "one", "function": {
            "name": "get_workspace_info", "arguments": "{}"}}]}, None
    def call(*a):
        turn.cancel()
        return {"ok": True}
    events = []
    with patch.object(agent.llm, "chat_stream", side_effect=stream) as llm, \
         patch.object(agent.tools_mod, "call", call), \
         patch.object(agent.tools_mod, "is_local", return_value=False):
        turn.run(events.append)
        eq(llm.call_count, 1)
    eq(events[-1]["type"], "cancelled")


def test_cancel_during_summary_discards_response_even_on_error():
    for fail in (False, True):
        turn = agent.Turn({"max_tool_steps": 1}, [])
        def stream(*a, **kw):
            turn.cancel()
            if fail:
                raise RuntimeError("interrupted")
            return {"content": "discard this"}, None
        events = []
        with patch.object(agent.llm, "chat_stream", stream):
            turn._finalize({}, [], events.append)
        eq(events[-1]["type"], "cancelled")
        ok(not any(e["type"] in ("assistant", "done", "error") for e in events))


def test_failed_or_incomplete_summary_returns_honest_fallback():
    for response in (RuntimeError("offline"), {"content": "partial", "complete": False}):
        turn = agent.Turn({"max_tool_steps": 1}, [])
        events = []
        with patch.object(agent.llm, "chat_stream", side_effect=(
                response if isinstance(response, Exception) else lambda *a, **kw: (response, None))):
            turn._finalize({}, [], events.append)
        eq(events[-1]["type"], "done")
        ok("不能据此认定任务成功" in events[-1]["message"])
        ok("partial" not in events[-1]["message"])


def test_identical_failed_calls_stop_after_three_and_answer_entire_batch():
    turn = agent.Turn({"max_tool_steps": 10}, [])
    events, requests = [], []
    def stream(cfg, messages, tools=None, **kw):
        requests.append(tools)
        if tools is None:
            ids = [m["tool_call_id"] for m in messages if m.get("role") == "tool"]
            eq(len(ids), 5)  # fourth call blocked, fifth in same batch also answered
            return {"content": "重复失败，已停止。"}, None
        count = len(requests)
        calls = [{"id": str(count), "function": {
            "name": "get_workspace_info", "arguments": "{}"}}]
        if count == 4:
            calls.append({"id": "extra", "function": {
                "name": "list_designs", "arguments": "{}"}})
        return {"tool_calls": calls}, None
    with patch.object(agent.llm, "chat_stream", stream), \
         patch.object(agent.tools_mod, "call", return_value={"error": "same failure"}) as tool, \
         patch.object(agent.tools_mod, "is_local", return_value=False):
        turn.run(events.append)
        eq(tool.call_count, 3)
    eq(events[-1]["type"], "done")
    ok("失败 3 次" in turn._halt_reason)


def test_changed_arguments_and_success_allow_further_calls():
    turn = agent.Turn({}, [])
    events, messages = [], []
    with patch.object(agent.tools_mod, "is_local", return_value=False), \
         patch.object(agent.tools_mod, "call", side_effect=[
             {"error": "failure"}, {"error": "failure"}, {"ok": True},
             {"error": "failure"}, {"error": "failure"}, {"error": "failure"},
             {"ok": True}]) as tool:
        for i, arg in enumerate(("{}", "{}", "{}", "{}", "{}", "{}", '{"cell":"new"}')):
            turn._run_tool_call(messages, {"id": str(i), "function": {
                "name": "get_workspace_info", "arguments": arg}}, events.append)
        eq(tool.call_count, 7)
    eq(turn._halt_reason, "")


# ---------------------------------------------------------------------------
# 预警分级（2026-10-12）：阈值随 max_tool_steps 比例缩放，两级各一次
# ---------------------------------------------------------------------------

def test_budget_warn_levels_scale_with_max_steps():
    eq(agent.budget_warn_levels(30), (6, 3), "默认 30 步：软 6 / 强 3")
    eq(agent.budget_warn_levels(60), (12, 6), "60 步：阈值翻倍，不再固定剩 4")
    eq(agent.budget_warn_levels(100), (20, 10), "100 步")
    eq(agent.budget_warn_levels(20), (4, 2), "20 步")
    eq(agent.budget_warn_levels(8), (3, 1), "8 步：小预算也从轻启用")
    ok(not (6 > 2 * agent.budget_warn_levels(6)[0]),
       "预算 <= 2×软阈值时两级都不启用（第一轮就喊很奇怪）")
    ok(not (5 > 2 * agent.budget_warn_levels(5)[0]), "5 步预算保持静默")


def _run_tool_only_turn(max_steps):
    """跑一轮「模型每步都发工具调用」的假对话，记录每次 LLM 请求现场。

    返回 (每次请求时的提醒消息快照列表, 面板事件)。提醒一旦注入会留在
    后续所有请求里 —— 断言看的是「首次出现」的请求序号，不是总数。
    """
    # 2026-11-29：这些用例靠「同一调用重复十来步」驱动，本来就是要测安全上限
    # 的旧机制（预警/裁剪/延长），所以显式关掉停滞检测（0 = 关闭）。
    turn = agent.Turn({"max_tool_steps": max_steps,
                       "stall_warn_steps": 0, "stall_stop_steps": 0}, [])
    events, snapshots = [], []

    def stream(cfg, messages, tools=None, **kw):
        snapshots.append({
            "soft": sum("开始收敛" in (m.get("content") or "")
                        for m in messages if m.get("role") == "user"),
            "hard": sum("立刻收敛" in (m.get("content") or "")
                        for m in messages if m.get("role") == "user"),
        })
        if tools is not None:
            return {"tool_calls": [{"id": "c", "function": {
                "name": "get_workspace_info", "arguments": "{}"}}]}, None
        return {"content": "总结收尾。"}, None

    with patch.object(agent.llm, "chat_stream", stream), \
         patch.object(agent.tools_mod, "call", return_value={"ok": True}), \
         patch.object(agent.tools_mod, "is_local", return_value=False):
        turn.run(events.append)
    return snapshots, events


def test_two_level_warns_fire_once_each_at_scaled_thresholds():
    # 10 步预算：软=3（step=7 步初注入，第 7 次请求可见）、强=1（step=9 步初）
    snapshots, events = _run_tool_only_turn(10)
    eq(len(snapshots), 11, "10 次工具步 + 1 次收尾总结")
    first_soft = next(i for i, s in enumerate(snapshots) if s["soft"])
    first_hard = next(i for i, s in enumerate(snapshots) if s["hard"])
    eq(first_soft, 6, "软提醒在 remaining=3 的步初注入，第 7 次请求即可见")
    eq(first_hard, 8, "强提醒在 remaining=1 的步初注入，第 9 次请求即可见")
    eq(snapshots[-1]["soft"], 1, "软提醒全程只注入一次")
    eq(snapshots[-1]["hard"], 1, "强提醒全程只注入一次")
    notices = [e for e in events if e["type"] == "notice" and "预算" in e.get("text", "")]
    eq(len(notices), 2, "面板收到软/强两条提醒")
    ok("还剩" in notices[0]["text"] and "仅剩" in notices[1]["text"],
       f"两级文案有别: {notices}")
    ok(events[-1]["type"] == "done", "步数用尽后正常走总结收尾")


def test_tiny_budget_stays_silent():
    snapshots, events = _run_tool_only_turn(5)
    eq(snapshots[-1]["soft"], 0, "5 步预算：无软提醒")
    eq(snapshots[-1]["hard"], 0, "5 步预算：无强提醒")
    ok(not any("预算" in e.get("text", "") for e in events if e["type"] == "notice"),
       "小预算不喊步数将尽")


# ---------------------------------------------------------------------------
# 预算自适应（2026-11-09）：仿真轮自动延长 + 强提醒裁剪枚举工具 + 可观测性
# ---------------------------------------------------------------------------

def _run_turn(max_steps, tool_name, stream_fn, cfg_extra=None):
    """跑一轮假对话：每个工具步都发 tool_name 调用，LLM 行为由 stream_fn 决定。

    stream_fn(cfg, messages, tools=None, **kw) 在 tools 非 None（工具步）与
    None（总结步）时分别被调用；返回 {"tool_calls": [...]} 或 {"content": ...}。
    """
    cfg = {"max_tool_steps": max_steps,
           "stall_warn_steps": 0, "stall_stop_steps": 0}   # 见 _run_tool_only_turn
    cfg.update(cfg_extra or {})
    turn = agent.Turn(cfg, [])
    events = []
    with patch.object(agent.llm, "chat_stream", stream_fn), \
         patch.object(agent.tools_mod, "call", return_value={"ok": True}), \
         patch.object(agent.tools_mod, "is_local", return_value=False):
        turn.run(events.append)
    return turn, events


def test_sim_turn_auto_extends_budget_once():
    # 2 步预算，模型第 1 步跑 run_simulation（成功 → sim_ok=1），第 2 步起
    # 继续发工具；预算耗尽时应自动延长 20 步而不是立刻总结收尾。
    requests = []

    def stream(cfg, messages, tools=None, **kw):
        requests.append(tools)
        if tools is None:
            return {"content": "迭代完成，总结收尾。"}, None
        return {"tool_calls": [{"id": f"c{len(requests)}", "function": {
            "name": "run_simulation", "arguments": "{}"}}]}, None

    turn, events = _run_turn(2, "run_simulation", stream)
    extends = [e for e in events if e["type"] == "notice" and "自动延长" in e.get("text", "")]
    eq(len(extends), 1, "仿真轮预算耗尽：恰好一条自动延长通知")
    eq(requests[-1], None, "延长后继续工具步，最终仍走无工具总结收尾")
    stats = events[-1]["stats"]
    eq(stats["extended_steps"], 20, "stats 记录延长 20 步")
    eq(stats["finished_reason"], "budget", "延长后再次耗尽 → budget 收尾")
    eq(turn.max_steps, 22, f"预算延长后 max_steps=22，实际 {turn.max_steps}")
    eq(stats["steps_used"], 22, "22 步全部兑现为真实请求轮")


def test_non_sim_turn_does_not_extend():
    # 同样 2 步预算但只做只读查询（无仿真）：耗尽后必须直接总结收尾，
    # 不得延长 —— 与旧行为一致（回归保护）。
    requests = []

    def stream(cfg, messages, tools=None, **kw):
        requests.append(tools)
        if tools is None:
            return {"content": "总结收尾。"}, None
        return {"tool_calls": [{"id": f"c{len(requests)}", "function": {
            "name": "get_workspace_info", "arguments": "{}"}}]}, None

    turn, events = _run_turn(2, "get_workspace_info", stream)
    ok(not any(e["type"] == "notice" and "自动延长" in e.get("text", "")
               for e in events), "无仿真轮不延长")
    eq(len(requests), 3, "2 工具步 + 1 总结步，无延长")
    eq(turn.max_steps, 2)
    eq(events[-1]["stats"]["extended_steps"], 0)


def test_extension_disabled_by_config():
    requests = []

    def stream(cfg, messages, tools=None, **kw):
        requests.append(tools)
        if tools is None:
            return {"content": "总结收尾。"}, None
        return {"tool_calls": [{"id": "c", "function": {
            "name": "run_simulation", "arguments": "{}"}}]}, None

    turn, events = _run_turn(2, "run_simulation", stream,
                             {"budget_auto_extend": False})
    ok(not any(e["type"] == "notice" and "自动延长" in e.get("text", "")
               for e in events), "budget_auto_extend=false 不延长")
    eq(len(requests), 3)


def test_extension_at_most_once_per_turn():
    # 延长只允许一次：延长后的 20 步再次全部烧完时，直接总结收尾。
    requests = []

    def stream(cfg, messages, tools=None, **kw):
        requests.append(tools)
        if tools is None:
            return {"content": "总结收尾。"}, None
        return {"tool_calls": [{"id": f"c{len(requests)}", "function": {
            "name": "run_simulation", "arguments": "{}"}}]}, None

    turn, events = _run_turn(2, "run_simulation", stream)
    extends = [e for e in events if e["type"] == "notice" and "自动延长" in e.get("text", "")]
    eq(len(extends), 1, "一轮最多延长一次")
    eq(turn.max_steps, 22, "2 + 20 = 22 步后耗尽")
    eq(events[-1]["stats"]["finished_reason"], "budget")
    # 22 个工具步请求 + 1 个总结请求
    eq(len([r for r in requests if r is not None]), 22)


def test_hard_warning_prunes_exploratory_tools():
    # 10 步预算（软 3 / 强 1，warnable）：强提醒在 remaining=1 的步初注入，
    # 同一步起的工具表不再含枚举/检索类工具，但保留读数据类工具。
    snapshots = []

    def stream(cfg, messages, tools=None, **kw):
        names = {t["function"]["name"] for t in (tools or [])} if tools is not None else None
        snapshots.append(names)
        if tools is None:
            return {"content": "总结收尾。"}, None
        return {"tool_calls": [{"id": "c", "function": {
            "name": "get_workspace_info", "arguments": "{}"}}]}, None

    schemas = [{"type": "function", "function": {"name": n, "parameters": {}}}
               for n in ("list_designs", "search_model_library",
                         "read_dataset", "get_workspace_info")]
    turn = agent.Turn({"max_tool_steps": 10}, [])
    events = []
    with patch.object(agent.llm, "chat_stream", stream), \
         patch.object(agent, "TOOLS", schemas), \
         patch.object(agent.tools_mod, "available_tools",
                      return_value=schemas, create=True), \
         patch.object(agent.tools_mod, "call", return_value={"ok": True}), \
         patch.object(agent.tools_mod, "is_local", return_value=False):
        turn.run(events.append)
    tool_snaps = [s for s in snapshots if s is not None]
    ok("list_designs" in tool_snaps[0], "强提醒前的请求保留全量工具表")
    pruned_at = next(i for i, s in enumerate(tool_snaps) if "list_designs" not in s)
    ok(pruned_at >= 8, f"裁剪应发生在强提醒之后（第 9 个请求起），实际第 {pruned_at + 1} 个")
    ok(all("read_dataset" in s for s in tool_snaps),
       "读数据类工具全程保留")
    ok(all(s for s in tool_snaps), "工具表不会被裁成空")


def test_prune_disabled_by_config():
    def stream(cfg, messages, tools=None, **kw):
        if tools is None:
            return {"content": "总结收尾。"}, None
        return {"tool_calls": [{"id": "c", "function": {
            "name": "get_workspace_info", "arguments": "{}"}}]}, None

    schemas = [{"type": "function", "function": {"name": n, "parameters": {}}}
               for n in ("list_designs", "read_dataset")]
    turn = agent.Turn({"max_tool_steps": 10,
                       "budget_prune_tools_on_hard": False}, [])
    seen = []

    def record_stream(cfg, messages, tools=None, **kw):
        seen.append(tools)
        return stream(cfg, messages, tools=tools, **kw)

    events = []
    with patch.object(agent.llm, "chat_stream", record_stream), \
         patch.object(agent, "TOOLS", schemas), \
         patch.object(agent.tools_mod, "available_tools",
                      return_value=schemas, create=True), \
         patch.object(agent.tools_mod, "call", return_value={"ok": True}), \
         patch.object(agent.tools_mod, "is_local", return_value=False):
        turn.run(events.append)
    ok(all(t and any(x["function"]["name"] == "list_designs" for x in t)
           for t in seen if t is not None),
       "budget_prune_tools_on_hard=false 时枚举工具全程保留")


def test_stats_payload_carries_budget_observability():
    turn = agent.Turn({"max_tool_steps": 10}, [])
    turn.steps_used = 7
    turn.finished_reason = "budget"
    turn._extend_used = 1
    turn.stats["calls"] = 11
    turn.stats["failed"] = 2
    turn._max_tool_calls = 30
    payload = turn._stats_payload("m")
    eq(payload["steps_used"], 7)
    eq(payload["max_steps"], 10)
    eq(payload["finished_reason"], "budget")
    eq(payload["extended_steps"], 20)
    eq(payload["tool_calls_used"], 11, "stats 记录实际执行的工具调用数")
    eq(payload["tool_calls_failed"], 2)
    eq(payload["max_tool_calls"], 30)
    ok(payload["requests"] is None, "契约 3.3：无 usage 时 requests 仍为 None")


def test_tool_call_cap_finalises_with_budget_reason():
    # 双计数副预算：步数预算很宽（50 步），但实际工具调用数上限 3 ——
    # 第 3 次调用完成后，下一轮循环顶直接转总结收尾（finished_reason=budget）。
    calls_made = []

    def stream(cfg, messages, tools=None, **kw):
        if tools is None:
            return {"content": "总结收尾。"}, None
        calls_made.append(1)
        return {"tool_calls": [{"id": f"c{len(calls_made)}", "function": {
            "name": "get_workspace_info", "arguments": "{}"}}]}, None

    turn, events = _run_turn(50, "get_workspace_info", stream,
                             {"budget_max_tool_calls": 3})
    stats = events[-1]["stats"]
    eq(stats["finished_reason"], "budget", "调用数上限触发 → budget 收尾")
    eq(stats["tool_calls_used"], 3, "stats 记录实际执行的工具调用数")
    eq(stats["max_tool_calls"], 3, "stats 记录调用数上限")
    eq(stats["steps_used"], 3, "3 次调用分属 3 步")
    ok(not any(e["type"] == "notice" and "自动延长" in e.get("text", "")
               for e in events), "非仿真轮：调用数上限也不触发延长")


def test_tool_call_cap_extends_when_simulated():
    # 调用数上限触发但本轮跑过仿真：与步数预算同一套续期 —— 两个预算同步
    # 延长，继续迭代直到延长后的调用数上限再次耗尽。
    calls_made = []

    def stream(cfg, messages, tools=None, **kw):
        if tools is None:
            return {"content": "总结收尾。"}, None
        calls_made.append(1)
        return {"tool_calls": [{"id": f"c{len(calls_made)}", "function": {
            "name": "run_simulation", "arguments": "{}"}}]}, None

    turn, events = _run_turn(50, "run_simulation", stream,
                             {"budget_max_tool_calls": 3,
                              "budget_extend_steps": 2})
    stats = events[-1]["stats"]
    extends = [e for e in events if e["type"] == "notice" and "自动延长" in e.get("text", "")]
    eq(len(extends), 1, "调用数上限触发：仿真轮同样自动延长一次")
    eq(stats["extended_steps"], 2)
    eq(turn.max_steps, 52, "步数上限同步 50+2")
    eq(turn._max_tool_calls, 5, "调用数上限同步 3+2=5")
    eq(stats["finished_reason"], "budget", "延长后再次耗尽 → budget 收尾")
    eq(stats["tool_calls_used"], 5, "延长后继续执行到 5 次调用")


def test_tool_call_cap_off_by_default():
    # 默认 0 = 不启用：即使连续调用也只按步数预算走，行为与旧版一致；
    # stats 仍如实暴露工具调用数供诊断。
    steps_returned = {"n": 0}

    def stream(cfg, messages, tools=None, **kw):
        if tools is None:
            return {"content": "总结收尾。"}, None
        steps_returned["n"] += 1
        if steps_returned["n"] >= 5:
            return {"content": "任务完成。"}, None
        return {"tool_calls": [{"id": "c", "function": {
            "name": "get_workspace_info", "arguments": "{}"}}]}, None

    turn, events = _run_turn(50, "get_workspace_info", stream)
    stats = events[-1]["stats"]
    eq(stats["finished_reason"], "complete", "默认关闭：5 步正常完成")
    eq(stats["tool_calls_used"], 4, "stats 仍如实记录 4 次工具调用")
    ok(stats["max_tool_calls"] is None, "未启用副预算时 max_tool_calls=None")


if __name__ == "__main__":
    sys.exit(run(globals(), "轮次预算与重复失败"))
