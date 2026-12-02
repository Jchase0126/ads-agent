"""run_optimization 工具接线：schema / 注册 / config 段 / handler 校验（不碰 ADS）。

契约（唯一事实来源）：
``docs/specs/优化回路接口契约.md`` §1.2 / §1.3 / §1.5 / §1.6 / §3 / §5。

本文件只验证 Agent D（tools-wiring）负责的四类接线，全部离线：

  * ``backend/tools.py``  —— TOOLS 里的 schema 键完整性、LOCAL_TOOLS /
    TIMEOUTS 注册、SIMULATION_CALL_RULES 追加条；
  * ``backend/config.py`` —— optimization_cfg() 默认值与非法值回落；
  * ``backend/tools.py``  —— run_optimization_handler 的参数校验拒绝路径
    （不触 ADS、不开作业）与替身编排器的成功/取消/异常/等待超时路径。

backend/opt_orchestrator.py 由队友 A 并行开发，这里全程用 sys.modules
注入的替身模块 + tools._new_optimization_job 缝隙替身，不依赖 A 完成。

运行::

    python -X utf8 -m unittest tests.test_opt_tool_schema -v
    python -X utf8 tests/test_opt_tool_schema.py
"""

import configparser
import os
import sys
import tempfile
import threading
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from _harness import PROJECT_ROOT, add_path  # noqa: E402  （隔离 + 路径）

# backend 是扁平模块布局（backend/ 里的模块互相 import 时不带包名）。
add_path("backend")

import tools  # noqa: E402

TOOL_NAME = "run_optimization"


# ---------------------------------------------------------------------------
# 替身：优化作业与编排器（契约 §1.2 / §1.3 的最小形状）
# ---------------------------------------------------------------------------
class _FakeJob:
    """OptimizationJob 替身：只带 handler 摘要会用到的字段。"""

    def __init__(self, spec):
        self.spec = spec
        self.spec_sha256 = "f" * 64
        self.job_id = "opt_test123456"
        self.state = "running"
        self.partial = False
        self.stop_reason = None
        self.progress = {"sims_done": 0, "sims_requested": spec["budget"]["max_sims"],
                         "best_objective": None, "best_point_id": None,
                         "batches": 0}
        self.points = []


def _install_orchestrator(behavior):
    """向 sys.modules 注入 opt_orchestrator 替身，返回 (模块, 记录器)。

    behavior(job, run_cfg, cancel_event)：在替身线程里执行的动作。
    """
    calls = {"jobs": [], "run_cfgs": [], "cancel_events": []}
    fake = type(sys)("opt_orchestrator")

    def run_opt_job(job, run_cfg, cancel_event):
        calls["jobs"].append(job)
        calls["run_cfgs"].append(run_cfg)
        calls["cancel_events"].append(cancel_event)
        behavior(job, run_cfg, cancel_event)

    fake.run_opt_job = run_opt_job
    return mock.patch.dict(sys.modules, {"opt_orchestrator": fake}), calls


def _base_args(**over):
    """一份合法的最小参数（其余用例在它基础上改坏单项）。"""
    args = {
        "workspace": "D:/wrk/demo_wrk",
        "library": "user_lib",
        "cell": "LNA_v3",
        "parameter_space": {"Rbias": {"min": 50, "max": 500, "unit": "Ohm"}},
        "objectives": [{"expr": "dB(S(2,1))", "direction": "minimize"}],
    }
    args.update(over)
    return args


