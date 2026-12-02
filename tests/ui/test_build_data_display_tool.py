"""build_data_display 后端本地工具：注册形状 + 分发 + 规格透传（不碰 ADS）。

契约（唯一事实来源）：
``docs/specs/数据展示窗口生成接口契约.md`` §1 / §2 / §9 / §12。

本文件只验证"接成模型可调用的工具"这三处接线：

  * ``backend/tools.py``  —— TOOLS 里的 schema、LOCAL_TOOLS、TIMEOUTS；
  * ``backend/agent.py``  —— ``_run_local_tool`` 分发、``_build_data_display``
    的参数校验与规格拼装；
  * 渲染器调用 —— ``dds_runner.run_display`` 一律用替身，真渲染要 ADS，
    不在这里跑（真实子进程行为见 test_dds_runner.py）。

运行::

    python -X utf8 -m pytest tests/test_build_data_display_tool.py -q
    python -X utf8 tests/test_build_data_display_tool.py
"""

import json
import os
import re
import shutil
import sys
import tempfile
import threading

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from _harness import (PROJECT_ROOT, add_path, contains, eq, ok,  # noqa: E402
                      raises, run)

# backend 是扁平模块布局（backend/ 里的模块互相 import 时不带包名）。
add_path("backend")

import agent  # noqa: E402
import tools  # noqa: E402

TOOL_NAME = "build_data_display"
# 打包闸门同款正则（tests/test_packaging.py::test_no_hardcoded_machine_paths）：
# 发布包里不许出现盘符 + ADS 目录的字面量。
DRIVE_LITERAL = re.compile(r"[A-Za-z]:[\\/]+ADS\b")


# ---------------------------------------------------------------------------
# 替身与夹具
# ---------------------------------------------------------------------------
class _FakeRunner:
    """dds_runner 的替身：记下规格与取消信号，返回预置结果或抛预置异常。"""

    def __init__(self, result=None, error=None):
        self.specs = []
        self.cancel_events = []
        self.timeouts = []
        self.result = {"ok": True} if result is None else result
        self.error = error

    def run_display(self, spec, *, timeout_s=180.0, cancel_event=None):
        self.specs.append(spec)
        self.timeouts.append(timeout_s)
        self.cancel_events.append(cancel_event)
        if self.error is not None:
            raise self.error
        return self.result


def _install(fake):
    """把替身塞进加载缓存，返回恢复函数（每个用例都必须恢复，避免串味）。"""
    original = agent._DDS_RUNNER_MOD
    agent._DDS_RUNNER_MOD = fake

    def restore():
        agent._DDS_RUNNER_MOD = original

    return restore


def _turn(cancel_event=None):
    """裸 Turn 实例：``_build_data_display`` 只用到 ``self.cancel_event``。"""
    turn = object.__new__(agent.Turn)
    turn.cancel_event = cancel_event or threading.Event()
    return turn


def _make_dataset():
    """造一个临时 .ds 文件：返回 (目录, 文件绝对路径)，用完 rmtree 整个目录。"""
    directory = tempfile.mkdtemp(prefix="ads_dds_tool_")
    path = os.path.join(directory, "amp.ds")
    with open(path, "w", encoding="utf-8") as handle:
        handle.write("# fake dataset for build_data_display tests\n")
    return directory, path


def _valid_args(dataset_path):
    return {
        "dataset": dataset_path,
        "plots": [
            {"kind": "rect",
             "title": "增益",
             "expressions": ["dB(S(2,1))", "dB(S(1,1))"],
             "markers": [{"name": "m1", "type": "max"}]},
            {"kind": "smith", "expressions": ["S(1,1)"]},
        ],
        "skeleton": {"kind": "template", "template": "DDS_2x2",
                     "trim_extra_plots": True},
        "grid": {"rows": 1, "cols": 2},
        "page": "增益与匹配",
    }


def _schema():
    for item in tools.TOOLS:
        function = item.get("function") or {}
        if function.get("name") == TOOL_NAME:
            return function
    raise AssertionError(f"TOOLS 里没有注册 {TOOL_NAME}")


def _skeleton_kind_enum():
    return _schema()["parameters"]["properties"]["skeleton"][
        "properties"]["kind"]["enum"]


