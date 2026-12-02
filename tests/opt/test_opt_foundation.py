# -*- coding: utf-8 -*-
"""优化回路地基修复（2026-11-29）的跨层回归测试。

与 test_opt_tool_schema（只测校验/替身编排器）、test_opt_orchestrator（只测
编排器 + 假件）不同，这里的关键用例走**真实 handler**：
tools.run_optimization_handler → 真 opt_orchestrator → 真 optimization_job →
真 sim_records / opt_train_table / design_metrics，唯一的假件是拦在
tools.call 上的假 toolserver（design_fingerprint / set_design_variables /
run_simulation / read_traces 四个工具的离线回放）。全程不触 ADS。

覆盖：
  A1  band/kind 接线：假 ADS 返回"带内最优与全扫频均值最优不在同一个设计"
      的合成曲线 —— 冻结 spec 必须含规范化 band，最优点必须是带内最优；
      对照组（同样的曲线、不带 band）最优点是全扫频均值最优。
      修复前 handler 按白名单重建条目、band 被静默丢弃，带内组会退化成
      对照组的结果。
  A3  旧回路（design_service.run_optimization）的 E 系列吸附：达标采用、
      不达标回退最佳候选、非 R/C/L 单位不动、E12/E24 由容差可选。

运行：
    python -m unittest tests.test_opt_foundation -v
    python tests/test_opt_foundation.py
"""

import contextlib
import hashlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

# backend 是扁平模块布局；路径放在 sys.path 最前，避免用户 site-packages 下
# 的同名包（本机实测有第三方 tools 包）遮蔽 backend/tools.py。
for _p in reversed((os.path.join(os.path.dirname(HERE), "backend"), HERE)):
    if _p in sys.path:
        sys.path.remove(_p)
    sys.path.insert(0, _p)

from _harness import add_path  # noqa: E402  （隔离数据目录 + 路径）

import tools  # noqa: E402

TOOL_NAME = "run_optimization"
STRUCT_SHA = "cafe1234" * 8


def _curve_s21(values: dict) -> dict:
    """S21(dB) 合成曲线：带内（2.3–2.5 GHz）最优在 W=7，全扫频均值最优在 W=3。

    带内 y = -|W-7|（W=7 时 0 dB）；带外 y = -3|W-3|（W=3 时 0 dB）。
    扫频 1.0–3.0 GHz 步进 0.1 GHz 共 21 点，带内 3 点（2.3/2.4/2.5）。
      带内最坏值（maximize→min_in_band）最大：W=7（0 dB），次之 W=6/8（-1 dB）
      全扫频均值最大：W=3（-0.57 dB）
    """
    w = float(str(values["W"]).split()[0])
    xs = [1.0e9 * (1.0 + 0.1 * i) for i in range(21)]
    ys = [(-abs(w - 7.0) if 2.3e9 - 1.0 <= x <= 2.5e9 + 1.0 else -3.0 * abs(w - 3.0))
          for x in xs]
    return {"dB(S(2,1))": {"x": xs, "y": ys, "x_unit": "Hz", "y_unit": "dB"}}