# ---------------------------------------------------------------------------
# 1) schema 键完整性（契约 §1.5）
# ---------------------------------------------------------------------------
class TestToolSchema(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.entries = [t for t in tools.TOOLS
                       if t.get("function", {}).get("name") == TOOL_NAME]
        cls.entry = cls.entries[0]

    def test_entry_unique(self):
        self.assertEqual(len(self.entries), 1, "run_optimization 条目必须恰好一条")

    def test_shell_shape(self):
        fn = self.entry["function"]
        self.assertEqual(self.entry.get("type"), "function")
        self.assertEqual(fn["name"], TOOL_NAME)
        self.assertIsInstance(fn["description"], str)
        # description = 契约 §1.5 原文 + 既有惯例句 + 结论纪律规则
        self.assertIn("提交结构化设计优化作业", fn["description"])
        self.assertIn("不得再用 set_design_variables+run_simulation 手工", fn["description"])
        self.assertIn("get_workspace_info", fn["description"])
        self.assertIn(tools.SIMULATION_CALL_RULES["optimization"], fn["description"])

    def test_parameters_keys(self):
        params = self.entry["function"]["parameters"]
        self.assertEqual(params["type"], "object")
        # 2026-11-29 地基修复：新增 snap_standard_values / snap_series（A3）
        self.assertEqual(set(params["properties"]), {
            "workspace", "library", "cell", "view", "parameter_space",
            "objectives", "constraints", "method", "budget", "seed",
            "snap_standard_values", "snap_series"})
        self.assertEqual(set(params["required"]),
                         {"workspace", "library", "cell",
                          "parameter_space", "objectives"})

    def test_metric_hint_keys_declared_and_in_sync(self):
        """A1：objectives/constraints 条目必须向模型声明全部指标提示键，且
        三处清单（schema / optimization_job / opt_orchestrator）不得漂移。"""
        import optimization_job
        import opt_orchestrator
        import design_metrics
        props = self.entry["function"]["parameters"]["properties"]
        for name, base in (("objectives", {"expr", "direction", "weight"}),
                           ("constraints", {"expr", "op", "value"})):
            declared = set(props[name]["items"]["properties"])
            self.assertEqual(declared, base | set(optimization_job.METRIC_HINT_KEYS),
                             f"{name} 条目的 schema 键与 METRIC_HINT_KEYS 不一致")
        self.assertIs(opt_orchestrator._METRIC_HINT_KEYS,
                      optimization_job.METRIC_HINT_KEYS,
                      "编排器的 _METRIC_HINT_KEYS 必须是 optimization_job 的别名")
        self.assertEqual(tuple(props["objectives"]["items"]["properties"]["kind"]["enum"]),
                         tuple(design_metrics.KINDS),
                         "schema 的 kind 枚举必须镜像 design_metrics.KINDS")
        self.assertEqual(optimization_job.METRIC_KINDS, tuple(design_metrics.KINDS))
        self.assertEqual(tuple(props["snap_series"]["enum"]),
                         optimization_job.SNAP_SERIES)

    def test_snap_and_seed_schema(self):
        """A3/A4：吸附开关与系列、seed 缺省语义都要向模型说清。"""
        props = self.entry["function"]["parameters"]["properties"]
        self.assertIn("boolean", props["snap_standard_values"]["type"])
        self.assertIn("默认 false", props["snap_standard_values"]["description"])
        self.assertEqual(props["snap_series"]["enum"], ["E12", "E24"])
        self.assertIn("E12", props["snap_series"]["description"])
        self.assertIn("E24", props["snap_series"]["description"])
        self.assertEqual(props["seed"]["type"], "integer")
        self.assertIn("随机种子", props["seed"]["description"])
        band = props["objectives"]["items"]["properties"]["band"]
        self.assertIn("start_hz", band["description"])
        self.assertIn("unit", band["description"])

    def test_parameter_space_dim(self):
        dim = self.entry["function"]["parameters"]["properties"][
            "parameter_space"]["additionalProperties"]
        self.assertEqual(dim["type"], "object")
        self.assertEqual(set(dim["required"]), {"min", "max"})
        for key in ("min", "max"):
            self.assertIn("number", dim["properties"][key]["type"])
        self.assertIn("boolean", dim["properties"]["log"]["type"])
        self.assertEqual(dim["properties"]["unit"]["type"], ["string", "null"])

    def test_objectives_constraints_items(self):
        props = self.entry["function"]["parameters"]["properties"]
        obj = props["objectives"]["items"]
        self.assertEqual(set(obj["required"]), {"expr", "direction"})
        self.assertEqual(obj["properties"]["direction"]["enum"],
                         ["minimize", "maximize"])
        cons = props["constraints"]["items"]
        self.assertEqual(set(cons["required"]), {"expr", "op", "value"})
        self.assertEqual(cons["properties"]["value"]["type"], "number")

    def test_method_budget_seed(self):
        props = self.entry["function"]["parameters"]["properties"]
        self.assertEqual(props["method"]["enum"], ["sweep", "random", "bayes"])
        budget = props["budget"]["properties"]
        self.assertEqual(budget["max_sims"]["minimum"], 2)
        self.assertEqual(budget["max_sims"]["type"], "integer")
        self.assertEqual(budget["wall_clock_s"]["maximum"], 14400)
        self.assertEqual(props["seed"]["type"], "integer")


# ---------------------------------------------------------------------------
# 2) 注册：LOCAL_TOOLS / TIMEOUTS / call 拒绝派发（契约 §1.5）
# ---------------------------------------------------------------------------
class TestRegistration(unittest.TestCase):

    def test_local_tools_contains(self):
        self.assertIn(TOOL_NAME, tools.LOCAL_TOOLS)
        self.assertTrue(tools.is_local(TOOL_NAME))

    def test_timeouts_entry(self):
        self.assertEqual(tools.TIMEOUTS[TOOL_NAME], 15000)
        self.assertEqual(tools.timeout_for({}, TOOL_NAME), 15000)

    def test_call_never_dispatches_to_ads(self):
        # call() 对本地工具一律 raise（既有行为）：保证模型侧绝无可能把
        # run_optimization 派发到 ADS —— 这是"不触真实 ADS"的第一道闸。
        with self.assertRaises(tools.AdsToolError):
            tools.call({}, TOOL_NAME, {})


# ---------------------------------------------------------------------------
# 3) config：optimization_cfg() 默认值与非法值回落（契约 §1.6）
# ---------------------------------------------------------------------------
class TestOptimizationCfg(unittest.TestCase):

    DEFAULTS = {"max_sims": 40, "batch_k": 4, "wall_clock_s": 3600,
                "stale_batches": 3, "enable_bayes": True}

    def setUp(self):
        # ads_auth.config_path() 每次调用都读 ADS_AGENT_CONFIG → 指向临时 ini。
        self._old_env = os.environ.get("ADS_AGENT_CONFIG")
        fd, self.path = tempfile.mkstemp(suffix=".ini", prefix="opt_cfg_test ")
        os.close(fd)
        os.environ["ADS_AGENT_CONFIG"] = self.path

    def tearDown(self):
        if self._old_env is None:
            os.environ.pop("ADS_AGENT_CONFIG", None)
        else:
            os.environ["ADS_AGENT_CONFIG"] = self._old_env
        try:
            os.remove(self.path)
        except OSError:
            pass

    def _write(self, body):
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write(body)

    def test_missing_file_and_section_give_defaults(self):
        for cfg in (self._guarded(), None):  # 文件不存在 / 文件存在但无段
            if cfg is None:
                self._write("[ads]\npath = D:/ADS\n")
                cfg = self._guarded()
            for key, want in self.DEFAULTS.items():
                self.assertEqual(cfg[key], want, key)
            self.assertEqual(cfg["warnings"], [])

    def _guarded(self):
        # 防御：万一 ADS_AGENT_CONFIG 没生效，读到真实用户配置会污染断言 ——
        # 这里直接断言 env 已就位。
        self.assertEqual(os.environ.get("ADS_AGENT_CONFIG"), self.path)
        import config
        return config.optimization_cfg()

    def test_valid_values_pass_through(self):
        self._write("[optimization]\n"
                    "max_sims = 25\nbatch_k = 6\nwall_clock_s = 7200\n"
                    "stale_batches = 5\nenable_bayes = false\n")
        cfg = self._guarded()
        self.assertEqual(cfg["max_sims"], 25)
        self.assertEqual(cfg["batch_k"], 6)
        self.assertEqual(cfg["wall_clock_s"], 7200)
        self.assertEqual(cfg["stale_batches"], 5)
        self.assertFalse(cfg["enable_bayes"])
        self.assertEqual(cfg["warnings"], [])

    def test_invalid_values_fall_back_with_warnings(self):
        self._write("[optimization]\n"
                    "max_sims = abc\nbatch_k = 99\nwall_clock_s = 99999\n"
                    "stale_batches = 0\nenable_bayes = maybe\n")
        cfg = self._guarded()
        for key, want in self.DEFAULTS.items():
            self.assertEqual(cfg[key], want, f"{key} 应回落默认")
        self.assertEqual(len(cfg["warnings"]), 5)
        joined = "\n".join(cfg["warnings"])
        for key in ("max_sims", "batch_k", "wall_clock_s", "stale_batches",
                    "enable_bayes"):
            self.assertIn(key, joined)

    def test_partial_section_keeps_other_defaults(self):
        self._write("[optimization]\nmax_sims = 10\n")
        cfg = self._guarded()
        self.assertEqual(cfg["max_sims"], 10)
        self.assertEqual(cfg["batch_k"], 4)
        self.assertEqual(cfg["warnings"], [])

    def test_wall_clock_hard_cap(self):
        self._write("[optimization]\nwall_clock_s = 14400\n")
        self.assertEqual(self._guarded()["wall_clock_s"], 14400)
        self._write("[optimization]\nwall_clock_s = 14400.5\n")
        cfg = self._guarded()
        self.assertEqual(cfg["wall_clock_s"], 3600)
        self.assertEqual(len(cfg["warnings"]), 1)

    def test_example_ini_section_parses_clean(self):
        # config.example.ini 是给用户抄的模板：必须能被 optimization_cfg()
        # 原样读出一组合法值、零告警（否则示例本身就是坏的）。
        import config
        os.environ["ADS_AGENT_CONFIG"] = os.path.join(
            PROJECT_ROOT, "config.example.ini")
        try:
            cfg = config.optimization_cfg()
        finally:
            os.environ["ADS_AGENT_CONFIG"] = self.path
        for key, want in self.DEFAULTS.items():
            self.assertEqual(cfg[key], want, f"示例 ini 的 {key} 应等于默认值")
        # 2026-11-29 地基修复 A3：示例里的吸附开关/系列也必须能原样读出
        self.assertIs(cfg["snap_standard_values"], False)
        self.assertEqual(cfg["snap_series"], "E12")
        self.assertEqual(cfg["warnings"], [])

    # ---- A3：吸附开关 snap_standard_values / snap_series ------------------

    def test_snap_defaults_when_section_or_keys_missing(self):
        cfg = self._guarded()            # 文件不存在
        self.assertIs(cfg["snap_standard_values"], False, "吸附缺省关闭（保持旧行为）")
        self.assertEqual(cfg["snap_series"], "E12")
        self.assertEqual(cfg["warnings"], [])
        self._write("[optimization]\nmax_sims = 10\n")
        cfg = self._guarded()            # 段在、键缺
        self.assertIs(cfg["snap_standard_values"], False)
        self.assertEqual(cfg["snap_series"], "E12")

    def test_snap_values_pass_through(self):
        self._write("[optimization]\nsnap_standard_values = true\nsnap_series = e24\n")
        cfg = self._guarded()
        self.assertIs(cfg["snap_standard_values"], True)
        self.assertEqual(cfg["snap_series"], "E24", "系列大小写不敏感，归一成大写")
        self.assertEqual(cfg["warnings"], [])
        self._write("[optimization]\nsnap_standard_values = 0\nsnap_series = E12\n")
        cfg = self._guarded()
        self.assertIs(cfg["snap_standard_values"], False)
        self.assertEqual(cfg["snap_series"], "E12")

    def test_snap_invalid_values_fall_back_with_warnings(self):
        self._write("[optimization]\nsnap_standard_values = maybe\nsnap_series = E96\n")
        cfg = self._guarded()
        self.assertIs(cfg["snap_standard_values"], False, "非布尔值回落默认 False")
        self.assertEqual(cfg["snap_series"], "E12", "未知系列回落默认 E12")
        self.assertEqual(len(cfg["warnings"]), 2)
        joined = "\n".join(cfg["warnings"])
        self.assertIn("snap_standard_values", joined)
        self.assertIn("snap_series", joined)


# ---------------------------------------------------------------------------
# 4) handler：校验拒绝路径（不开作业、不触 ADS、错误可操作）
# ---------------------------------------------------------------------------
class TestHandlerValidation(unittest.TestCase):

    def setUp(self):
        # 缝隙替身：校验失败的路径绝不允许走到开作业这一步。
        def _boom(spec):
            raise AssertionError("校验失败后不得创建作业（触发了 _new_optimization_job）")
        self._seam = mock.patch.object(tools, "_new_optimization_job", _boom)
        self._seam.start()
        self.addCleanup(self._seam.stop)
        # 兜底监视：全程不得走 tools.call（那是要派发去 ADS 的路径）。
        record = mock.MagicMock()
        self._call = mock.patch.object(tools, "call", record)
        self._call.start()
        self.addCleanup(self._call.stop)

    def _assert_rejected(self, args, *fragments):
        out = tools.run_optimization_handler({}, args)
        self.assertIn("error", out)
        for frag in fragments:
            self.assertIn(frag, out["error"])
        return out

    def test_non_dict_args(self):
        self._assert_rejected("not a dict", "JSON object")

    def test_missing_workspace_points_to_get_workspace_info(self):
        args = _base_args()
        args.pop("workspace")
        self._assert_rejected(args, "workspace", "get_workspace_info")

    def test_missing_library_and_cell(self):
        args = _base_args()
        args.pop("library")
        self._assert_rejected(args, "library")
        args = _base_args()
        args.pop("cell")
        self._assert_rejected(args, "cell", "list_designs")

    def test_empty_parameter_space(self):
        self._assert_rejected(_base_args(parameter_space={}),
                              "parameter_space", "非空字典")
        self._assert_rejected(_base_args(parameter_space=[]),
                              "parameter_space")

    def test_parameter_space_dim_rules(self):
        bad = [{"min": 500, "max": 50},   # min >= max
               {"min": -10, "max": 10, "log": True},   # log 维 min<=0
               {"min": 1, "max": 10, "log": True, "step": 0.5},  # log+step
               {"min": 10, "max": 20, "step": -1},     # step 非正
               {"min": "a", "max": 20}]                # min 非数值
        for dim in bad:
            self._assert_rejected(
                _base_args(parameter_space={"Rbias": dim}), "Rbias")
        # 布尔值混进数值位也不放过（bool 是 int 的子类，专门挡一下）
        self._assert_rejected(
            _base_args(parameter_space={"Rbias": {"min": True, "max": 20}}),
            "Rbias")

    def test_objectives_rules(self):
        self._assert_rejected(_base_args(objectives=[]), "objectives", "非空数组")
        self._assert_rejected(
            _base_args(objectives=[{"expr": "NF", "direction": "down"}]),
            "direction")
        for weight in (-1, float("nan"), float("inf"), True, 10 ** 400):
            with self.subTest(weight=weight):
                self._assert_rejected(
                    _base_args(objectives=[{"expr": "NF", "direction": "minimize",
                                            "weight": weight}]), "weight")
        self._assert_rejected(
            _base_args(objectives=[{"expr": "  ", "direction": "minimize"}]),
            "expr")

    def test_constraints_op_whitelist(self):
        self._assert_rejected(
            _base_args(constraints=[{"expr": "NF", "op": "!=", "value": 1}]),
            "op")
        self._assert_rejected(
            _base_args(constraints=[{"expr": "NF", "op": "<=", "value": "x"}]),
            "value")

    def test_method_whitelist(self):
        self._assert_rejected(_base_args(method="genetic"), "method")

    def test_budget_rules(self):
        self._assert_rejected(_base_args(budget={"max_sims": 1}),
                              "max_sims", "2")
        self._assert_rejected(_base_args(budget={"max_sims": "很多"}),
                              "max_sims")
        self._assert_rejected(_base_args(budget={"wall_clock_s": 20000}),
                              "wall_clock_s")
        self._assert_rejected(_base_args(budget={"wall_clock_s": 0}),
                              "wall_clock_s")

    # ---- A1：指标提示键 —— 不认识的键报错（不再静默丢弃）、band 形状校验 ----

    def test_metric_entry_unknown_key_is_rejected_not_dropped(self):
        # 以前按白名单重建条目：bands 这种拼错的键被静默丢弃，"带内指标"
        # 悄悄变成全扫频均值。现在必须报错并列出允许的键。
        for label, args in (
                ("objectives", _base_args(objectives=[
                    {"expr": "dB(S(2,1))", "direction": "maximize",
                     "bands": {"start": 2.3, "stop": 2.5, "unit": "GHz"}}])),
                ("constraints", _base_args(constraints=[
                    {"expr": "NF", "op": "<=", "value": 1.5, "freq_range": [2.3, 2.5]}])),
        ):
            with self.subTest(entry=label):
                out = self._assert_rejected(args, label, "bands" if label ==
                                            "objectives" else "freq_range",
                                            "允许的键")
                for key in ("kind", "band", "at_hz", "threshold"):
                    self.assertIn(key, out["error"], "错误里必须列出允许的提示键")
        # 约束条目上的 weight 同样是不认识的键（约束没有权重）；目标条目上
        # 的 op/value 亦然 —— 基础字段按角色区分，不能互相串用
        self._assert_rejected(
            _base_args(constraints=[{"expr": "NF", "op": "<=", "value": 1.5,
                                     "weight": 2}]), "constraints[0]", "weight")
        self._assert_rejected(
            _base_args(objectives=[{"expr": "NF", "direction": "minimize",
                                    "op": "<=", "value": 1.5}]),
            "objectives[0]", "op", "value")

    def test_band_shapes_rejected_before_job_starts(self):
        def obj(**over):
            entry = {"expr": "dB(S(2,1))", "direction": "maximize"}
            entry.update(over)
            return _base_args(objectives=[entry])

        self._assert_rejected(obj(band="2.3-2.5 GHz"), "objectives[0].band", "对象")
        self._assert_rejected(obj(band=[2.3, 2.5]), "objectives[0].band", "对象")
        self._assert_rejected(obj(band={"start": 2.5, "stop": 2.3, "unit": "GHz"}),
                              "start < stop")
        self._assert_rejected(obj(band={"start_hz": 2.5e9, "stop_hz": 2.3e9}),
                              "start < stop")
        self._assert_rejected(obj(band={"start": -2.3, "stop": 2.5, "unit": "GHz"}),
                              "均为正数")
        self._assert_rejected(obj(band={"start_hz": 0, "stop_hz": 2.5e9}), "均为正数")
        # {start, stop} 不给单位：数值会被默认当成 Hz（"2.3~2.5 Hz" 几乎一定
        # 是漏写单位）—— 当场报错，而不是跑出一个全 unknown 的作业
        self._assert_rejected(obj(band={"start": 2.3, "stop": 2.5}),
                              "unit", "Hz")
        self._assert_rejected(obj(band={"start": 2.3, "stop": 2.5, "unit": "nm"}),
                              "频率单位")
        self._assert_rejected(obj(band={"start": 2.3, "stop": 2.5, "unit": "GHz",
                                        "start_hz": 2.3e9}), "不能混用")
        self._assert_rejected(obj(band={"start": 2.3, "stop": 2.5, "unit": "GHz",
                                        "label": "band"}), "label")
        self._assert_rejected(obj(band={"start": 2.3, "unit": "GHz"}), "start/stop")
        self._assert_rejected(obj(band={"stop_hz": 2.5e9}), "start_hz, stop_hz")
        self._assert_rejected(obj(band={"start": "2.3", "stop": 2.5, "unit": "GHz"}),
                              "有限数值")
        self._assert_rejected(obj(band={"start": True, "stop": 2.5, "unit": "GHz"}),
                              "有限数值")
        self._assert_rejected(obj(band={"start_hz": float("inf"), "stop_hz": 2.5e9}),
                              "有限数值")

    def test_hint_values_and_required_pairs(self):
        def obj(**over):
            entry = {"expr": "dB(S(2,1))", "direction": "maximize"}
            entry.update(over)
            return _base_args(objectives=[entry])

        self._assert_rejected(obj(kind="rms_in_band"), "objectives[0].kind", "min_in_band")
        self._assert_rejected(obj(kind=""), "objectives[0].kind")
        # value_at 没有目标频点：只能得到 unknown，提交时就拦下
        self._assert_rejected(obj(kind="value_at"), "at_hz", "at_unit")
        self._assert_rejected(obj(at=2.4), "at_unit", "at_hz")   # at 没单位也没 band
        self._assert_rejected(obj(at=2.4, at_unit="dB"), "at_unit")
        self._assert_rejected(obj(at_hz=0), "at_hz")
        self._assert_rejected(obj(at_hz="2.4e9"), "at_hz")
        # bandwidth_above 没有 threshold
        self._assert_rejected(obj(kind="bandwidth_above",
                                  band={"start": 2.3, "stop": 2.5, "unit": "GHz"}),
                              "threshold")
        self._assert_rejected(obj(threshold="-10"), "threshold")
        self._assert_rejected(obj(unit="  "), "objectives[0].unit")
        self._assert_rejected(obj(comparator=5), "comparator")
        self._assert_rejected(obj(target="15"), "target")
        # 约束条目同样校验
        self._assert_rejected(
            _base_args(constraints=[{"expr": "NF", "op": "<=", "value": 1.5,
                                     "kind": "value_at"}]), "constraints[0]", "at_hz")

    # ---- A3/A4：吸附参数与 seed ---------------------------------------------

    def test_snap_args_validation(self):
        self._assert_rejected(_base_args(snap_standard_values="yes"),
                              "snap_standard_values")
        self._assert_rejected(_base_args(snap_standard_values=1),
                              "snap_standard_values")
        self._assert_rejected(_base_args(snap_series="E96"), "snap_series", "E12")
        self._assert_rejected(_base_args(snap_series=24), "snap_series")
        self._assert_rejected(_base_args(seed=True), "seed")
        self._assert_rejected(_base_args(seed=1.5), "seed")

    def test_missing_optimization_job_module_is_actionable(self):
        # 缝隙恢复为真实现（延迟 import optimization_job）：模块缺失时
        # 必须回可操作的中文错误，而不是把 ImportError 抛给模型。
        self._seam.stop()
        real_import = __import__

        def _no_module(name, *a, **k):
            if name == "optimization_job":
                raise ImportError("No module named 'optimization_job'")
            return real_import(name, *a, **k)

        with mock.patch("builtins.__import__", _no_module):
            out = tools.run_optimization_handler({}, _base_args())
        self.assertIn("error", out)
        self.assertIn("优化作业", out["error"])
        self.assertIn("ImportError", out["error"])


# ---------------------------------------------------------------------------
# 4b) handler：指标提示键透传 / band 规范化（A1，只走校验函数，不开作业）
# ---------------------------------------------------------------------------
class TestHandlerMetricHints(unittest.TestCase):
    """条目里的提示键必须原样进入冻结 spec；band 规范成 {start_hz, stop_hz}。"""

    CFG = {"max_sims": 10, "wall_clock_s": 60}

    def _spec(self, **over):
        spec, err = tools._validate_run_optimization_args(_base_args(**over), self.CFG)
        self.assertIsNone(err, f"合法的提示键不应被拒：{err}")
        return spec

    def test_band_both_forms_normalize_to_hz(self):
        unit_form = self._spec(objectives=[
            {"expr": "dB(S(2,1))", "direction": "maximize",
             "band": {"start": 2.3, "stop": 2.5, "unit": "GHz"}}])["objectives"][0]
        hz_form = self._spec(objectives=[
            {"expr": "dB(S(2,1))", "direction": "maximize",
             "band": {"start_hz": 2.3e9, "stop_hz": 2.5e9}}])["objectives"][0]
        want = {"start_hz": 2.3e9, "stop_hz": 2.5e9}
        self.assertEqual(unit_form["band"], want, "{start, stop, unit} → Hz")
        self.assertEqual(hz_form["band"], want, "{start_hz, stop_hz} 原样")
        # 单位别名与大小写由 design_job.normalize_band 统一处理
        mhz = self._spec(objectives=[
            {"expr": "dB(S(2,1))", "direction": "maximize",
             "band": {"start": 2300, "stop": 2500, "unit": " mhz "}}])["objectives"][0]
        self.assertEqual(mhz["band"]["start_hz"], 2.3e9)
        # 入参不被就地修改（规范化结果写进新 spec）
        args = _base_args(objectives=[
            {"expr": "dB(S(2,1))", "direction": "maximize",
             "band": {"start": 2.3, "stop": 2.5, "unit": "GHz"}}])
        tools._validate_run_optimization_args(args, self.CFG)
        self.assertEqual(args["objectives"][0]["band"],
                         {"start": 2.3, "stop": 2.5, "unit": "GHz"})

    def test_hint_keys_passed_through_into_frozen_spec(self):
        spec = self._spec(
            objectives=[
                {"expr": "dB(S(2,1))", "direction": "maximize", "weight": 0.5,
                 "band": {"start": 2.3, "stop": 2.5, "unit": "GHz"}},
                {"expr": "dB(S(2,1))", "direction": "minimize",
                 "kind": "flatness_in_band",
                 "band": {"start": 2.3, "stop": 2.5, "unit": "GHz"}},
                {"expr": "NF", "direction": "minimize", "kind": "value_at",
                 "at": 2.4, "at_unit": "GHz", "unit": "dB", "target": 1.5,
                 "comparator": "<="},
            ],
            constraints=[
                {"expr": "dB(S(1,1))", "op": "<=", "value": -15.0,
                 "kind": "max_in_band",
                 "band": {"start": 2.3, "stop": 2.5, "unit": "GHz"}},
                {"expr": "dB(S(2,1))", "op": ">=", "value": 0.0,
                 "kind": "bandwidth_above", "threshold": -10.0,
                 "band": {"start_hz": 2.3e9, "stop_hz": 2.5e9}},
            ])
        obj0, obj1, obj2 = spec["objectives"]
        self.assertEqual(obj0, {"expr": "dB(S(2,1))", "direction": "maximize",
                                "weight": 0.5,
                                "band": {"start_hz": 2.3e9, "stop_hz": 2.5e9}})
        self.assertEqual(obj1["kind"], "flatness_in_band", "显式 kind 原样透传")
        self.assertNotIn("kind", obj0, "未显式给 kind 时不擅自补（口径留给编排器）")
        self.assertEqual(obj2["kind"], "value_at")
        self.assertEqual((obj2["at"], obj2["at_unit"]), (2.4, "GHz"))
        self.assertEqual((obj2["target"], obj2["unit"], obj2["comparator"]),
                         (1.5, "dB", "<="))
        con0, con1 = spec["constraints"]
        self.assertEqual(con0["kind"], "max_in_band")
        self.assertEqual(con0["band"], {"start_hz": 2.3e9, "stop_hz": 2.5e9})
        self.assertEqual((con1["op"], con1["value"], con1["threshold"]),
                         (">=", 0.0, -10.0))
        # 冻结后的 spec 能通过作业模块的双重校验
        import optimization_job
        self.assertTrue(optimization_job.verify_spec(
            optimization_job.freeze_spec(spec)))

    def test_at_unit_inherited_from_band_and_null_hints_ignored(self):
        # at 没写单位时沿用 band 的单位，省得重复写
        obj = self._spec(objectives=[
            {"expr": "NF", "direction": "minimize", "at": 2.4,
             "band": {"start": 2.3, "stop": 2.5, "unit": "GHz"}}])["objectives"][0]
        self.assertEqual(obj["at_unit"], "GHz")
        # 值为 None 的提示键按"未给"处理，不进 spec
        obj = self._spec(objectives=[
            {"expr": "NF", "direction": "minimize", "band": None, "kind": None,
             "target": None}])["objectives"][0]
        self.assertEqual(obj, {"expr": "NF", "direction": "minimize", "weight": 1.0})

    def test_seed_and_snap_defaults_frozen_into_spec(self):
        """A4/A3：未给 seed → 生成非常量种子；吸附缺省取配置。"""
        first = self._spec()
        second = self._spec()
        self.assertIsInstance(first["seed"], int)
        self.assertNotEqual(first["seed"], second["seed"], "两次提交种子不同")
        self.assertEqual(self._spec(seed=0)["seed"], 0, "显式 seed=0 原样保留")
        self.assertIs(first["snap_standard_values"], False)
        self.assertEqual(first["snap_series"], "E12")
        # 配置缺省 → 生效值；单次参数覆盖配置
        from_config, err = tools._validate_run_optimization_args(
            _base_args(), {"max_sims": 10, "wall_clock_s": 60,
                           "snap_standard_values": True, "snap_series": "E24"})
        self.assertIsNone(err)
        self.assertIs(from_config["snap_standard_values"], True)
        self.assertEqual(from_config["snap_series"], "E24")
        overridden = self._spec(snap_standard_values=False, snap_series="e12")
        self.assertIs(overridden["snap_standard_values"], False)
        self.assertEqual(overridden["snap_series"], "E12", "系列归一成大写")


# ---------------------------------------------------------------------------
# 5) handler：替身编排器的成功 / 取消 / 异常 / 等待超时路径
# ---------------------------------------------------------------------------
class TestHandlerWithFakeOrchestrator(unittest.TestCase):

    def setUp(self):
        self._call = mock.patch.object(tools, "call", mock.MagicMock())
        self._call.start()
        self.addCleanup(self._call.stop)
        # 轮询间隔压到 10ms：路径测试不真等 1 秒/15 秒。
        self._poll = mock.patch.object(tools, "_OPT_POLL_INTERVAL_S", 0.01)
        self._poll.start()
        self.addCleanup(self._poll.stop)

    def _finish_done(self, job, run_cfg, cancel_event):
        """替身编排器：模拟一次正常的 done 收尾（契约 §3 状态机）。"""
        job.state = "done"
        job.progress = {"sims_done": 6, "sims_requested": 6,
                        "best_objective": -22.5, "best_point_id": "p3",
                        "batches": 2}
        job.points = [
            {"point_id": f"p{i}", "params": {"Rbias": 50 + i * 10},
             "objective": -20 + i, "state": "done", "simulation_id": f"s{i}",
             "error": None, "out_of_envelope": False, "feasible": True}
            for i in range(7)  # 7 条：验证 points_tail 只回尾部 5 条
        ]

    def test_success_summary_shape(self):
        patcher, calls = _install_orchestrator(self._finish_done)
        with patcher:
            out = tools.run_optimization_handler({}, _base_args())
        # 摘要字段齐全（契约 §1.5 handler 约定）
        for key in ("job_id", "state", "stop_reason", "partial", "progress",
                    "best_point", "points_tail", "n_points", "spec_sha256",
                    "ok"):
            self.assertIn(key, out)
        self.assertEqual(out["state"], "done")
        self.assertTrue(out["ok"])
        self.assertFalse(out["partial"])
        self.assertEqual(out["best_point"]["point_id"], "p3")
        self.assertEqual(out["n_points"], 7)
        self.assertEqual(len(out["points_tail"]), 5)
        self.assertEqual(out["points_tail"][-1]["point_id"], "p6")
        # 编排器按契约 §1.3 签名被调：run_opt_job(job, run_cfg, cancel_event)
        self.assertEqual(len(calls["jobs"]), 1)
        self.assertIsNot(calls["jobs"][0].spec["parameter_space"], None)
        run_cfg = calls["run_cfgs"][0]
        # 编排器约定（opt_orchestrator.resolve_config / _default_executor）：
        # cfg 在 config["cfg"]；优化键平铺顶层；另附 "optimization" 溯源。
        self.assertIn("cfg", run_cfg)
        self.assertEqual(run_cfg["cfg"], {})
        self.assertEqual(run_cfg["optimization"]["max_sims"], 40)
        for key in ("max_sims", "batch_k", "wall_clock_s", "stale_batches",
                    "enable_bayes"):
            self.assertIn(key, run_cfg, "resolve_config 只读顶层，优化键必须平铺")
        self.assertEqual(run_cfg["max_sims"], 40)
        self.assertNotIn("warnings", run_cfg)
        self.assertIsInstance(calls["cancel_events"][0], threading.Event)
        # spec 里别把模型没给的键悄悄补错
        spec = calls["jobs"][0].spec
        self.assertEqual(spec["method"], "bayes")           # 默认 bayes
        self.assertEqual(spec["view"], "schematic")         # 默认 schematic
        self.assertEqual(spec["budget"]["max_sims"], 40)    # 缺省取配置
        self.assertEqual(spec["budget"]["wall_clock_s"], 3600)
        self.assertEqual(spec["constraints"], [])           # 可选段缺省为空
        # 2026-11-29 地基修复 A4：未给 seed 不再默认 0 —— 生成非常量种子并
        # 记入冻结 spec（事后可复现）。两次提交的种子必须不同。
        self.assertIsInstance(spec["seed"], int)
        self.assertGreater(spec["seed"], 0)
        with patcher:
            again = tools.run_optimization_handler({}, _base_args())
        self.assertNotEqual(calls["jobs"][1].spec["seed"], spec["seed"],
                            "未给 seed 的两次提交轨迹不应完全确定")
        # A3：吸附开关与系列的生效值也冻结进 spec（缺省 = 关 / E12）
        self.assertIs(spec["snap_standard_values"], False)
        self.assertEqual(spec["snap_series"], "E12")
        # 摘要回传 seed 与 snap（未启用吸附 → None）
        self.assertEqual(out["seed"], spec["seed"])
        self.assertIn("snap", out)
        self.assertIsNone(out["snap"])

    def test_cancel_event_passthrough_and_cancelled_state(self):
        cancel = threading.Event()
        cancel.set()  # 预置：模拟 /chat/cancel 已发生（契约 §3）

        def _behaviour(job, run_cfg, event):
            self.assertTrue(event.is_set())
            job.state = "cancelled"
            job.partial = True
            job.stop_reason = "cancelled"

        patcher, _ = _install_orchestrator(_behaviour)
        with patcher:
            out = tools.run_optimization_handler({}, _base_args(),
                                                 cancel_event=cancel)
        self.assertEqual(out["state"], "cancelled")
        self.assertTrue(out["partial"])
        self.assertFalse(out["ok"])  # 取消不是完整成功

    def test_orchestrator_exception_surfaced(self):
        def _behaviour(job, run_cfg, event):
            job.state = "failed"
            job.stop_reason = "error"
            raise RuntimeError("GP 代理崩了")

        patcher, _ = _install_orchestrator(_behaviour)
        with patcher:
            out = tools.run_optimization_handler({}, _base_args())
        self.assertIn("error", out)
        self.assertIn("RuntimeError", out["error"])
        self.assertIn("GP 代理崩了", out["error"])
        self.assertFalse(out["ok"])

    def test_done_without_feasible_best_is_unsuccessful(self):
        def _behaviour(job, run_cfg, event):
            job.state = "done"
            job.points = [{"point_id": "p1", "feasible": False, "objective": 1.0}]

        patcher, _ = _install_orchestrator(_behaviour)
        with patcher:
            out = tools.run_optimization_handler({}, _base_args())
        self.assertEqual(out["state"], "done")
        self.assertIsNone(out["best_point"])
        self.assertFalse(out["ok"])
        self.assertIn("未找到满足约束", out["error"])

    def test_terminal_persistence_error_is_not_hidden(self):
        def _behaviour(job, run_cfg, event):
            self._finish_done(job, run_cfg, event)
            job.error = "作业落盘失败"

        patcher, _ = _install_orchestrator(_behaviour)
        with patcher:
            out = tools.run_optimization_handler({}, _base_args())
        self.assertFalse(out["ok"])
        self.assertEqual(out["error"], "作业落盘失败")

    def test_wait_timeout_reports_partial_not_success(self):
        gate = threading.Event()
        worker_saw_cancel = threading.Event()
        worker_settled = threading.Event()
        turn_cancel = threading.Event()
        states = []

        def _behaviour(job, run_cfg, event):
            if event.wait(timeout=5):
                worker_saw_cancel.set()
            gate.wait(timeout=10)
            job.state = "cancelled"
            job.partial = True

        def track(job_id, state):
            states.append((job_id, state))
            if state == "settled":
                worker_settled.set()

        patcher, _ = _install_orchestrator(_behaviour)
        # 等待上限压到 50ms：主线程按 deadline 退出而不是真等 15000s。
        with patcher, \
                mock.patch.dict(tools.TIMEOUTS, {TOOL_NAME: 0.05}):
            try:
                out = tools.run_optimization_handler(
                    {}, _base_args(), cancel_event=turn_cancel, on_job_state=track)
                self.assertTrue(worker_saw_cancel.wait(timeout=5))
                self.assertEqual(states, [(out["job_id"], "running"),
                                          (out["job_id"], "cancel_requested")])
            finally:
                gate.set()
            self.assertTrue(worker_settled.wait(timeout=5))
        self.assertEqual(states[-1], (out["job_id"], "settled"))
        self.assertFalse(turn_cancel.is_set())
        self.assertTrue(out["wait_timeout"])
        self.assertTrue(out["partial"])
        self.assertIn("不得当作完整结论", out["note"])
        self.assertFalse(out["ok"])

    def test_design_reference_frozen_into_spec(self):
        """spec 必须带完整设计引用（契约 §2：提交即冻结，改=新作业）。"""
        holder = {}

        def _behaviour(job, run_cfg, event):
            holder["spec"] = job.spec
            job.state = "done"

        patcher, _ = _install_orchestrator(_behaviour)
        with patcher:
            tools.run_optimization_handler({}, _base_args(seed=7))
        spec = holder["spec"]
        self.assertEqual(spec["workspace"], "D:/wrk/demo_wrk")
        self.assertEqual(spec["library"], "user_lib")
        self.assertEqual(spec["cell"], "LNA_v3")
        self.assertEqual(spec["seed"], 7)
        self.assertEqual(spec["parameter_space"]["Rbias"],
                         {"min": 50, "max": 500, "unit": "Ohm",
                          "log": False, "step": None})
        # A3：显式给的吸附参数冻结进 spec（覆盖配置缺省）
        self.assertIs(spec["snap_standard_values"], False)
        self.assertEqual(spec["snap_series"], "E12")

    def test_snap_override_frozen_and_summary_returns_snap_block(self):
        """A3：snap_standard_values / snap_series 进冻结 spec；_opt_job_summary
        回传 snap 块（吸附采用后工作区持有的是吸附值，模型必须看得到）。"""
        holder = {}

        def _behaviour(job, run_cfg, event):
            holder["spec"] = job.spec
            job.state = "done"
            job.stop_reason = "converged"
            job.progress = {"sims_done": 4, "sims_requested": 5,
                            "best_objective": -20.0, "best_point_id": "p2",
                            "batches": 1, "snap_verify_sims": 1}
            job.points = [
                {"point_id": f"p{i}", "params": {"R1": v}, "objective": -18.0 - i,
                 "state": "done", "feasible": True, "simulation_id": f"s{i}"}
                for i, v in enumerate((10.4, 12.1, 9.7, 11.3))]
            job.points.append({"point_id": "p4", "params": {"R1": 10.0},
                               "objective": -20.0, "state": "done",
                               "feasible": True, "simulation_id": "s4",
                               "purpose": "snap_verify", "snap_series": "E12"})
            job.snap = {"enabled": True, "applied": True, "kept": "snapped",
                        "series": "E12", "final_point_id": "p4",
                        "verify_point_id": "p4", "reason": "吸附到 E12 后仍达标"}

        patcher, _ = _install_orchestrator(_behaviour)
        with patcher:
            out = tools.run_optimization_handler(
                {}, _base_args(seed=7, snap_standard_values=True, snap_series="E24"))
        spec = holder["spec"]
        self.assertIs(spec["snap_standard_values"], True)
        self.assertEqual(spec["snap_series"], "E24")
        self.assertEqual(spec["seed"], 7)
        self.assertEqual(out["seed"], 7)
        self.assertEqual(out["snap"]["kept"], "snapped")
        self.assertEqual(out["snap"]["final_point_id"], "p4")
        self.assertEqual(out["progress"]["snap_verify_sims"], 1,
                         "预算之外的验证仿真次数显式计数")
        self.assertTrue(out["ok"])
        # 摘要里的 snap 是副本：改摘要不污染作业对象
        out["snap"]["kept"] = "tampered"
        self.assertEqual(holder["spec"]["snap_series"], "E24")


# ---------------------------------------------------------------------------
# 6) 真模块对齐（A 落盘后的 tripwire；只构造、绝不运行作业/触 ADS）
# ---------------------------------------------------------------------------
class TestRealModuleAlignment(unittest.TestCase):

    def test_optimization_job_constructor_alignment(self):
        """tools._new_optimization_job 的单行假设 OptimizationJob(spec) 必须成立。"""
        try:
            import optimization_job
        except ImportError:
            self.skipTest("backend/optimization_job.py 尚未落盘（队友 A 并行中）")
        spec, err = tools._validate_run_optimization_args(
            _base_args(seed=7), {"max_sims": 40, "wall_clock_s": 3600})
        self.assertIsNone(err)
        job = tools._new_optimization_job(spec)
        self.assertEqual(job.state, getattr(
            optimization_job, "STATE_PLANNED", job.state))
        self.assertEqual(job.spec["seed"], 7)  # spec 冻结进作业
        # 契约 §2：提交即冻结 —— seam 冻结后 spec 带哈希，verify_spec 应通过
        digest = job.spec.get("spec_sha256")
        self.assertIsInstance(digest, str)
        self.assertEqual(len(digest), 64)
        self.assertTrue(optimization_job.verify_spec(job.spec))
        for attr in ("job_id", "state", "partial", "spec", "progress",
                     "points", "stop_reason", "error"):
            self.assertTrue(hasattr(job, attr), f"OptimizationJob 缺 {attr}")
        # 摘要函数对真作业对象也能安全工作（尚未运行：空 points、非终态）
        summary = tools._opt_job_summary(job)
        self.assertEqual(summary["n_points"], 0)
        self.assertEqual(summary["points_tail"], [])
        self.assertEqual(summary["state"], job.state)

    def test_opt_orchestrator_entry_alignment(self):
        """契约 §1.3：run_opt_job(job, config, cancel_event) 入口必须可调用。"""
        try:
            import opt_orchestrator
        except ImportError:
            self.skipTest("backend/opt_orchestrator.py 尚未落盘（队友 A 并行中）")
        self.assertTrue(callable(getattr(opt_orchestrator, "run_opt_job")))


if __name__ == "__main__":
    unittest.main(verbosity=2)