# ---------------------------------------------------------------------------
# tools.py —— schema / LOCAL_TOOLS 注册
# ---------------------------------------------------------------------------
def test_tool_schema_registered():
    schema = _schema()
    eq(schema["name"], TOOL_NAME)
    parameters = schema["parameters"]
    eq(parameters["type"], "object")
    eq(sorted(parameters["required"]), ["dataset", "plots"],
       "dataset 与 plots 是必需参数（契约 §12）")
    properties = parameters["properties"]
    eq(properties["dataset"]["type"], "string")

    plots = properties["plots"]
    eq(plots["type"], "array")
    eq(plots["minItems"], 1, "plots 至少 1 项")
    eq(plots["maxItems"], 8, "plots 最多 8 项")
    item = plots["items"]
    eq(item["type"], "object")
    eq(sorted(item["required"]), ["expressions", "kind"])
    eq(item["properties"]["kind"]["enum"],
       ["rect", "stacked", "smith", "polar", "list"],
       "图类型必须与 dds_display.PLOT_KINDS 一致")
    eq(item["properties"]["expressions"]["type"], "array")
    eq(item["properties"]["expressions"]["minItems"], 1)

    marker_props = item["properties"]["markers"]["items"]["properties"]
    eq(marker_props["type"]["enum"], ["max", "min", "peak", "valley", "normal"],
       "marker 类型按模型习惯用小写（渲染器会自己 upper）")
    ok("name" in marker_props, "marker 需要 name")
    ok("indep_value" in marker_props,
       "marker 放在哪个自变量值上要用 indep_value 暴露给模型")

    grid_props = properties["grid"]["properties"]
    eq(grid_props["rows"]["type"], "integer")
    eq(grid_props["cols"]["type"], "integer")
    contains(grid_props["cols"]["description"], "columns",
             "grid 列数的 columns 别名必须写进 description，否则模型不知道能这么写")
    eq(_skeleton_kind_enum(), ["blank", "template"])
    eq(properties["page"]["type"], "string")
    eq(properties["output"]["properties"]["name"]["type"], "string")


def test_tool_description_coaches_model():
    description = _schema()["description"]
    for needle, why in (
            ("read_traces", "①先拿真实变量名"),
            ("read_dataset", "①数据集/变量名来源"),
            ("dB(", "②rect/stacked 不吃复数、要用 dB() 等包裹"),
            ("smith", "②smith/polar 直接吃复数"),
            ("template", "③skeleton.kind=template 复刻 Insert Template 观感"),
            ("cols", "④grid 列数用 cols")):
        contains(description, needle, f"工具描述缺少要点 {why}")
    ok(DRIVE_LITERAL.search(description) is None,
       "工具描述里不许出现盘符 + ADS 目录字面量")


def test_local_tool_registration():
    ok(tools.is_local(TOOL_NAME), "build_data_display 必须是 LOCAL_TOOLS 成员")
    eq(tools.TIMEOUTS[TOOL_NAME], 300, "后端侧等待上限登记为 300 秒")
    error = raises(tools.AdsToolError,
                   lambda: tools.call({}, TOOL_NAME, {"dataset": "x"}))
    contains(str(error), "后端本地工具",
             "误派发到 ADS 端时必须明确拒绝，而不是报'未知工具'")


def test_schema_has_no_drive_letter_literal():
    payload = json.dumps(_schema(), ensure_ascii=False)
    ok(DRIVE_LITERAL.search(payload) is None,
       "schema 里不许出现盘符 + ADS 目录字面量（打包闸门）")
    ok("C:/" not in payload and "C:\\" not in payload,
       "schema 里不该出现任何 Windows 盘符路径")


# ---------------------------------------------------------------------------
# agent.py —— 渲染器加载
# ---------------------------------------------------------------------------
def test_runner_module_loaded_from_addon():
    module = agent._load_dds_runner()
    ok(callable(getattr(module, "run_display", None)),
       "加载出来的模块必须有 run_display")
    expected = os.path.join(PROJECT_ROOT, "addon", "ads_agent", "dds_runner.py")
    eq(os.path.normcase(os.path.abspath(module.__file__)),
       os.path.normcase(expected))
    ok(agent._load_dds_runner() is module, "加载结果要缓存，只读一次文件")