class FakeToolServer:
    """假 toolserver：拦 backend.tools.call，按 ADS 契约回放四个工具。

    curve(values) → {expr: {x, y, x_unit, y_unit}}：仿真器按"已设置的设计
    变量状态"出曲线（run_simulation 调用本身不带 values，与真实 ADS 一致）。
    数据集写成真实的 JSON 文件，让真 sim_records 的三账与数据集 SHA 复核
    走通（opt_train_table 的 provenance 门禁要用）。
    """

    def __init__(self, workspace, curve, data_dir):
        self.workspace = workspace
        self.curve = curve
        self.data_dir = data_dir
        self.calls = []            # [(tool, args)]
        self.values = {}           # 当前设计变量状态
        self.fail_next_sim = False

    def _candidate_sha(self):
        payload = json.dumps(self.values, sort_keys=True).encode("utf-8")
        return hashlib.sha256(payload).hexdigest()[:16]

    @property
    def set_calls(self):
        return [dict(args.get("values") or {}) for name, args in self.calls
                if name == "set_design_variables"]

    @property
    def sim_calls(self):
        return [args for name, args in self.calls if name == "run_simulation"]

    def __call__(self, cfg, name, args=None, job_id=""):
        args = dict(args or {})
        self.calls.append((name, args))
        if name == "design_fingerprint":
            return {"workspace": {"path": self.workspace},
                    "design_version": {"netlist_sha": STRUCT_SHA}}
        if name == "set_design_variables":
            assert args["expected_workspace"] == self.workspace
            assert args["expected_structure_sha"] == STRUCT_SHA
            self.values = dict(args.get("values") or {})
            return {"ok": True, "design_version": {"netlist_sha": self._candidate_sha()}}
        if name == "run_simulation":
            assert args["expected_workspace"] == self.workspace
            assert args["expected_netlist_sha"] == self._candidate_sha()
            if self.fail_next_sim:
                self.fail_next_sim = False
                return {"status": "error", "error": "假 ADS：仿真失败"}
            ds_dir = os.path.join(self.data_dir, "datasets")
            os.makedirs(ds_dir, exist_ok=True)
            ds_path = os.path.join(ds_dir, f"ds_{len(self.calls):04d}.json")
            with open(ds_path, "w", encoding="utf-8") as fh:
                json.dump({"traces": self.curve(self.values)}, fh)
            return {"dataset_path": ds_path, "status": "done",
                    "process_exit": 0, "exit_code": 0,
                    "design_version": {"netlist_sha": self._candidate_sha()},
                    "workspace": {"path": self.workspace}}
        if name == "read_traces":
            with open(str(args.get("path")), encoding="utf-8") as fh:
                return json.load(fh)
        raise AssertionError(f"假 toolserver 收到未预期的工具调用 {name!r}")


def _base_args(**over):
    args = {
        "workspace": os.path.join(_DATA_DIR, "ws", "found"),
        "library": "AntLib",
        "cell": "patch_w4",
        "view": "schematic",
        "parameter_space": {"W": {"min": 2.0, "max": 8.0, "unit": "mm", "step": 1.0}},
        "objectives": [{"expr": "dB(S(2,1))", "direction": "maximize"}],
        "method": "sweep",
        "budget": {"max_sims": 7, "wall_clock_s": 60},
        "seed": 11,
    }
    args.update(over)
    return args


# 数据目录隔离必须先于任何 backend 模块 import（_harness 已处理，这里只是
# 拿到它的位置给假数据集用）。数据根由 _harness 指到进程级临时目录。
_DATA_DIR = os.environ["ADS_AGENT_DATA_DIR"]


