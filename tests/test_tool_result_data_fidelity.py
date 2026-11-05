"""工具结果摘要的「数据保真」：读数类工具必须真的带出数字。

背景（2026-11-05）：`read_traces` / `read_dataset` 的返回体里，模型下结论所需
的数值全在 `traces` / `expressions` 两个 dict 里，而通用摘要规则把整个 dict
替换成一行 "（dict，共 N 项，已省略；需要时明确指定重新读取）"。模型因此一个
数字都没拿到，只好改用 run_python 自己读 .ds —— 那一步把数据集写坏，整轮断在
"工具调了、数据没有"。生产路径 `_fetch_dataset_traces` 传 `max_points=0`，拿到
的是完整 201 点曲线，所以压缩层必须自己抽稀，且统计量必须基于完整数组。

本文件守住三条契约：
1. 统计量逐值精确（y_min / y_max / y_mean 与完整数组的真值差 < 1e-12）；
2. 点列有界（≤96）且显式标 `sampled: true`，极值点不会在抽稀中丢；
3. `error` / `hint` 原样透传，其它工具行为不变（大数组照旧折叠成提示）。
"""

import json
import math
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))
sys.path.insert(0, ROOT)

from _harness import contains, eq, not_contains, ok, run  # noqa: E402
import agent  # noqa: E402


# ---------------------------------------------------------------------------
# 构造一批"真实形状"的读数结果（形状取自 addon/ads_agent/ads_ops.py）
# ---------------------------------------------------------------------------
def _curve(n=201, start=80e6, step=0.5e6, base=-2.352, amp=0.01):
    """80–180 MHz、0.5 MHz 步进的 201 点 S 参数曲线（带一个凹陷极值）。"""
    xs = [start + i * step for i in range(n)]
    ys = [base + amp * math.sin(i / 7.0) for i in range(n)]
    ys[37] = -9.9          # 一个明显低于底噪的极值点，用来验"抽稀不丢极值"
    ys[140] = 1.25         # 一个明显高于底噪的极值点
    return xs, ys


def _trace_payload():
    xs, ys = _curve()
    return {
        "path": r"E:\sim\DAB_CHAIN_MURATA.ds",
        "variables": ["SP1.SP"],
        "traces": {
            "dB(S(1,1))": {
                "source": "SP1.SP", "expr": "dB(S(1,1))",
                "x_name": "freq", "y_name": "S[1,1]",
                "x_unit": "Hz", "y_unit": "dB",
                "x": xs, "y": ys,
                "n_points": len(xs), "columns": ["freq", "S[1,1]"],
                "truncated": False,
            }
        },
    }


def _dataset_payload():
    return {
        "path": r"E:\sim\DAB_CHAIN_MURATA.ds",
        "variables": ["SP1.SP"],
        "expressions": {
            "SP1.SP.S[1,1]": {
                "block": "SP1.SP", "column": "S[1,1]",
                "columns": ["freq", "S[1,1]", "S[2,1]"],
                "stats": {"S[1,1]": {"min": -9.9, "max": 1.25,
                                     "first": -2.352, "last": -2.348}},
                "n_rows": 201,
                "sample_rows": [{"freq": 80e6, "S[1,1]": -2.352},
                                {"freq": 80.5e6, "S[1,1]": -2.337}],
                "csv_path": r"E:\sim\DAB_CHAIN_MURATA.csv",
            },
            "NOPE.X": {
                "error": "数据集中不存在变量 NOPE.X；可用: ['SP1.SP']",
                "hint": "请先用 list_datasets 查看可用变量名",
            },
        },
    }


