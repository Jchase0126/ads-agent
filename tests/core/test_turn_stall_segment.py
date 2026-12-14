"""步数预算退居安全带（2026-11-29）：停滞检测 + 上下文交接自动续跑；不触 ADS/网络。

改造前的三个实测问题：
  * 固定步数上限（运行配置里是 30）是日常约束，52% 的回合跑进预警区；
  * 用尽即结束，用户只能输入"继续"，而"继续"丢掉全部工具结果；
  * 上下文溢出时无摘要地丢中间消息，只保全会话第一条 user（往往是
    "当前工作区有哪些设计"），真正的需求在中段被删。

改造后的契约（本文件逐条固化）：
  * 默认上限 300 只是安全带：80 步的顺利任务不触发任何"预算"提醒，状态文案不带 /N；
  * 停滞检测：连续重复同样的调用且结果不变 → 提醒一次 → 再不收手就总结收尾；
    换了参数、或结果变了（轮询作业）都算有新信息，计数清零；
  * 上下文溢出：本轮需求原样保留，较早的操作进交接账本，本轮不结束、自动续跑，
    工具配对始终合法，发送体量不超预算；
  * 关闭自动续跑（budget_auto_segment=false）时回到旧的压缩标记；
  * 单轮运行时间上限到点转总结收尾。
"""
import json
import os
import sys
import time
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from _harness import add_path, contains, eq, ok, run
add_path("backend")
import agent


def _pairs_valid(messages: list) -> bool:
    """API 配对不变量：每条 tool 消息的 owner assistant 必须在其前方连续出现。"""
    active = set()
    for m in messages:
        if m.get("role") == "assistant" and m.get("tool_calls"):
            active = {tc.get("id") for tc in m["tool_calls"] if tc.get("id")}
        elif m.get("role") == "tool":
            if m.get("tool_call_id") not in active:
                return False
        else:
            active = set()
    return True


def _run(cfg, history, stream, tool):
    turn = agent.Turn(cfg, history)
    events = []
    with patch.object(agent.llm, "chat_stream", stream), \
         patch.object(agent.tools_mod, "call", side_effect=tool), \
         patch.object(agent.tools_mod, "is_local", return_value=False):
        turn.run(events.append)
    return turn, events


def _notices(events):
    return [e["text"] for e in events if e["type"] == "notice"]