class _HandlerTestCase(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        # 不读写真实 config.ini：optimization_cfg() 只读，文件不存在即全默认。
        cls._old_config = os.environ.get("ADS_AGENT_CONFIG")
        cls._config = os.path.join(_DATA_DIR, "no_such_config.ini")
        os.environ["ADS_AGENT_CONFIG"] = cls._config

    @classmethod
    def tearDownClass(cls):
        if cls._old_config is None:
            os.environ.pop("ADS_AGENT_CONFIG", None)
        else:
            os.environ["ADS_AGENT_CONFIG"] = cls._old_config

    def setUp(self):
        self.poll = mock.patch.object(tools, "_OPT_POLL_INTERVAL_S", 0.01)
        self.poll.start()
        self.addCleanup(self.poll.stop)

    def _run(self, args, curve=_curve_s21):
        # cfg 非空即可：默认执行器（ToolExecutor）只要求 config["cfg"] 存在，
        # 真正的 ADS 调用全部被假 toolserver 拦下。
        fake = FakeToolServer(args["workspace"], curve, _DATA_DIR)
        with mock.patch.object(tools, "call", fake):
            out = tools.run_optimization_handler({"stub": True}, args)
        return out, fake


class TestHandlerBandWiring(_HandlerTestCase):
    """A1：band/kind 必须穿过真实 handler 进入冻结 spec 并真正生效。"""

    def test_band_objective_finds_in_band_optimum_not_sweep_mean(self):
        band = {"start": 2.3, "stop": 2.5, "unit": "GHz"}
        out, fake = self._run(_base_args(
            objectives=[{"expr": "dB(S(2,1))", "direction": "maximize",
                         "band": band}]))
        self.assertTrue(out.get("ok"), f"带内目标作业应成功：{out.get('error')}")
        self.assertEqual(out["state"], "done")
        # 冻结 spec：band 规范成 Hz 形状（不是入参的 {start, stop, unit}）
        import optimization_job
        job = optimization_job.load_job(out["job_id"])
        frozen = job.spec["objectives"][0]
        self.assertEqual(frozen["band"], {"start_hz": 2.3e9, "stop_hz": 2.5e9})
        self.assertTrue(optimization_job.verify_spec(job.spec), "冻结哈希覆盖 band")
        # 入参不被就地改写
        self.assertEqual(band, {"start": 2.3, "stop": 2.5, "unit": "GHz"})
        # 最优点 = 带内最优 W=7，而不是全扫频均值最优 W=3
        self.assertEqual(out["best_point"]["params"]["W"], 7.0,
                         "最优点应是带内最优（W=7）")
        self.assertAlmostEqual(out["best_point"]["objective"], 0.0, places=9)
        self.assertEqual(out["best_point"]["metrics"]["dB(S(2,1))"], 0.0,
                         "metrics 记的是带内最坏值（min_in_band），不是均值")
        detail = out["best_point"]["metric_values"][0]
        self.assertEqual((detail["id"], detail["role"], detail["kind"]),
                         ("obj0", "objective", "min_in_band"))
        self.assertEqual(detail["band"], {"start_hz": 2.3e9, "stop_hz": 2.5e9})
        # 同一表达式在带内组与对照组取到的值必须不同（证明 band 真的生效）
        by_w = {p["params"]["W"]: p["metrics"]["dB(S(2,1))"] for p in job.points}
        self.assertEqual(by_w[7.0], 0.0)
        self.assertEqual(by_w[3.0], -4.0, "W=3 带内最坏值是 -4 dB")
        self.assertEqual(len(fake.sim_calls), 7, "7 个网格点各仿真一次")

    def test_control_without_band_optimizes_sweep_mean(self):
        """对照组：同样的曲线、不带 band → 最优点是全扫频均值最优 W=3。

        这正是修复前带内作业的实际行为（band 被入口丢弃）；它同时证明上面
        那条用例的曲线有区分度，不是两组碰巧相同。
        """
        out, _fake = self._run(_base_args())
        self.assertTrue(out.get("ok"), f"对照组作业应成功：{out.get('error')}")
        self.assertEqual(out["best_point"]["params"]["W"], 3.0,
                         "不带 band：按全扫频均值，最优在 W=3")
        # W=3：带内 3 点各 -4 dB、带外 18 点各 0 dB → 均值 -12/21；
        # maximize 的分数 = -actual = 12/21
        self.assertAlmostEqual(out["best_point"]["metrics"]["dB(S(2,1))"],
                               -12.0 / 21.0, places=9)
        self.assertAlmostEqual(out["best_point"]["objective"], 12.0 / 21.0, places=9)
        self.assertEqual(out["best_point"]["metric_values"][0]["kind"],
                         "mean_in_band", "无 band 无 kind：均值 + 全扫频范围")
        self.assertIsNone(out["best_point"]["metric_values"][0]["band"])

    def test_band_hz_form_and_kind_pass_through(self):
        # minimize + 带内最高点：带内曲线是常数 -|W-7|，最高点最负的是 W=2
        # （-5 dB）。若 band/kind 被丢弃，W=2 会按全扫频最高点记成 -3 dB。
        out, _fake = self._run(_base_args(
            objectives=[{"expr": "dB(S(2,1))", "direction": "minimize",
                         "kind": "max_in_band",
                         "band": {"start_hz": 2.3e9, "stop_hz": 2.5e9}}]))
        self.assertTrue(out.get("ok"), f"{out.get('error')}")
        import optimization_job
        job = optimization_job.load_job(out["job_id"])
        obj = job.spec["objectives"][0]
        self.assertEqual(obj["kind"], "max_in_band")
        self.assertEqual(obj["band"], {"start_hz": 2.3e9, "stop_hz": 2.5e9})
        self.assertEqual(out["best_point"]["params"]["W"], 2.0)
        self.assertEqual(out["best_point"]["metrics"]["dB(S(2,1))"], -5.0,
                         "取的是带内最高点（-5），不是全扫频最高点（-3）")
        self.assertEqual(out["best_point"]["metric_values"][0]["kind"],
                         "max_in_band")

    def test_band_constraint_is_evaluated_in_band(self):
        """带 band 的约束按带内判：S11 带内 -20 dB（满足 <= -10），带外 -5 dB
        （按全扫频均值 -7.1 dB 判就不满足）。全部可行才说明 band 生效。"""

        def curve(values):
            w = float(str(values["W"]).split()[0])
            xs = [1.0e9 * (1.0 + 0.1 * i) for i in range(21)]
            traces = _curve_s21(values)
            traces["dB(S(1,1))"] = {
                "x": xs,
                "y": [(-20.0 if 2.3e9 - 1.0 <= x <= 2.5e9 + 1.0 else -5.0)
                      for x in xs],
                "x_unit": "Hz", "y_unit": "dB"}
            return traces

        cons = [{"expr": "dB(S(1,1))", "op": "<=", "value": -10.0,
                 "band": {"start": 2.3, "stop": 2.5, "unit": "GHz"}}]
        out, _fake = self._run(_base_args(constraints=cons), curve=curve)
        self.assertTrue(out.get("ok"), f"带内约束应全部可行：{out.get('error')}")
        self.assertTrue(all(p["feasible"] for p in out["points_tail"]))
        con = out["best_point"]["metric_values"][1]
        self.assertEqual((con["id"], con["role"], con["kind"]),
                         ("con0", "constraint", "max_in_band"),
                         "<= 约束看带内最高点")
        self.assertEqual(con["value"], -20.0, "约束取的是带内值")
        # 同一条约束去掉 band → 全扫频均值 -7.1 dB > -10 → 全部不可行
        out2, _fake = self._run(_base_args(constraints=[
            {"expr": "dB(S(1,1))", "op": "<=", "value": -10.0}]), curve=curve)
        self.assertFalse(out2["ok"], "对照组不带 band：全扫频均值不满足约束")
        self.assertIsNone(out2["best_point"])

    def test_handler_never_dispatches_optimization_to_ads_tools(self):
        out, fake = self._run(_base_args())
        self.assertTrue(out.get("ok"))
        self.assertEqual({name for name, _ in fake.calls},
                         {"design_fingerprint", "set_design_variables",
                          "run_simulation", "read_traces"},
                         "真实 handler 只通过这四个 ADS 工具执行")


# ---------------------------------------------------------------------------
# A3 · 旧回路：design_service.run_optimization（run_design_optimization）
#   吸附发生在"写入 ADS 之前"，仿真出来的就是吸附后的值，没有单独的验证轮。
#   替身只换 design_service.tools_mod（既有用例 tests/test_model_deps_gate.py
#   的同款做法），design_service / design_job / design_metrics 全部真件。
# ---------------------------------------------------------------------------

_LEGACY_SPEC = {
    "design": {"library": "AI_lib", "cell": "Amp"},
    "metrics": [{"kind": "min_in_band", "expr": "dB(S(2,1))",
                 "target": 15.0, "unit": "dB"}],
    "band": {"start": 2.3, "stop": 2.5, "unit": "GHz"},
    "simulate": True,
}


class _LegacyFakeTools:
    """tools_mod 替身：曲线由当前设计变量值决定（仿真器按已写入的值出曲线）。"""

    AdsToolError = Exception

    def __init__(self, workspace, trace_y):
        # trace_y(values) -> 3 点带内纵轴；默认 16/18/16 dB 相对 15 dB 达标
        self.workspace = workspace
        self._trace_y = trace_y
        self.calls = []
        self.values = {}

    def call(self, cfg, name, args, job_id=""):
        args = dict(args) if isinstance(args, dict) else args
        self.calls.append((name, args))
        if name == "get_workspace_info":
            return {"workspace_open": True, "path": self.workspace,
                    "libraries": ["AI_lib"]}
        if name == "run_simulation":
            return {"status": "done",
                    "dataset_path": f"{self.workspace}/sim/Amp.ds",
                    "output_dir": f"{self.workspace}/sim",
                    "netlist_path": f"{self.workspace}/sim/netlist",
                    "design_version": {"netlist_sha": "sha_AAA"},
                    "workspace": {"name": "wrk", "path": self.workspace}}
        if name == "read_traces":
            return {"variables": ["dB(S(2,1))"],
                    "traces": {"dB(S(2,1))": {
                        "x": [2.3e9, 2.4e9, 2.5e9], "y": list(self._trace_y(self.values)),
                        "x_unit": "Hz", "y_unit": "dB",
                        "x_name": "freq", "y_name": "dB(S(2,1))"}}}
        if name == "set_design_variables":
            self.values = dict(args.get("values") or {})
            return {"ok": True}
        raise AssertionError(f"未预期的工具调用 {name}")

    @staticmethod
    def is_local(name):
        return False

    @property
    def writes(self):
        return [args.get("values") for name, args in self.calls
                if name == "set_design_variables"]


def _l_nanohenry(values, name="L"):
    text = str(values.get(name) or "nan")
    for token in text.replace("nH", " ").split():
        try:
            return float(token)
        except ValueError:
            continue
    return float("nan")


def _legacy_plan(candidates, **over):
    plan = {"kind": "continuous", "requested_by_user": True,
            "stop_on_first_pass": False, "candidates": candidates}
    plan.update(over)
    return plan


class TestLegacyLoopSnap(unittest.TestCase):
    """旧回路吸附：达标采用、不达标回退、非 R/C/L 不动、E12/E24 可选。"""

    def setUp(self):
        import design_service as dsvc
        self.dsvc = dsvc
        self.root = tempfile.mkdtemp(prefix="opt_legacy_snap_")
        self.ws = tempfile.mkdtemp(prefix="opt_legacy_ws_")
        self.addCleanup(shutil.rmtree, self.root, True)
        self.addCleanup(shutil.rmtree, self.ws, True)

    def _design_job(self, fake):
        real = self.dsvc.tools_mod
        self.dsvc.tools_mod = fake
        try:
            return self.dsvc.run_design({}, dict(_LEGACY_SPEC), self.root)
        finally:
            self.dsvc.tools_mod = real

    def _optimize(self, fake, job, plan):
        real = self.dsvc.tools_mod
        self.dsvc.tools_mod = fake
        try:
            return self.dsvc.run_optimization({}, self.root, job.job_id, plan)
        finally:
            self.dsvc.tools_mod = real

    # ---- 达标：吸附后的值过仿真，最佳轮记录的是吸附值 ----------------------

    def test_snapped_value_passes_and_is_adopted(self):
        # 达标窗口 2.1~2.25 nH：原始候选 2.28 nH **不达标**，吸附到 E12 的
        # 2.2 nH 才达标 —— "达标"这一轮完全来自吸附后的值。
        fake = _LegacyFakeTools(
            self.ws, lambda v: [16.0, 18.0, 16.0] if 2.1 <= _l_nanohenry(v) <= 2.25
            else [11.0, 12.0, 11.5])
        job = self._design_job(fake)
        n_before = len(fake.writes)
        job = self._optimize(fake, job, _legacy_plan(
            [{"label": "L=2.28nH", "variables": {"L": "2.28 nH"}}],
            snap_standard_values=True, snap_tolerance_pct=10))
        opt = job.optimization
        eq_writes = fake.writes[n_before:]
        self.assertEqual(eq_writes, [{"L": "2.2 nH"}],
                         "写入 ADS 的是 E12 吸附值，书写风格（数值 单位）保留")
        self.assertEqual(len(opt["iterations"]), 1)
        record = opt["iterations"][0]
        snap = record["snap"]
        self.assertEqual(snap["series"], "E12", "系列名反映实际容差档")
        self.assertEqual(snap["tolerance_pct"], 10.0)
        self.assertAlmostEqual(snap["params"]["L"]["raw"], 2.28e-9, places=18)
        self.assertAlmostEqual(snap["params"]["L"]["std"], 2.2e-9, places=18)
        self.assertEqual(snap["params"]["L"]["value"], "2.2 nH")
        self.assertEqual(snap["changed"], ["L"])
        self.assertEqual(snap["skipped"], {})
        self.assertTrue(record["applied"]["original"] == {"L": "2.28 nH"},
                        "原始候选值随轮次留档")
        self.assertEqual(record["summary"]["verdict"], "pass", "吸附值仿真达标")
        best = opt["best"]
        self.assertTrue(best["verified_pass"] is True)
        self.assertEqual(best["applied"]["variables"], {"L": "2.2 nH"},
                         "最佳轮是吸附后实际写入并仿真的值")
        self.assertEqual(best["snap"]["series"], "E12", "吸附记录随最佳轮传递")
        # 最佳轮就是最后一轮：不再有恢复写入
        self.assertEqual(fake.writes[-1], {"L": "2.2 nH"},
                         "工作区停在与最佳轮数据集一致的吸附值上")

    def test_snap_disabled_by_default_keeps_raw_values(self):
        fake = _LegacyFakeTools(self.ws, lambda v: [16.0, 18.0, 16.0])
        job = self._design_job(fake)
        job = self._optimize(fake, job, _legacy_plan(
            [{"label": "L=2.28nH", "variables": {"L": "2.28 nH"}}]))
        self.assertEqual(fake.writes[-1], {"L": "2.28 nH"}, "不开吸附：原值写入")
        self.assertNotIn("snap", job.optimization["iterations"][0])

    # ---- 不达标：吸附值不达标时不冒充最佳，收尾恢复到真正的最佳候选 ---------

    def test_failed_snapped_round_is_not_best_and_best_is_restored(self):
        # 轮 1：2.2 nH（E12 值，原样）达标；轮 2：3.3 nH（E12 值，原样）不达标。
        # 收尾必须把轮 1 的值写回工作区（工作区与报告一致）。
        fake = _LegacyFakeTools(
            self.ws, lambda v: [16.0, 18.0, 16.0] if _l_nanohenry(v) <= 2.5
            else [11.0, 12.0, 11.5])
        job = self._design_job(fake)
        job = self._optimize(fake, job, _legacy_plan(
            [{"label": "L=2.2nH", "variables": {"L": "2.2 nH"}},
             {"label": "L=3.3nH", "variables": {"L": "3.3 nH"}}],
            max_iterations=2, snap_standard_values=True, snap_tolerance_pct=10))
        opt = job.optimization
        self.assertEqual(len(opt["iterations"]), 2)
        self.assertEqual(opt["iterations"][0]["summary"]["verdict"], "pass")
        self.assertEqual(opt["iterations"][1]["summary"]["verdict"], "fail")
        self.assertEqual(opt["iterations"][1]["snap"]["changed"], [],
                         "3.3 本就在 E12 上，吸附不改值")
        self.assertEqual(opt["best"]["n"], 1, "最佳轮是达标的那一轮")
        self.assertEqual(fake.writes[-1], {"L": "2.2 nH"},
                         "最后一轮不达标：收尾把最佳候选写回工作区")
        self.assertTrue(any("已恢复第 1 轮最佳候选" in n.get("text", "")
                            for n in job.notes), "恢复动作记进任务笔记")

    def test_restore_writes_snapped_values_of_best_round(self):
        # 轮 1：候选 2.28 nH → 吸附 2.2 nH 达标；轮 2：候选 3.42 nH → 吸附 3.3 nH
        # 不达标。收尾恢复的必须是轮 1 **吸附后**的 2.2 nH（与它的数据集一致），
        # 而不是原始候选 2.28 nH。
        fake = _LegacyFakeTools(
            self.ws, lambda v: [16.0, 18.0, 16.0] if 2.1 <= _l_nanohenry(v) <= 2.25
            else [11.0, 12.0, 11.5])
        job = self._design_job(fake)
        job = self._optimize(fake, job, _legacy_plan(
            [{"label": "L=2.28nH", "variables": {"L": "2.28 nH"}},
             {"label": "L=3.42nH", "variables": {"L": "3.42 nH"}}],
            max_iterations=2, snap_standard_values=True, snap_tolerance_pct=10))
        opt = job.optimization
        self.assertEqual(fake.writes[-3:], [{"L": "2.2 nH"}, {"L": "3.3 nH"},
                                            {"L": "2.2 nH"}],
                         "两轮写入吸附值 + 收尾恢复最佳轮的吸附值")
        self.assertEqual(opt["best"]["applied"]["variables"], {"L": "2.2 nH"})
        self.assertEqual(opt["best"]["candidate"]["variables"], {"L": "2.28 nH"})
        self.assertEqual(opt["best"]["applied"]["original"], {"L": "2.28 nH"})
        self.assertEqual(opt["iterations"][1]["snap"]["params"]["L"]["value"], "3.3 nH")

    # ---- 非 R/C/L 单位不动 --------------------------------------------------

    def test_only_rcl_units_are_snapped(self):
        dsvc = self.dsvc
        values = {"L1": "2.28 nH", "R1": "123 Ohm", "C1": "7.3 pF",
                  "W1": "12.34 um", "f0": "2.45 GHz", "K": "2.5",
                  "Ib": "1.234 mA", "Len": "0.025", "phi": "30 deg"}
        snapped, info = dsvc._snap_variables(dict(values), 5.0)   # E24
        self.assertEqual(snapped, {
            "L1": "2.2 nH",     # E24：2.28 → 2.2（2.2 比 2.4 近）
            "R1": "120 Ohm",    # E24 有 120
            "C1": "7.5 pF",     # E24：7.3 → 7.5（比 6.8 近）
            "W1": "12.34 um", "f0": "2.45 GHz", "K": "2.5",
            "Ib": "1.234 mA", "Len": "0.025", "phi": "30 deg"},
            "只有电阻/电容/电感被吸附，长度/频率/无量纲/电流/角度原样")
        self.assertEqual(sorted(info["changed"]), ["C1", "L1", "R1"])
        self.assertEqual(sorted(info["skipped"]),
                         sorted(["W1", "f0", "K", "Ib", "Len", "phi"]))
        self.assertIn("非电阻/电容/电感单位", info["skipped"]["W1"])
        self.assertIn("无单位", info["skipped"]["K"])
        # 前缀写法与大小写：megOhm / kOhm / uF / mH 是 RCL；mA / mm / dB / ns 不是
        rcl, _ = dsvc._snap_variables(
            {"a": "1.234 megOhm", "b": "4.7kOhm", "c": "0.47uF", "d": "3.3mH"},
            10.0)
        self.assertEqual(rcl, {"a": "1.2 megOhm", "b": "4.7kOhm", "c": "0.47uF",
                               "d": "3.3mH"}, "带 SI 前缀的 RCL 值照常吸附（不改书写）")
        other, info2 = dsvc._snap_variables(
            {"i": "1.5 mA", "w": "10 mm", "g": "12 dB", "t": "5 ns", "v": "3.3 V",
             "x": "2.5 um", "p": "-3.3 pF"}, 5.0)
        self.assertEqual(other, {"i": "1.5 mA", "w": "10 mm", "g": "12 dB",
                                 "t": "5 ns", "v": "3.3 V", "x": "2.5 um",
                                 "p": "-3.3 pF"})
        self.assertEqual(sorted(info2["skipped"]), ["g", "i", "t", "v", "w", "x"])

    def test_non_rcl_variables_survive_a_real_round(self):
        fake = _LegacyFakeTools(self.ws, lambda v: [16.0, 18.0, 16.0])
        job = self._design_job(fake)
        job = self._optimize(fake, job, _legacy_plan(
            [{"label": "mixed", "variables": {"L": "2.28 nH", "W": "12.34 um",
                                              "f0": "2.45 GHz"}}],
            snap_standard_values=True))
        self.assertEqual(fake.writes[-1],
                         {"L": "2.2 nH", "W": "12.34 um", "f0": "2.45 GHz"},
                         "整轮写入：只有 L 被吸附")
        snap = job.optimization["iterations"][0]["snap"]
        self.assertEqual(sorted(snap["skipped"]), ["W", "f0"])
        self.assertEqual(snap["changed"], ["L"])

    # ---- E12 / E24 由容差可选 ------------------------------------------------

    def test_series_selected_by_tolerance(self):
        dsvc = self.dsvc
        # 2.32 nH：E12 最近是 2.2，E24 最近是 2.4，E96 本身就有 2.32
        for tolerance, want, series in ((10.0, "2.2 nH", "E12"),
                                        (5.0, "2.4 nH", "E24"),
                                        (1.0, "2.32 nH", "E96"),
                                        (20.0, "2.2 nH", "E6"),
                                        (0.1, "2.32 nH", "E192")):
            with self.subTest(tolerance=tolerance):
                snapped, info = dsvc._snap_variables({"L": "2.32 nH"}, tolerance)
                self.assertEqual(snapped["L"], want)
                self.assertEqual(info["series"], series)
                self.assertEqual(info["params"]["L"]["series"], series)
                self.assertEqual(info["tolerance_pct"], tolerance)
        # 容差落在两档之间：落到不大于它的那一档（与 rfcalc.standard_value 一致）
        self.assertEqual(dsvc._snap_variables({"L": "2.32 nH"}, 7.0)[1]["series"], "E24")
        self.assertEqual(dsvc._snap_variables({"L": "2.32 nH"}, 15.0)[1]["series"], "E12")

    def test_series_through_the_loop_e12_and_e24(self):
        for tolerance, want, series in ((10, "2.2 nH", "E12"), (5, "2.4 nH", "E24")):
            with self.subTest(tolerance=tolerance):
                fake = _LegacyFakeTools(self.ws, lambda v: [16.0, 18.0, 16.0])
                job = self._design_job(fake)
                job = self._optimize(fake, job, _legacy_plan(
                    [{"label": "L=2.32nH", "variables": {"L": "2.32 nH"}}],
                    snap_standard_values=True, snap_tolerance_pct=tolerance))
                self.assertEqual(fake.writes[-1], {"L": want})
                snap = job.optimization["iterations"][0]["snap"]
                self.assertEqual((snap["series"], snap["tolerance_pct"]),
                                 (series, float(tolerance)))

    def test_bad_values_are_skipped_not_fatal(self):
        dsvc = self.dsvc
        snapped, info = dsvc._snap_variables(
            {"a": "abc", "b": "", "c": "0 nH", "d": "2.2 nH"}, 5.0)
        self.assertEqual(snapped["a"], "abc", "解析不了的原样保留")
        self.assertEqual(snapped["b"], "")
        self.assertIn("a", info["skipped"])
        self.assertEqual(snapped["d"], "2.2 nH")

    def test_old_loop_schema_declares_snap(self):
        entry = next(t for t in tools.TOOLS
                     if t["function"]["name"] == "run_design_optimization")
        props = entry["function"]["parameters"]["properties"]
        self.assertIn("boolean", props["snap_standard_values"]["type"])
        self.assertEqual(props["snap_tolerance_pct"]["type"], "number")
        text = props["snap_tolerance_pct"]["description"]
        for token in ("E192", "E96", "E24", "E12", "E6", "IEC 60063"):
            self.assertIn(token, text, f"容差→系列的映射必须写清（缺 {token}）")
        self.assertIn("电阻/电容/电感", props["snap_standard_values"]["description"],
                      "必须写明只吸附 RCL 类单位")


if __name__ == "__main__":
    unittest.main(verbosity=2)