# ---------------------------------------------------------------------------
# read_traces
# ---------------------------------------------------------------------------
def test_read_traces_summary_carries_numbers():
    out = agent._summarize_tool_result("read_traces", _trace_payload())
    tr = out.get("traces")
    ok(isinstance(tr, dict), "traces 必须保留结构化数值，不能折叠成一行提示")
    contains(json.dumps(tr, ensure_ascii=False), "y_min", "摘要必须带出数值统计")

    one = tr.get("dB(S(1,1))")
    ok(isinstance(one, dict), "每条表达式都要有自己的摘要")
    eq(one.get("expr"), "dB(S(1,1))", "表达式名要保留，模型才知道这是哪条曲线")
    eq(one.get("x_name"), "freq", "x 轴名要保留")
    eq(one.get("y_name"), "S[1,1]", "y 轴名要保留")
    eq(one.get("y_unit"), "dB", "单位要保留，否则 dB 与线性值会混")
    eq(one.get("n_points"), 201, "完整点数要保留（抽稀后靠它说明真实规模）")
    eq(one.get("x_range"), [80e6, 180e6], "x 范围应是首末两点")


def test_read_traces_statistics_match_the_full_array():
    xs, ys = _curve()
    out = agent._summarize_tool_result("read_traces", _trace_payload())
    one = out["traces"]["dB(S(1,1))"]
    for field, truth in (("y_min", min(ys)),
                         ("y_max", max(ys)),
                         ("y_mean", math.fsum(ys) / len(ys))):
        ok(one.get(field) is not None, f"{field} 必须在摘要里")
        ok(abs(one[field] - truth) < 1e-12,
           f"{field} 与完整数组真值不符：摘要 {one[field]!r} vs 真值 {truth!r}")
    eq(one.get("y_min_x"), xs[ys.index(min(ys))], "最小值所在频点要能定位")
    eq(one.get("y_max_x"), xs[ys.index(max(ys))], "最大值所在频点要能定位")


def test_read_traces_points_are_bounded_and_marked_sampled():
    xs, ys = _curve()
    out = agent._summarize_tool_result("read_traces", _trace_payload())
    one = out["traces"]["dB(S(1,1))"]
    ok(len(one["x"]) <= agent._TRACE_SAMPLE_CAP,
       f"点列必须抽稀到 {agent._TRACE_SAMPLE_CAP} 点以内，实际 {len(one['x'])}")
    eq(one.get("sampled"), True, "抽样点必须显式标 sampled=True，不能让模型误以为这就是全部")
    eq(one.get("sample_points"), len(one["x"]), "sample_points 要与实际点数一致")
    ok(len(one["x"]) < len(xs), "201 点长曲线必须被抽稀")
    # 抽稀只影响粒度，不能丢极值
    ok(abs(min(one["y"]) - min(ys)) < 1e-12, "抽样点里必须保留 y 最小值")
    ok(abs(max(one["y"]) - max(ys)) < 1e-12, "抽样点里必须保留 y 最大值")
    eq(one["x"][0], xs[0], "首点必须保留")
    eq(one["x"][-1], xs[-1], "末点必须保留")
    eq(len(one["x"]), len(one["y"]), "x / y 点数必须一一对应")


def test_read_traces_short_curve_is_not_thinned():
    out = agent._summarize_tool_result("read_traces", {
        "traces": {"S(1,1)": {"x": [1.0, 2.0, 3.0], "y": [0.1, 0.3, 0.2],
                              "n_points": 3}}})
    one = out["traces"]["S(1,1)"]
    eq(one["x"], [1.0, 2.0, 3.0], "点数本来就少，不应抽稀")
    ok("sampled" not in one, "没有抽稀就不要标 sampled")
    eq(one["y_max"], 0.3, "短曲线同样要算统计量")


def test_read_traces_error_entry_is_passed_through():
    out = agent._summarize_tool_result("read_traces", {
        "traces": {"S(9,9)": {"error": "数据块 SP1.SP 里没有 S[9,9]"}}})
    one = out["traces"]["S(9,9)"]
    contains(str(one.get("error")), "没有 S[9,9]",
             "读失败的原因必须原样到达模型，不能被省略掉")