# ---------------------------------------------------------------------------
# agent.py —— 规格拼装 / 结果透传
# ---------------------------------------------------------------------------
def test_spec_passed_through_and_result_returned():
    directory, dataset = _make_dataset()
    fake = _FakeRunner(result={"ok": True,
                               "dds_path": os.path.join(directory, "amp.dds"),
                               "plots": 2})
    restore = _install(fake)
    try:
        turn = _turn()
        args = _valid_args(dataset)
        result = turn._build_data_display(args)
    finally:
        restore()
        shutil.rmtree(directory, ignore_errors=True)

    eq(result, fake.result, "run_display 的结果要原样返回给模型")
    eq(len(fake.specs), 1)
    spec = fake.specs[0]
    eq(spec["version"], 1, "规格版本固定 1")
    eq(spec["dataset"], dataset)
    eq(len(spec["plots"]), 2)
    eq(spec["plots"][0]["expressions"], ["dB(S(2,1))", "dB(S(1,1))"])
    eq(spec["skeleton"], {"kind": "template", "template": "DDS_2x2",
                          "trim_extra_plots": True},
       "skeleton 原样透传")
    eq(spec["grid"], {"rows": 1, "cols": 2}, "grid 原样透传（不再改写字段名）")
    eq(spec["page"], "增益与匹配")
    ok(fake.cancel_events[0] is turn.cancel_event,
       "必须把本轮的 cancel_event 传下去，用户才能停掉慢渲染")
    eq(args["plots"][0]["markers"][0], {"name": "m1", "type": "max"},
       "不许改模型传进来的原始 args")


def test_version_cannot_be_overridden():
    directory, dataset = _make_dataset()
    fake = _FakeRunner()
    restore = _install(fake)
    try:
        turn = _turn()
        args = _valid_args(dataset)
        args["version"] = 7
        turn._build_data_display(args)
    finally:
        restore()
        shutil.rmtree(directory, ignore_errors=True)
    eq(fake.specs[0]["version"], 1, "模型多塞 version 也不能改规格版本")


def test_indep_value_maps_to_at():
    directory, dataset = _make_dataset()
    fake = _FakeRunner()
    restore = _install(fake)
    try:
        turn = _turn()
        turn._build_data_display({
            "dataset": dataset,
            "plots": [{
                "kind": "rect",
                "expressions": ["Vout"],
                "markers": [
                    {"name": "m1", "type": "normal", "indep_value": "2.4GHz"},
                    {"name": "m2", "type": "max"},
                    {"name": "m3", "type": "normal", "at": "1GHz",
                     "indep_value": "9GHz"},
                ],
            }],
        })
    finally:
        restore()
        shutil.rmtree(directory, ignore_errors=True)

    markers = fake.specs[0]["plots"][0]["markers"]
    eq(markers[0], {"name": "m1", "type": "normal", "at": "2.4GHz"},
       "indep_value 要映射成规格里的 at")
    eq(markers[1], {"name": "m2", "type": "max"},
       "没有 indep_value 的 marker 原样透传")
    eq(markers[2], {"name": "m3", "type": "normal", "at": "1GHz"},
       "同时给了 at 与 indep_value 时以 at 为准（normalize_spec 只认 at）")


def test_string_expressions_accepted():
    directory, dataset = _make_dataset()
    fake = _FakeRunner()
    restore = _install(fake)
    try:
        turn = _turn()
        turn._build_data_display({"dataset": dataset, "plots": [
            {"kind": "rect", "expressions": "Vout"}]})
    finally:
        restore()
        shutil.rmtree(directory, ignore_errors=True)
    eq(fake.specs[0]["plots"][0]["expressions"], "Vout",
       "单条表达式写成字符串也算数（渲染器负责规整成列表）")


def test_ok_false_result_returned_verbatim():
    directory, dataset = _make_dataset()
    failure = {"ok": False, "reason": "未找到 ADS 安装，无法生成数据展示"}
    fake = _FakeRunner(result=failure)
    restore = _install(fake)
    try:
        turn = _turn()
        result = turn._build_data_display(_valid_args(dataset))
    finally:
        restore()
        shutil.rmtree(directory, ignore_errors=True)
    eq(result, failure, "渲染器的失败结果原样返回，不要包装成 error")
    ok("error" not in result)