def _call(call_id, name, args):
    return {"id": call_id, "type": "function",
            "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}


# ---------------------------------------------------------------------------
# 默认值
# ---------------------------------------------------------------------------

def test_defaults_demote_step_budget_to_safety_belt():
    eq(agent.DEFAULT_MAX_STEPS, 300)
    turn = agent.Turn({}, [])
    eq(turn.max_steps, 300)
    eq(turn._time_limit_s, agent.DEFAULT_TURN_TIME_LIMIT_S)
    eq(turn._stall_warn_at, 4)
    eq(turn._stall_stop_at, 8)
    ok(turn._auto_segment)
    import config
    eq(config.DEFAULTS["max_tool_steps"], 300)
    eq(config.DEFAULTS["turn_time_limit_s"], 3600.0)
    eq(config.DEFAULTS["stall_warn_steps"], 4)
    eq(config.DEFAULTS["stall_stop_steps"], 8)
    ok(config.DEFAULTS["budget_auto_segment"])
    eq(config.DEFAULTS["handoff_budget_chars"], 12000)
    # 三处默认值落点要一致：示例配置、安装器写出的模板
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    example = open(os.path.join(root, "config.example.ini"), encoding="utf-8").read()
    contains(example, "max_tool_steps = 300")
    contains(example, "budget_auto_segment = true")
    contains(example, "turn_time_limit_s = 3600")
    paths_src = open(os.path.join(root, "backend", "paths.py"), encoding="utf-8").read()
    contains(paths_src, "max_tool_steps = 300")
    contains(paths_src, "budget_auto_segment = true")


def test_stall_thresholds_can_be_disabled_and_warn_must_precede_stop():
    turn = agent.Turn({"stall_warn_steps": 0, "stall_stop_steps": 0}, [])
    eq((turn._stall_warn_at, turn._stall_stop_at), (0, 0))
    turn = agent.Turn({"stall_warn_steps": 6, "stall_stop_steps": 6}, [])
    eq(turn._stall_warn_at, 5, "提醒阈值不得晚于收尾阈值")
    eq(turn._stall_stop_at, 6)
    turn = agent.Turn({"stall_warn_steps": 2}, [])
    eq(turn._stall_stop_at, 8, "只给提醒阈值时收尾阈值取默认")


# ---------------------------------------------------------------------------
# 顺利的长任务：不再被步数掐断
# ---------------------------------------------------------------------------

def test_smooth_long_turn_is_not_cut_and_status_hides_the_ceiling():
    steps = 80
    requests, events = [], []
    counter = [0]

    def stream(cfg, messages, tools=None, **kw):
        if tools is None:
            raise AssertionError("顺利的任务不应进入总结收尾")
        if len(requests) >= steps:
            return {"content": "任务完成。"}, None
        requests.append(tools)
        n = len(requests)
        return {"tool_calls": [_call(f"c{n}", "get_workspace_info", {"i": n})]}, None

    def tool(*a, **kw):
        counter[0] += 1
        return {"ok": True, "i": counter[0]}

    turn, events = _run({}, [], stream, tool)
    eq(len(requests), steps)
    eq(turn.steps_used, steps + 1, "80 个工具步 + 最后一步给出结论")
    eq(turn.finished_reason, "complete")
    eq(events[-1]["type"], "done")
    eq(events[-1]["message"], "任务完成。")
    merged = " ".join(_notices(events))
    ok("预算" not in merged and "停滞" not in merged, f"顺利任务不应有任何预算/停滞提醒: {merged}")
    statuses = [e["text"] for e in events if e["type"] == "status"]
    eq(len(statuses), steps + 1)
    ok(all("/" not in s for s in statuses), f"状态文案不再显示步数上限: {statuses[:3]}")
    contains(statuses[0], "第 1 步")
    eq(events[-1]["stats"]["segments"], 1)


# ---------------------------------------------------------------------------
# 停滞检测
# ---------------------------------------------------------------------------

def test_repeated_identical_calls_are_stall_and_end_the_turn():
    requests = []

    def stream(cfg, messages, tools=None, **kw):
        requests.append([dict(m) for m in messages])
        if tools is None:
            return {"content": "卡在同一个调用上，已收尾。"}, None
        n = len(requests)
        return {"tool_calls": [_call(f"c{n}", "get_workspace_info", {})]}, None

    turn, events = _run({}, [], stream, lambda *a, **kw: {"ok": True})
    eq(turn.finished_reason, "stall")
    # 第 1 步是首次调用（有新信息），之后每步都没有新信息；连续 8 步后收尾
    eq(turn.steps_used, agent.DEFAULT_STALL_STOP_STEPS + 1)
    hints = [m for m in requests[-1] if str(m.get("content") or "").startswith("【停滞提醒】")]
    eq(len(hints), 1, "停滞提醒只注入一次")
    contains(hints[0]["content"], f"最近 {agent.DEFAULT_STALL_WARN_STEPS} 步")
    warned = [t for t in _notices(events) if "已提醒改变策略" in t]
    eq(len(warned), 1)
    ok(any("没有任何新进展" in t for t in _notices(events)), "收尾原因要如实告诉用户")
    eq(events[-1]["type"], "done")
    eq(events[-1]["stats"]["finished_reason"], "stall")
    ok(turn.steps_used < turn.max_steps, "与步数上限无关：远没到安全上限就停了")
    ok(not any(e["type"] == "error" for e in events))


def test_stall_counter_resets_when_arguments_or_results_change():
    turn = agent.Turn({}, [])

    def step(call_id, args, result):
        messages = [{"role": "tool", "tool_call_id": call_id, "content": result}]
        return turn._note_step_progress(messages, [_call(call_id, "get_design_variables", args)], 0)

    ok(step("a", {"cell": "x"}, "r1"), "首次调用有新信息")
    eq(turn._stall_steps, 0)
    ok(not step("b", {"cell": "x"}, "r1"), "同调用同结果：没有新信息")
    eq(turn._stall_steps, 1)
    ok(step("c", {"cell": "x"}, "r2"), "结果变了（比如在轮询一个还在跑的作业）：有新信息")
    eq(turn._stall_steps, 0)
    ok(not step("d", {"cell": "x"}, "r2"))
    ok(not step("e", {"cell": "x"}, "r2"))
    eq(turn._stall_steps, 2)
    ok(step("f", {"cell": "y"}, "r2"), "换了参数：有新信息")
    eq(turn._stall_steps, 0)
    ok(not step("g", {"cell": "y"}, "r2"))
    ok(step("h", {"a": 1, "b": 2}, "k"))
    ok(not step("i", {"b": 2, "a": 1}, "k"), "参数键顺序不同、内容相同 = 同一个调用")
    eq(turn._stall_steps, 1)
    # 同一步里既有重复调用又有新调用：算有新信息
    messages = [{"role": "tool", "tool_call_id": "j", "content": "k"},
                {"role": "tool", "tool_call_id": "k", "content": "new"}]
    fresh = turn._note_step_progress(
        messages, [_call("j", "get_design_variables", {"a": 1, "b": 2}),
                   _call("k", "list_designs", {})], 0)
    ok(fresh)
    eq(turn._stall_steps, 0)


# ---------------------------------------------------------------------------
# 上下文交接自动续跑
# ---------------------------------------------------------------------------

_HISTORY = [
    {"role": "user", "content": "旧问题：当前工作区有哪些设计"},
    {"role": "assistant", "content": "旧回答：有 LNA_V3 和 MIXER_V1 两个设计。"},
    {"role": "user", "content": "本轮需求：设计 2.4G 放大器，S11 <= -10 dB，增益 >= 12 dB"},
]
_STEPS = 40


def _looping_llm(requests):
    def stream(cfg, messages, tools=None, **kw):
        requests.append([dict(m) for m in messages])
        if tools is None:
            return {"content": "放大器设计完成。"}, None
        if len(requests) > _STEPS:
            return {"content": "放大器设计完成。"}, None
        n = len(requests)
        return {"tool_calls": [_call(f"c{n}", "get_workspace_info", {"step": n})]}, None
    return stream


def _counting_tool(counter):
    def tool(*a, **kw):
        counter[0] += 1
        return {"ok": True, "step": counter[0], "data": "d" * 30}
    return tool


def test_context_overflow_keeps_request_and_continues_automatically():
    budget = 3200
    cfg = {"context_budget_chars": budget, "handoff_budget_chars": 1500}
    requests, counter = [], [0]
    with patch.object(agent, "SYSTEM_PROMPT", "SYS-PROMPT"):
        turn, events = _run(cfg, list(_HISTORY), _looping_llm(requests), _counting_tool(counter))
    eq(turn.finished_reason, "complete", "上下文满了也不能结束本轮")
    eq(turn.steps_used, _STEPS + 1)
    ok(2 <= turn._segments <= _STEPS // 2,
       f"整理一次要能撑好几步，不能每步都整理（40 步实际 {turn._segments} 段）")
    eq(sum("自动继续" in t for t in _notices(events)), turn._segments - 1)
    ok(not any(e["type"] == "error" for e in events))

    last = requests[-1]
    handoffs = [m for m in last if str(m.get("content") or "").startswith(agent.HANDOFF_MARK)]
    eq(len(handoffs), 1, "任何时刻只有一条交接消息（旧的并入账本）")
    ledger = handoffs[0]["content"]
    ok(not any(str(m.get("content") or "").startswith("【上下文压缩】") for m in last),
       "不再使用旧的压缩标记")
    # 本轮需求原样保留；会话第一条 user（旧问题）只以账本摘要的形式存在
    kept = [m["content"] for m in last if m.get("role") == "user"]
    contains(kept, "本轮需求：设计 2.4G 放大器，S11 <= -10 dB，增益 >= 12 dB")
    ok(not any(c.startswith("旧问题") for c in kept), "旧回合的 user 不再原样占预算")
    # 账本分两段：对话背景（条数少、长期有用）与操作记录（越新越重要）
    contains(ledger, "对话背景：")
    contains(ledger, "用户: 旧问题：当前工作区有哪些设计")
    contains(ledger, "助手: 旧回答：有 LNA_V3 和 MIXER_V1 两个设计。")
    contains(ledger, "操作记录（调用 → 结果摘要）：")
    contains(ledger, "get_workspace_info(")
    contains(ledger, "→ {", "操作记录记的是「调用(参数摘要) → 结果摘要」")
    contains(ledger, "\"ok\": true", "结果摘要里能看到执行是否成功")
    contains(ledger, "条操作已省略", "40 步的操作记录放不进小账本：最早的省略并注明")
    contains(ledger, "本轮的用户需求和最近的消息原样保留")
    ok("【步数提醒】" not in ledger and "【停滞提醒】" not in ledger,
       "系统插入的提醒不进账本")
    # 每次请求：配对合法、体量不超预算
    for i, messages in enumerate(requests):
        ok(_pairs_valid(messages), f"第 {i + 1} 次请求出现孤儿 tool 消息")
        size = turn._context_size(messages)
        ok(size <= budget, f"第 {i + 1} 次请求体量 {size} 超过预算 {budget}")
    # 最近 10 步的调用记录一定还能在账本或最近消息里找到（更早的被省略是设计行为）
    def step_ids(messages):
        found = set()
        for m in messages:
            for tc in m.get("tool_calls") or []:
                try:
                    found.add(json.loads(tc["function"]["arguments"]).get("step"))
                except (KeyError, ValueError, TypeError):
                    pass
        return found
    recent = set()
    for messages in requests[-6:]:
        recent |= step_ids(messages)
    for n in range(_STEPS - 9, _STEPS + 1):
        ok(n in recent or f'"step": {n}' in " ".join(
            str(m.get("content") or "") for m in requests[-1]),
            f"第 {n} 步的记录应可追溯")
    eq(events[-1]["stats"]["segments"], turn._segments)


def test_two_overflow_rounds_keep_single_handoff_ledger():
    """两轮溢出：任何一次请求里交接消息都必须恰好 1 条（防新旧两份账本并存）。

    第一道防线是 _segment_context 开头的 head_ids（已有交接消息不占预算，
    不进尾部也不进 dropped）；这里额外直接构造"旧交接消息在上下文中、且
    第二遍挪回空间充足"的场景，验证挪回循环也不会把旧交接带回尾部——
    两道防线口径一致。
    """
    budget = 3200
    cfg = {"context_budget_chars": budget, "handoff_budget_chars": 1500}
    requests, counter = [], [0]
    with patch.object(agent, "SYSTEM_PROMPT", "SYS-PROMPT"):
        turn, events = _run(cfg, list(_HISTORY), _looping_llm(requests), _counting_tool(counter))
    ok(turn._segments >= 2, f"要构造至少两轮溢出（实际 {turn._segments} 段）")
    seen_handoff = False
    for idx, messages in enumerate(requests):
        handoffs = [m for m in messages
                    if str(m.get("content") or "").startswith(agent.HANDOFF_MARK)]
        ok(len(handoffs) <= 1,
           f"第 {idx + 1} 次请求出现 {len(handoffs)} 条交接消息（新旧两份账本并存）")
        if handoffs:
            seen_handoff = True
        else:
            ok(not seen_handoff, f"第 {idx + 1} 次请求：交接消息一旦出现就不该再消失")
    handoffs = [m for m in requests[-1]
                if str(m.get("content") or "").startswith(agent.HANDOFF_MARK)]
    eq(len(handoffs), 1, "最后一次请求应恰好 1 条交接消息")

    # 直接构造：旧交接消息在上下文中，第二遍挪回确实发生（有消息被挪回尾部）。
    # 断言整理结果恰好 1 条交接消息，旧交接本体不再出现，被挤出的消息以账本
    # 条目的形式（而不是消息本体）可追溯。
    t2 = agent.Turn({"context_budget_chars": 3000, "handoff_budget_chars": 1200}, [])
    t2._segments = 1
    old_marker = "旧账本文本：整理后不得再以消息形式出现"
    msgs = [
        {"role": "system", "content": "SYS"},
        {"role": "user", "content": "本轮需求：设计 2.4G 放大器"},
        {"role": "user", "content": agent.HANDOFF_MARK + "上下文接近上限。" + old_marker},
    ]
    for n in range(16):
        msgs.append({"role": "assistant", "content": "",
                     "tool_calls": [_call(f"c{n}", "get_workspace_info", {"step": n})]})
        # 中段一对特大：第一遍从最新往回收时被它卡住，尾部收得浅，
        # 第二遍挪回因此有空间（挪回路径真正被走到）
        data = 400 if n == 10 else 40
        msgs.append({"role": "tool", "tool_call_id": f"c{n}",
                     "content": json.dumps({"ok": True, "step": n, "data": "d" * data})})
    out, size = t2._segment_context(msgs, lambda _e: None)
    handoffs = [m for m in out
                if str(m.get("content") or "").startswith(agent.HANDOFF_MARK)]
    eq(len(handoffs), 1, "整理后应恰好 1 条交接消息（旧交接不得挪回并存）")
    ok(all(old_marker not in str(m.get("content") or "") for m in out),
       "旧交接消息本体不得出现在整理结果里（其条目只以账本形式存在）")
    ok(_pairs_valid(out), "挪回/跳过不得破坏工具配对")
    ok(size <= 3000, f"整理后体量 {size} 超预算 3000")
    eq(t2._segments, 2, "调用一次整理应恰好推进一段")
    # 第二遍挪回确实发生了：卡住第一遍的 c10 一对应被挪回尾部
    ok(any(m.get("tool_call_id") == "c10" for m in out),
       "第二遍挪回应把 c10 一对带回尾部（挪回路径必须被走到）")
    n_pairs = sum(1 for m in out if m.get("role") == "assistant" and m.get("tool_calls"))
    ok(2 <= n_pairs < 16, f"应有部分消息被挪回尾部（实际 {n_pairs} 对）")
    ok(not any(m.get("tool_call_id") == "c0" or
               any(tc.get("id") == "c0" for tc in m.get("tool_calls") or [])
               for m in out),
       "最早的一对消息应留在账本里而不是原样挪回")
    ledger = handoffs[0]["content"]
    contains(ledger, '"step": 8', "留在账本的消息其调用记录应可追溯")
    contains(ledger, "条操作已省略", "账本超限应省略最早条目并注明")


def test_auto_segment_off_falls_back_to_old_compaction():
    cfg = {"context_budget_chars": 3200, "budget_auto_segment": False}
    requests, counter = [], [0]
    with patch.object(agent, "SYSTEM_PROMPT", "SYS-PROMPT"):
        turn, events = _run(cfg, list(_HISTORY), _looping_llm(requests), _counting_tool(counter))
    eq(turn.finished_reason, "complete")
    eq(turn._segments, 1)
    ok(any(str(m.get("content") or "").startswith("【上下文压缩】") for m in requests[-1]),
       "关闭自动续跑：回到旧的压缩标记")
    ok(not any(str(m.get("content") or "").startswith(agent.HANDOFF_MARK) for m in requests[-1]))
    ok(not any("自动继续" in t for t in _notices(events)))


def test_handoff_ledger_keeps_only_the_most_recent_entries():
    turn = agent.Turn({"handoff_budget_chars": 2000}, [])
    turn._handoff_entries = ["条目%04d " % i + "x" * 60 for i in range(300)]
    turn._handoff_context = []
    turn._segments = 3
    msg = turn._build_handoff()
    body = msg["content"]
    eq(msg["role"], "user")
    ok(body.startswith(agent.HANDOFF_MARK))
    ok(len(body) <= 2000, f"账本不得超出上限：{len(body)}")
    contains(body, "更早的")
    contains(body, "第 3 次整理")
    contains(body, "条目0299", "最新的一条必须保留")
    ok("条目0000 " not in body, "最早的条目被省略")
    # 对话背景与操作记录各自限额：操作记录再多也挤不掉对话背景
    turn._handoff_context = ["用户: " + "问题" * 100 for _ in range(50)]
    turn._handoff_context.append("用户: 最新的一条对话")
    body = turn._build_handoff()["content"]
    contains(body, "对话背景：")
    contains(body, "用户: 最新的一条对话")
    contains(body, "条对话已省略")
    contains(body, "操作记录（调用 → 结果摘要）：")
    contains(body, "条目0299")
    ok(len(body) <= 2000, f"两段合计不得超出上限：{len(body)}")


def test_handoff_capacity_scales_with_context_budget():
    turn = agent.Turn({"handoff_budget_chars": 12000, "context_budget_chars": 120000}, {})
    eq(turn._handoff_capacity(), 12000, "真实预算下取配置上限")
    turn = agent.Turn({"handoff_budget_chars": 12000, "context_budget_chars": 3200}, {})
    eq(turn._handoff_capacity(), 640, "小预算下按五分之一取，给最近消息留空间")
    turn = agent.Turn({"handoff_budget_chars": 12000, "context_budget_chars": 2000}, {})
    eq(turn._handoff_capacity(), 600, "下限 600 字")


def test_ledger_entries_summarize_calls_and_skip_system_hints():
    dropped = [
        {"role": "user", "content": "旧问题\n换行  缩进"},
        {"role": "assistant", "content": "",
         "tool_calls": [{"id": "c1", "type": "function",
                        "function": {"name": "list_designs",
                                     "arguments": "{\"cell\": \"a\", \"x\": 1}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "{\"ok\": true, \"designs\": [1, 2, 3]}" * 30},
        {"role": "user", "content": agent.BUDGET_HINT_SOFT.format(remaining=3)},
        {"role": "user", "content": agent.STALL_HINT.format(steps=4)},
        {"role": "assistant", "content": "我先看看设计。"},
    ]
    pairs = agent._ledger_entries(dropped)
    eq(len(pairs), len(dropped), "与输入消息逐条对应")
    context = [e for c, _ in pairs for e in c]
    operations = [e for _, o in pairs for e in o]
    eq(context, ["用户: 旧问题 换行 缩进", "助手: 我先看看设计。"],
       "系统插入的提醒不是对话内容，不进账本")
    eq(len(operations), 1)
    contains(operations[0], "list_designs(")
    contains(operations[0], '"cell": "a"')
    contains(operations[0], "→ {\"ok\": true")
    ok(len(operations[0]) <= len("list_designs()") + 120 + 4 + 360 + 2, "参数与结果都要截断")


def test_budget_pins_current_messages_and_accounts_for_reasoning():
    old = [{"role": "user", "content": "old"}, {"role": "assistant", "content": "ok"}]
    req = [{"role": "user", "content": "current"}, {"role": "user", "content": "S11"}]
    thought = {"role": "assistant", "content": "", "reasoning_content": "r" * 10000}
    summary = {"role": "user", "content": "finalize"}
    for auto in (False, True):
        turn = agent.Turn({"context_budget_chars": 3000, "budget_auto_segment": auto}, [])
        eq(turn._context_size([thought]), 10024)
        out, size = turn._fit_context(old + req + [thought], lambda e: None)
        eq(out[-2:], req)
        ok(size <= 3000)
        turn._request_msgs = req
        out, size = turn._apply_context_budget_sized(old + req + [thought, summary])
        eq(out[-3:], req + [summary])
        ok(size <= 3000)


def test_context_restores_recent_turn_and_rolls_back_failed_handoff():
    old = [{"role": "user", "content": "x" * 5000},
           {"role": "assistant", "content": "old"}]
    recent = [{"role": "user", "content": "优化 S11"},
              {"role": "assistant", "content": "调整电感"},
              {"role": "user", "content": "继续"}]
    turn = agent.Turn({"context_budget_chars": 3000}, [])
    for failure in (RuntimeError("fail"), {"role": "user", "content": "h" * 4000}):
        with patch.object(turn, "_build_handoff", side_effect=[failure]):
            out, size = turn._fit_context(old + recent, lambda e: None)
        eq(out[-3:], recent)
        ok(size <= 3000)
        eq(turn._handoff_context, [])
        eq(turn._handoff_entries, [])
        eq(turn._segments, 1)


def test_oversized_request_stops_before_model_call():
    with patch.object(agent, "SYSTEM_PROMPT", "SYS"):
        calls = []
        _, events = _run({"context_budget_chars": 2000},
                         [{"role": "user", "content": "x" * 3000}],
                         lambda *a, **kw: calls.append(1), lambda *a, **kw: {})
    eq(calls, [])
    ok(any(e["type"] == "error" and "context_budget_chars" in e["message"] for e in events))


def test_tiny_budget_does_not_enter_handoff():
    """预算小到连账本的说明头都放不下时走旧压缩，不在续跑里空转。"""
    cfg = {"context_budget_chars": 350, "max_tool_steps": 3}
    requests = []

    def stream(cfg, messages, tools=None, **kw):
        requests.append([dict(m) for m in messages])
        if tools is None or len(requests) >= 3:
            return {"content": "完成。"}, None
        return {"tool_calls": [_call(f"c{len(requests)}", "get_workspace_info", {})]}, None

    with patch.object(agent, "SYSTEM_PROMPT", "SYS-PROMPT"):
        turn, events = _run(cfg, [], stream, lambda *a, **kw: {"ok": True})
    eq(turn.finished_reason, "complete")
    eq(turn._segments, 1)
    ok(not any(str(m.get("content") or "").startswith(agent.HANDOFF_MARK)
               for m in requests[-1]))


# ---------------------------------------------------------------------------
# 单轮运行时间上限（安全带）
# ---------------------------------------------------------------------------

def test_turn_time_limit_finalises_with_honest_reason():
    cfg = {"turn_time_limit_s": 0.05}
    requests = []
    now = 0.0

    def stream(cfg, messages, tools=None, **kw):
        nonlocal now
        requests.append(tools)
        now += 0.03
        if tools is None:
            return {"content": "时间到，收尾。"}, None
        return {"tool_calls": [_call(f"c{len(requests)}", "get_workspace_info",
                                    {"i": len(requests)})]}, None

    with patch.object(agent, "time", wraps=time) as clock:
        clock.perf_counter.side_effect = lambda: now
        turn, events = _run(cfg, [], stream, lambda *a, **kw: {"ok": True})
    eq(turn.finished_reason, "time_limit")
    eq(turn.steps_used, 2, "第 2 步后累计运行时间超过 0.05 秒，不再发起新的工具步")
    ok(any("运行时间已达到上限" in t for t in _notices(events)))
    eq(events[-1]["type"], "done")
    eq(events[-1]["message"], "时间到，收尾。")
    eq(requests[-1], None, "最后一次请求是不带工具的总结")


if __name__ == "__main__":
    sys.exit(run(globals(), "步数预算退居安全带：停滞检测与上下文交接"))