def test_read_traces_summary_is_json_serialisable():
    out = agent._summarize_tool_result("read_traces", _trace_payload())
    text = json.dumps(out, ensure_ascii=False, default=str)
    ok(len(text) > 100, "摘要里必须真的有点列数据")
    ok(len(text) < 60000, f"单条曲线摘要不能失控，实际 {len(text)} 字符")


# ---------------------------------------------------------------------------
# read_dataset
# ---------------------------------------------------------------------------
def test_read_dataset_summary_keeps_stats_and_sample_rows():
    out = agent._summarize_tool_result("read_dataset", _dataset_payload())
    ex = out.get("expressions")
    ok(isinstance(ex, dict), "expressions 必须保留结构化数值，不能折叠成一行提示")
    one = ex.get("SP1.SP.S[1,1]")
    ok(isinstance(one, dict), "每个表达式都要有自己的摘要")
    eq(one.get("block"), "SP1.SP", "数据块名要保留")
    eq(one.get("column"), "S[1,1]", "列名要保留")
    eq(one.get("columns"), ["freq", "S[1,1]", "S[2,1]"], "可用列要保留")
    eq(one.get("n_rows"), 201, "行数要保留")
    eq(one.get("stats"), {"S[1,1]": {"min": -9.9, "max": 1.25,
                                     "first": -2.352, "last": -2.348}},
       "stats 四元组必须逐值保留")
    eq(len(one.get("sample_rows") or []), 2, "样例行必须保留")
    contains(str(one.get("csv_path")), ".csv", "csv 产物路径要保留")


def test_read_dataset_error_and_hint_are_verbatim():
    out = agent._summarize_tool_result("read_dataset", _dataset_payload())
    bad = out["expressions"]["NOPE.X"]
    contains(str(bad.get("error")), "不存在变量 NOPE.X",
             "error 必须原样保留，读不到的原因不能让模型猜")
    contains(str(bad.get("hint")), "list_datasets", "hint 必须原样保留")


# ---------------------------------------------------------------------------
# 纯函数 / 不误伤
# ---------------------------------------------------------------------------
def test_compression_does_not_mutate_input():
    payload = _trace_payload()
    before = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    agent._summarize_tool_result("read_traces", payload)
    after = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    eq(after, before, "_summarize_tool_result 是纯函数，不能改动工具返回体本身")

    ds = _dataset_payload()
    ds_before = json.dumps(ds, ensure_ascii=False, sort_keys=True, default=str)
    agent._summarize_tool_result("read_dataset", ds)
    eq(json.dumps(ds, ensure_ascii=False, sort_keys=True, default=str), ds_before,
       "_compress_dataset_result 不能改动入参")


def test_non_reading_tools_still_fold_big_arrays():
    out = agent._summarize_tool_result("run_simulation", {
        "ok": True, "status": "done",
        "payload": {"rows": list(range(500))},
        "blocks": [{"i": i} for i in range(300)],
    })
    eq(out.get("status"), "done", "普通字段照旧透传")
    ok(isinstance(out.get("payload"), str), "非读数类字典仍应折叠成提示，避免上下文被撑爆")
    contains(out["payload"], "已省略", "折叠提示要说明省略了多少项")
    ok(isinstance(out.get("blocks"), str), "非读数类列表仍应折叠")


def test_unknown_shapes_fall_back_to_placeholder():
    # traces 不是 dict（例如工具出错时返回了字符串）→ 走原有兜底，不猜结构
    out = agent._summarize_tool_result("read_traces", {"traces": "boom"})
    eq(out["traces"], "boom", "字符串照旧按字符串处理")
    out = agent._summarize_tool_result("read_dataset", {"expressions": ["a", "b"]})
    ok(isinstance(out["expressions"], str), "形状不认识时退回提示，不能编造字段")
    not_contains(out["expressions"], "stats", "兜底文本里不能冒出假字段")


if __name__ == "__main__":
    raise SystemExit(run(globals(), "工具结果摘要的数据保真"))