def test_runner_exception_becomes_error():
    directory, dataset = _make_dataset()
    fake = _FakeRunner(error=RuntimeError("ADS 未安装"))
    restore = _install(fake)
    try:
        turn = _turn()
        result = turn._build_data_display(_valid_args(dataset))
    finally:
        restore()
        shutil.rmtree(directory, ignore_errors=True)
    ok("error" in result)
    contains(result["error"], "生成数据展示失败")
    contains(result["error"], "RuntimeError: ADS 未安装")


def test_non_dict_result_becomes_error():
    directory, dataset = _make_dataset()
    fake = _FakeRunner(result=["不是 dict"])
    restore = _install(fake)
    try:
        turn = _turn()
        result = turn._build_data_display(_valid_args(dataset))
    finally:
        restore()
        shutil.rmtree(directory, ignore_errors=True)
    ok("error" in result)
    contains(result["error"], "意外的结果类型")


# ---------------------------------------------------------------------------
# agent.py —— 参数校验（不合格时不许白跑子进程）
# ---------------------------------------------------------------------------
def test_invalid_dataset_rejected_without_render():
    directory, dataset = _make_dataset()
    fake = _FakeRunner()
    restore = _install(fake)
    try:
        turn = _turn()
        cases = (
            ({}, "需要 dataset"),
            ({"dataset": "   "}, "需要 dataset"),
            ({"dataset": "sim/amp.ds", "plots": [{"kind": "rect",
                                                 "expressions": ["Vout"]}]},
             "必须是绝对路径"),
            ({"dataset": os.path.join(directory, "nope.ds"),
              "plots": [{"kind": "rect", "expressions": ["Vout"]}]},
             "dataset 不存在"),
            ({"dataset": directory, "plots": [{"kind": "rect",
                                               "expressions": ["Vout"]}]},
             "dataset 不存在"),
        )
        for args, needle in cases:
            result = turn._build_data_display(args)
            ok("error" in result, f"{args.get('dataset')!r} 应被拒绝")
            contains(result["error"], needle)
    finally:
        restore()
        shutil.rmtree(directory, ignore_errors=True)
    eq(fake.specs, [], "参数不合格时一次渲染都不许起")


def test_invalid_plots_rejected_without_render():
    directory, dataset = _make_dataset()
    fake = _FakeRunner()
    restore = _install(fake)
    try:
        turn = _turn()
        cases = (
            ({"dataset": dataset}, "至少要有一个图"),
            ({"dataset": dataset, "plots": []}, "至少要有一个图"),
            ({"dataset": dataset, "plots": "不是数组"}, "至少要有一个图"),
            ({"dataset": dataset,
              "plots": [{"kind": "rect", "expressions": ["Vout"]}] * 9},
             "最多 8 个图"),
            ({"dataset": dataset, "plots": ["不是对象"]}, "plots[0] 必须是对象"),
            ({"dataset": dataset, "plots": [{"kind": "rect"}]},
             "expressions 至少要有一条表达式"),
            ({"dataset": dataset,
              "plots": [{"kind": "rect", "expressions": [" ", "Vout"]}]},
             "存在空表达式"),
        )
        for args, needle in cases:
            result = turn._build_data_display(args)
            ok("error" in result, f"{needle} 的入参应被拒绝")
            contains(result["error"], needle)
    finally:
        restore()
        shutil.rmtree(directory, ignore_errors=True)
    eq(fake.specs, [], "参数不合格时一次渲染都不许起")


# ---------------------------------------------------------------------------
# agent.py —— 本地工具分发
# ---------------------------------------------------------------------------
def test_run_local_tool_dispatches_build_data_display():
    directory, dataset = _make_dataset()
    fake = _FakeRunner(result={"ok": True, "dds_path": "amp.dds"})
    restore = _install(fake)
    try:
        turn = _turn()
        result = turn._run_local_tool(TOOL_NAME, _valid_args(dataset),
                                      lambda event: None)
    finally:
        restore()
        shutil.rmtree(directory, ignore_errors=True)
    eq(result, {"ok": True, "dds_path": "amp.dds"})
    eq(len(fake.specs), 1)


def test_unknown_local_tool_still_rejected():
    turn = _turn()
    result = turn._run_local_tool("no_such_local_tool", {}, lambda event: None)
    contains(result["error"], "未知的本地工具")


if __name__ == "__main__":
    sys.exit(run(globals(), "build_data_display 工具测试"))
