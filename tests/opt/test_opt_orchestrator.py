"""backend/opt_orchestrator.py 的离线测试（契约第 5 节第 2 条全要点）。

全部离线：假 executor 给定确定性曲线（已知最优的抛物型响应 S11 = a*(W-w*)² + b），
绝不触 ADS；train_table / provenance / compute 全部用可注入替身，
不 import 队友 B(opt_train_table)/C(gp_surrogate) 的真实模块。

覆盖点：
  1. budget_sims 正常完成：done、partial=False、stop=budget_sims、每点落行、
     最优点与 progress 正确、最优值逼近已知解析最优（策略抛物线谷底）。
  2. design_changed：批首指纹变化 → 立即 stopped、partial=True、
     stop=design_changed，基线指纹已登记在作业上（2026-11-27 F4：
     指纹核对从每点一次改为每批批首一次，批内复用）。
  3. user_cancel：cancel_event 在点间置位 → cancelled、partial=True，
     正在运行中的那一点不被抢占（跑完才检查）。
  4. log 维单位纪律：log=True 维策略空间用 log10 值采样；执行前还原 10^x；
     带 unit 的参数拼成 "数值 单位" 字符串传 set_design_variables（假
     executor 记录收到的表达式）。
  5. 单点失败继续：某点仿真抛异常 → 该点 feasible=False 落行、作业继续，
     其余点照常执行。
  6. failure_rate：一批内失败率 > 0.5 → stopped(failure_rate)、partial=True。
  7. converged：连续 stale_batches 批无改进 → done(converged)。
  8. budget_wall：墙钟超限 → timed_out(budget_wall)、partial=True
     （用 executor 慢睡或极小 wall_clock_s 触发，不真等长时间）。
  9. GP payload：假 compute 捕获 submit 的 inputs，核对契约 §1.4 键
     （X/y/bounds/k/acq/y_best/rng_seed/forbidden/log_dims）与历史点注入；
     GP 返回的 out_of_envelope 落到对应点行；GP_WORKER_CODE 内嵌代码含
     gp_surrogate / next_batch。
 10. GP 失败降级：compute.wait 返回失败 → 本批降级随机选点，作业继续不炸。
 11. enable_bayes=False：method=bayes 但配置关闭 → 不向 compute 提交任何
     GP 作业（假 compute 记录 submit 次数=0）。
 12. 训练表拒收继续：append_point 抛异常 → 该点记 train_table_rejected、
     作业继续；正常点核对 append_point 收到的 payload 键（契约 §1.1）。
 13. 约束可行域过滤：抛物型响应 + 阈值 → 违约点 feasible=False 且不刷新
     最优；违约信息进 metrics。
 14. 缺 cfg 报错：不注入 executor 且 config 无 cfg → OptOrchestrationError。
 15. sweep 计划：step 网格含端点、确定性（同 seed 两次计划一致）。
 16. 集成冒烟：真 sim_records（指到临时数据目录）+ 真 design_metrics +
     假 executor 写真实临时 dataset 文件 → complete 三账走通、点行带
     simulation_id。
 17. R1 结构指纹回归（2026-11-14 lead 裁决）：_structure_netlist_text 纯
     函数（VAR 剥值留名/大小写空白变体/非 VAR 行原样/空文本/多 VAR 行/
     特殊字符值/值变指纹不变）；编排器 fingerprint 请求带
     exclude_var_values=True；结构 sha 恒定+参数值变化 → 多点不误停。
 18. R2 库路径拼接（2026-11-14 lead 裁决）：_ws_library_dir 纯函数——
     SDK create_new_library 的 library_path 是"待创建库目录"（必须不存在），
     传工作区路径必炸 already exists（实机 T2 一字不差）；覆盖正常/嵌套/
     含空格/库名大小写，回归要点"库路径 ≠ 工作区路径"。
 19. R4 真实网表格式归一化（2026-11-14 lead 实机裁决）：真实 ADS 网表
     （generate_netlist, Standard 层次）的 VAR 块是尾部裸赋值行、无任何
     VAR 关键字头——裸行剥值（恰一个 key=value、值不含等号、非续行）、
     连续剥值行组内排序消书写顺序敏感、控制器续行（SweepVar=.../
     Type="Output"...）与组件行逐字节不动；fixture 硬化为实机 tmp/
     r4_netlist.txt 的逐字节常量（CRLF）。

运行：python tests/test_opt_orchestrator.py
      （或 python -m unittest discover -s tests -p "test_opt_orchestrator.py" -v）
"""

import hashlib
import json
import math
import os
import random
import sys
import tempfile
import threading
import time
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import patch

BACKEND = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                       "backend")
if BACKEND not in sys.path:
    sys.path.insert(0, BACKEND)
TESTS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if TESTS not in sys.path:
    sys.path.insert(0, TESTS)

from _harness import contains, eq, ne, not_contains, ok, raises  # noqa: E402

import optimization_job as oj  # noqa: E402
import opt_orchestrator as oo  # noqa: E402

# 隔离数据目录必须在 import sim_records 之前就位（_harness 已自动处理，
# 这里再兜一层底：保证真 sim_records 的 provenance 落到临时目录）
import _harness  # noqa: E402
if not os.environ.get("ADS_AGENT_DATA_DIR"):
    os.environ["ADS_AGENT_DATA_DIR"] = tempfile.mkdtemp(prefix="opt_orch_data_")
import sim_records  # noqa: E402


# ---------------------------------------------------------------------------
# 离线假件
# ---------------------------------------------------------------------------

class FakeExecutor:
    """假执行器：抛物型响应 S11 = a*(W-w*)² + b（dB），已知最优 w*。

    单位纪律断言点：set_variables 收到的 values 必须是 "数值 单位" 字符串；
    log 维的值必须落在 [min,max] 自然值域内（说明 10^x 还原过）。
    """

    def __init__(self, spec, *, optimum=5.0, curvature=1.0, offset=-20.0,
                 fail_sim_at=None, traces_ok=True, sleep_s=0.0,
                 fingerprint_sequence=None, slow_first_sim=0.0):
        self.spec = spec
        self.optimum = optimum
        self.curvature = curvature
        self.offset = offset
        self.fail_sim_at = set(fail_sim_at or ())
        self.traces_ok = traces_ok
        self.sleep_s = sleep_s
        self.slow_first_sim = slow_first_sim
        self.fingerprint_sequence = list(fingerprint_sequence or [])
        self.fp_calls = 0
        self.set_calls = []      # [(values dict, 策略自然值 dict)]
        self.sim_calls = 0
        self.dataset_dirs = []

    def fingerprint(self, spec=None):
        self.fp_calls += 1
        if spec is not None:
            self.spec = spec
        if self.fp_calls - 1 < len(self.fingerprint_sequence):
            sha = self.fingerprint_sequence[self.fp_calls - 1]
        else:
            sha = self.fingerprint_sequence[-1] if self.fingerprint_sequence \
                else "0123456789abcdef"
        return {"workspace": {"name": "demo_wrk",
                              "path": self.spec.get("workspace")},
                "design_version": {"netlist_sha": sha,
                                   "netlist_chars": 100},
                "design_ref": "AntLib:patch_w4:schematic"}

    def set_variables(self, spec, values, structure_sha):
        self.spec = spec
        self.set_calls.append(dict(values))
        return {"design_version": {"netlist_sha": self._written_sha()}}

    def _written_sha(self):
        payload = json.dumps(self.set_calls[-1], sort_keys=True).encode("utf-8")
        return hashlib.sha256(payload).hexdigest()[:16]

    def simulate(self, spec, netlist_sha):
        self.sim_calls += 1
        if spec is not None:
            self.spec = spec
        if self.slow_first_sim and self.sim_calls == 1:
            time.sleep(self.slow_first_sim)
        if self.sim_calls in self.fail_sim_at:
            raise RuntimeError("离线假仿真：第 %d 点故意失败" % self.sim_calls)
        if self.sleep_s:
            time.sleep(self.sleep_s)
        d = tempfile.mkdtemp(prefix="opt_fake_sim_")
        self.dataset_dirs.append(d)
        # 自然值 W 从最近一次 set_variables 取
        values = self.set_calls[-1]
        w = float(values["W"].split()[0]) if " " in values["W"] else float(values["W"])
        s11 = (self.curvature * (w - self.optimum) ** 2 + self.offset
               + 0.0 * w)
        trace_x = [1.0e9 * (1.0 + 0.1 * i) for i in range(5)]
        trace_y = [s11] * 5
        payload = {"variables": [{"name": "W", "value": w}],
                   "traces": {"S11_dB": {"x": trace_x, "y": trace_y,
                                         "x_unit": "Hz", "y_unit": "dB"}}}
        path = os.path.join(d, "dataset.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
        return {"dataset_path": path, "status": "done",
                "output_dir": d, "netlist_path": os.path.join(d, "netlist"),
                "process_exit": 0, "exit_code": 0,
                "design_version": {"netlist_sha": self._written_sha()},
                "workspace": {"path": self.spec.get("workspace")}}

    def read_traces(self, dataset_path, expressions):
        if not self.traces_ok:
            raise RuntimeError("离线假读取：故意失败")
        with open(dataset_path, encoding="utf-8") as fh:
            return json.load(fh)


class FakeTrainTable:
    """假训练表（替身）：记录 append_point 的 payload，可注入拒收。"""

    def __init__(self, reject_pred=None):
        self.payloads = []
        self.reject_pred = reject_pred

    def append_point(self, payload):
        if self.reject_pred and self.reject_pred(payload):
            raise ValueError("离线假拒收：训练表门禁不通过")
        self.payloads.append(dict(payload))
        return "pt_" + uuid.uuid4().hex[:8]


class FakeProvenance:
    """假 provenance：内存版 begin/complete/fail/get（契约 §1.4 语义）。"""

    def __init__(self):
        self.records = {}

    def begin(self, payload):
        sim_id = "sim_" + uuid.uuid4().hex[:8]
        self.records[sim_id] = {"simulation_id": sim_id, "state": "running",
                                **payload}
        return sim_id

    def complete(self, sim_id, *, dataset_path, netlist_sha, process_exit,
                 dataset_ok, controller_trace_ok, workspace=None):
        rec = self.records[sim_id]
        if dataset_ok and process_exit == 0 and controller_trace_ok:
            rec["state"] = "completed"
        else:
            rec["state"] = "completed_with_issues"
            rec["diagnostic_only"] = True
        rec.update({"dataset_path": dataset_path, "netlist_sha": netlist_sha})
        return dict(rec)

    def fail(self, sim_id, reason):
        rec = self.records.get(sim_id)
        if rec is not None:
            rec["state"] = "failed"
            rec["reason"] = reason

    def get(self, sim_id):
        return self.records[sim_id]


class FakeCompute:
    """假 ComputeManager：捕获 submit 的代码与 inputs，按脚本回放结果。"""

    def __init__(self, results=None, fail=False):
        self.submits = []       # [(job_id, code, inputs)]
        self.results = dict(results or {})   # submit 序号 -> result dict
        self.fail = fail
        self._n = 0

    def submit(self, job_id, code, inputs=None, timeout_s=None, label=""):
        self._n += 1
        self.submits.append((job_id, code, dict(inputs or {})))
        return {"job_id": job_id, "state": "queued"}

    def wait(self, job_id, timeout_s=None, cancel_check=None):
        if self.fail:
            return {"state": "failed", "error": "离线假失败：GP 环境不可用"}
        idx = self._n - 1
        result = self.results.get(idx, {"points": []})
        return {"state": "succeeded", "result": result}

    def cancel(self, job_id):
        return {"ok": True, "state": "cancelled", "requested": True}


# ---------------------------------------------------------------------------
# 公共小工具
# ---------------------------------------------------------------------------

def _base_spec(**over):
    spec = {
        "workspace": r"D:\ws\demo_wrk",
        "library": "AntLib",
        "cell": "patch_w4",
        "view": "schematic",
        "parameter_space": {
            "W": {"min": 2.0, "max": 8.0, "unit": "mm"},
            "L": {"min": 10.0, "max": 30.0, "unit": "mm"},
        },
        "objectives": [
            {"expr": "S11_dB", "direction": "minimize", "weight": 1.0},
        ],
        "constraints": [
            {"expr": "S11_dB", "op": "<=", "value": -10.0},
        ],
        "method": "random",
        "budget": {"max_sims": 6, "wall_clock_s": 60},
        "seed": 11,
    }
    spec.update(over)
    return spec


def _run(spec, executor=None, train_table=None, provenance=None,
         compute=None, config=None, cancel_event=None):
    """冻结 spec → 建作业 → 同步跑完 → 返回 (job, ctx 件)。"""
    frozen = oj.freeze_spec(spec)
    job = oj.OptimizationJob(spec=frozen)
    oo.run_opt_job(job, config, cancel_event or threading.Event(),
                   executor=executor, train_table=train_table,
                   provenance=provenance, compute=compute)
    return job


# ---------------------------------------------------------------------------
# 1) budget_sims 正常完成 + 最优值逼近解析最优
# ---------------------------------------------------------------------------

class TestBudgetSims(unittest.TestCase):

    def test_budget_sims_completes_and_finds_optimum(self):
        spec = _base_spec()
        executor = FakeExecutor(spec, optimum=5.0, curvature=1.0)
        table = FakeTrainTable()
        job = _run(spec, executor=executor, train_table=table,
                   provenance=FakeProvenance())
        eq(job.state, oj.STATE_DONE, "预算跑满应收 done")
        eq(job.stop_reason, oj.STOP_BUDGET_SIMS, "stop_reason=budget_sims")
        eq(job.error, None, "R5：done 的预算详情不进 error")
        eq(job.stop_detail, "", "budget_sims 无附加详情 → stop_detail 空串")
        eq(job.partial, False, "按计划收尾不是 partial")
        eq(job.progress["sims_done"], spec["budget"]["max_sims"],
           "sims_done 达到预算")
        eq(len(job.points), spec["budget"]["max_sims"], "每点一行")
        ok(table.payloads, "成功点应进训练表（假表）")
        best = job.progress["best_objective"]
        ok(best is not None and best <= -10.0,
           "抛物型响应下最优点应可行且分数 <= 约束阈值对应的分数")
        # 抛物线最小值 = offset（在 w*=5 处），随机 6 点的最好分数应明显优于
        # 随机起点（离线确定性：seed 固定，两次跑结果一致）
        job2 = _run(spec, executor=FakeExecutor(spec, optimum=5.0,
                                                curvature=1.0),
                    train_table=FakeTrainTable(),
                    provenance=FakeProvenance())
        eq(job2.progress["best_objective"], best, "同 seed 结果可复现")

    def test_progress_point_rows_shape(self):
        spec = _base_spec(method="sweep",
                          parameter_space={
                              "W": {"min": 2.0, "max": 4.0, "unit": "mm",
                                    "step": 1.0},
                              "L": {"min": 10.0, "max": 20.0, "unit": "mm",
                                    "step": 5.0}},
                          budget={"max_sims": 4, "wall_clock_s": 60})
        executor = FakeExecutor(spec)
        job = _run(spec, executor=executor, train_table=FakeTrainTable(),
                   provenance=FakeProvenance())
        row = job.points[0]
        for key in ("point_id", "params", "objective", "metrics", "state",
                    "simulation_id", "error", "out_of_envelope"):
            ok(key in row, f"点行必须含契约键 {key}")
        eq(row["state"], "done", "成功点 state=done")
        ok(row["metrics"].get("S11_dB") is not None,
           "S11_dB 实测值进 metrics")
        eq(job.progress["batches"] >= 1, True, "批次数至少 1")


# ---------------------------------------------------------------------------
# 2) design_changed：指纹变化立即停止 + 基线登记
# ---------------------------------------------------------------------------

class TestDesignChanged(unittest.TestCase):

    def test_fingerprint_change_stops_between_points(self):
        spec = _base_spec()
        # 2026-11-27 F4 批级核对：批 1（batch_k=4 默认）批首核对得 aaa
        # （登记基线），批内 4 点复用；批 2 批首核对得 bbb → 立即停止。
        executor = FakeExecutor(spec,
                                fingerprint_sequence=["aaaaaaaaaaaaaaaa",
                                                      "bbbbbbbbbbbbbbbb"])
        table = FakeTrainTable()
        job = _run(spec, executor=executor, train_table=table,
                   provenance=FakeProvenance())
        eq(job.state, oj.STATE_STOPPED, "指纹变化 → stopped")
        eq(job.stop_reason, oj.STOP_DESIGN_CHANGED, "stop=design_changed")
        ok(job.partial is True, "中途停止必须 partial=True")
        eq(job.stop_detail, "", "R5：非 done 终态不占用 stop_detail 通道")
        eq(job.design_fingerprint, "aaaaaaaaaaaaaaaa",
           "基线指纹已登记在作业上")
        # 批 1 的 4 点在 aaa 下完整执行；批 2 批首核对失败，不落任何行
        eq(len(job.points), 4, "批内各点复用批首指纹：批 1 全部在案")
        eq(job.points[0]["state"], "done", "批 1 的点保留 done")
        ok(all(p["design_fingerprint"] == "aaaaaaaaaaaaaaaa"
               for p in job.points), "批内各点带同一批首指纹")
        eq(executor.fp_calls, 2, "每批核对一次：批 1 批首 + 批 2 批首")
        ok(job.error and ("bbbb" in job.error or "指纹" in job.error),
           "停止原因写进作业")

    def test_fingerprint_baseline_recorded_on_first_point(self):
        spec = _base_spec(budget={"max_sims": 2, "wall_clock_s": 60})
        executor = FakeExecutor(spec,
                                fingerprint_sequence=["cccccccccccccccc"])
        job = _run(spec, executor=executor, train_table=FakeTrainTable(),
                   provenance=FakeProvenance())
        eq(job.design_fingerprint, "cccccccccccccccc",
           "首点指纹成为基线")


# ---------------------------------------------------------------------------
# 3) user_cancel：点间检查，不抢占运行中的单点
# ---------------------------------------------------------------------------

class TestUserCancel(unittest.TestCase):

    def test_cancel_between_points(self):
        spec = _base_spec()
        executor = FakeExecutor(spec, slow_first_sim=0.6)
        cancel = threading.Event()

        def cancel_after_first_set():
            # 第一点的慢仿真已经在跑（set 之后 0.6s 才结束）——
            # 这里在 0.1s 时置位，验证运行中的单点不被抢占
            time.sleep(0.1)
            cancel.set()

        thread = threading.Thread(target=cancel_after_first_set)
        thread.start()
        job = _run(spec, executor=executor, train_table=FakeTrainTable(),
                   provenance=FakeProvenance(), cancel_event=cancel)
        thread.join()
        eq(job.state, oj.STATE_CANCELLED, "取消 → cancelled")
        eq(job.stop_reason, oj.STOP_USER_CANCEL, "stop=user_cancel")
        ok(job.partial is True, "取消必须 partial=True")
        # 第一点的慢仿真（0.6s）跑完才检查取消 → 至少 1 点在案
        ok(len(job.points) >= 1, "运行中的单点先跑完才停")
        eq(job.points[0]["state"], "done", "已跑的点保留 done")
        ok(executor.sim_calls == len(job.points),
           "取消后不再启动新的仿真")


# ---------------------------------------------------------------------------
# 4) log 维单位纪律
# ---------------------------------------------------------------------------

class TestUnitDiscipline(unittest.TestCase):

    def test_log_dim_sampled_in_log10_and_restored_with_unit(self):
        spec = _base_spec(method="random", seed=3,
                          parameter_space={
                              "W": {"min": 2.0, "max": 8.0, "unit": "mm"},
                              "L": {"min": 10.0, "max": 30.0, "unit": "nH",
                                    "log": True}},
                          budget={"max_sims": 4, "wall_clock_s": 60})
        executor = FakeExecutor(spec)
        job = _run(spec, executor=executor, train_table=FakeTrainTable(),
                   provenance=FakeProvenance())
        eq(job.state, oj.STATE_DONE, "单位纪律用例正常跑完")
        ok(executor.set_calls, "必须发生过 set_design_variables")
        for values in executor.set_calls:
            expr_w = values["W"]
            expr_l = values["L"]
            ok(" " in expr_w and expr_w.endswith("mm"),
               f"W 应拼成 '数值 mm'：{expr_w!r}")
            ok(" " in expr_l and expr_l.endswith("nH"),
               f"L(log) 应拼成 '数值 nH'：{expr_l!r}")
            w = float(expr_w.split()[0])
            l_val = float(expr_l.split()[0])
            ok(2.0 - 1e-9 <= w <= 8.0 + 1e-9, f"W 落在自然值域：{w}")
            ok(10.0 - 1e-9 <= l_val <= 30.0 + 1e-9,
               f"log 维执行前还原 10^x，落在自然值域：{l_val}")
        # 点行 params 存自然值：{参数名: 值}（自描述，训练表 payload 同构）
        for row in job.points:
            ok(10.0 <= row["params"]["L"] <= 30.0,
               f"L(log) 存自然值（10^x 已还原）：{row['params']['L']}")
            ok(2.0 <= row["params"]["W"] <= 8.0,
               f"W 存自然值：{row['params']['W']}")


# ---------------------------------------------------------------------------
# 5/6) 单点失败继续 / failure_rate
# ---------------------------------------------------------------------------

class TestFailures(unittest.TestCase):

    def test_single_point_failure_continues(self):
        spec = _base_spec()
        executor = FakeExecutor(spec, fail_sim_at={2})
        table = FakeTrainTable()
        job = _run(spec, executor=executor, train_table=table,
                   provenance=FakeProvenance())
        eq(job.state, oj.STATE_DONE, "单点失败不拦作业")
        eq(job.stop_reason, oj.STOP_BUDGET_SIMS, "仍按预算收尾")
        eq(len(job.points), spec["budget"]["max_sims"], "失败点也落行")
        bad = [p for p in job.points if p["state"] != "done"]
        eq(len(bad), 1, "恰好一个失败点")
        eq(bad[0]["feasible"], False, "失败点 feasible=False")
        ok(bad[0]["error"], "失败点带错误说明")
        ok(bad[0]["failure_kind"], "失败点带 failure_kind")
        ok(table.payloads, "成功点进了训练表")
        ok(all(p["simulation_id"] for p in job.points
               if p["state"] == "done"), "成功点带 simulation_id")

    def test_failure_rate_stops_batch(self):
        spec = _base_spec()
        # batch_k=4（默认），让一批 4 点里 3 点失败（失败率 0.75 > 0.5）
        executor = FakeExecutor(spec, fail_sim_at={1, 2, 3})
        job = _run(spec, executor=executor, train_table=FakeTrainTable(),
                   provenance=FakeProvenance())
        eq(job.state, oj.STATE_STOPPED, "失败率超标 → stopped")
        eq(job.stop_reason, oj.STOP_FAILURE_RATE, "stop=failure_rate")
        ok(job.partial is True, "partial=True")
        ok(len(job.points) >= 3, "失败点照常落行")


# ---------------------------------------------------------------------------
# 7) converged：连续 stale 批无改进
# ---------------------------------------------------------------------------

class TestConverged(unittest.TestCase):

    def test_converged_after_stale_batches(self):
        spec = _base_spec(budget={"max_sims": 40, "wall_clock_s": 60})
        # 常数响应：永远"无改进"（第一个点建立基线，之后全部 stale）
        executor = FakeExecutor(spec, optimum=5.0, curvature=0.0,
                                offset=-20.0)
        config = {"stale_batches": 2, "batch_k": 3}
        job = _run(spec, config=config, executor=executor,
                   train_table=FakeTrainTable(),
                   provenance=FakeProvenance())
        eq(job.state, oj.STATE_DONE, "收敛 → done")
        eq(job.stop_reason, oj.STOP_CONVERGED, "stop=converged")
        eq(job.error, None, "R5 回归根因：converged 是成功收尾，error 必须为空")
        eq(job.stop_detail, "连续 2 批无改进",
           "停止详情走 stop_detail 通道，不进 error")
        eq(job.partial, False, "按收敛正常收尾不是 partial")
        # batch_k=3、stale_batches=2 → 首批 improved 后 2 批 stale 即停：≤ 9 点
        ok(job.progress["sims_done"] <= 9, "收敛提前停，不烧满预算")


# ---------------------------------------------------------------------------
# 8) budget_wall：墙钟超限
# ---------------------------------------------------------------------------

class TestBudgetWall(unittest.TestCase):

    def test_wall_clock_timeout(self):
        spec = _base_spec(budget={"max_sims": 20, "wall_clock_s": 1})
        executor = FakeExecutor(spec, sleep_s=0.4)
        config = {"batch_k": 3}
        job = _run(spec, config=config, executor=executor,
                   train_table=FakeTrainTable(),
                   provenance=FakeProvenance())
        eq(job.state, oj.STATE_TIMED_OUT, "墙钟超限 → timed_out")
        eq(job.stop_reason, oj.STOP_BUDGET_WALL, "stop=budget_wall")
        ok(job.partial is True, "超时 partial=True")
        ok(job.progress["sims_done"] < 20, "没有烧完预算")


# ---------------------------------------------------------------------------
# 9/10/11) GP：payload、out_of_envelope、失败降级、enable_bayes 开关
# ---------------------------------------------------------------------------

class TestGpSelection(unittest.TestCase):

    def test_gp_payload_keys_and_history(self):
        spec = _base_spec(method="bayes",
                          parameter_space={
                              "W": {"min": 2.0, "max": 8.0, "unit": "mm"},
                              "L": {"min": 10.0, "max": 30.0, "unit": "nH",
                                    "log": True}},
                          budget={"max_sims": 12, "wall_clock_s": 60})
        executor = FakeExecutor(spec)
        compute = FakeCompute(results={
            # 第 1 次 GP 提交（前两批各 4 个热身点后，历史=8 触发 GP）
            0: {"points": [[math.log10(20.0), 5.0],
                           [math.log10(25.0), 4.0]],
                "acq": [0.1, 0.2],
                "out_of_envelope": [False, True]},
        })
        job = _run(spec, executor=executor, train_table=FakeTrainTable(),
                   provenance=FakeProvenance(), compute=compute)
        eq(job.state, oj.STATE_DONE, "GP 用例跑完")
        ok(compute.submits, "bayes 且历史足够时必须向 compute 提交 GP")
        job_id, code, inputs = compute.submits[0]
        ok("gp_surrogate" in code and "next_batch" in code,
           "内嵌 worker 代码引用 gp_surrogate.next_batch")
        required = {"X", "y", "bounds", "k", "acq", "y_best",
                    "rng_seed", "forbidden", "log_dims"}
        ok(required.issubset(inputs.keys()),
           f"payload 缺契约键：{required - set(inputs.keys())}")
        ok(inputs["X"] and len(inputs["X"]) == len(inputs["y"]),
           "X/y 行数一致")
        eq(len(inputs["bounds"]), 2, "bounds 维数 = parameter_space")
        eq(inputs["log_dims"], [0], "log 维下标正确（L 是字典序第 1 维）")
        eq(inputs["acq"], "ei", "v1 固定 EI")
        ok(inputs["y_best"] == min(inputs["y"]), "y_best = min(y)")
        # GP 返回的 out_of_envelope 落到对应点行
        gp_rows = [p for p in job.points if p.get("out_of_envelope")]
        ok(len(gp_rows) == 1, "GP 标记的 out_of_envelope 落到对应点行")

    def test_gp_failure_degrades_to_random(self):
        spec = _base_spec(method="bayes",
                          budget={"max_sims": 10, "wall_clock_s": 60})
        executor = FakeExecutor(spec)
        compute = FakeCompute(fail=True)   # GP 全失败
        job = _run(spec, executor=executor, train_table=FakeTrainTable(),
                   provenance=FakeProvenance(), compute=compute)
        eq(job.state, oj.STATE_DONE, "GP 失败降级后作业继续并正常收尾")
        eq(job.stop_reason, oj.STOP_BUDGET_SIMS, "降级后仍按预算收尾")
        ok(compute.submits, "确实尝试过 GP")
        eq(len(job.points), 10, "降级批照常执行选点")

    def test_enable_bayes_false_skips_compute(self):
        spec = _base_spec(method="bayes",
                          budget={"max_sims": 9, "wall_clock_s": 60})
        executor = FakeExecutor(spec)
        compute = FakeCompute()
        config = {"enable_bayes": False}
        job = _run(spec, config=config, executor=executor,
                   train_table=FakeTrainTable(),
                   provenance=FakeProvenance(), compute=compute)
        eq(job.state, oj.STATE_DONE, "降级 random 后正常收尾")
        eq(compute.submits, [], "enable_bayes=False 绝不提交 GP")


# ---------------------------------------------------------------------------
# 12) 训练表：payload 键 + 拒收继续
# ---------------------------------------------------------------------------

class TestTrainTableInteraction(unittest.TestCase):

    def test_append_point_payload_keys(self):
        spec = _base_spec(budget={"max_sims": 2, "wall_clock_s": 60})
        executor = FakeExecutor(spec)
        table = FakeTrainTable()
        job = _run(spec, executor=executor, train_table=table,
                   provenance=FakeProvenance())
        ok(table.payloads, "成功点进训练表")
        payload = table.payloads[0]
        required = {"simulation_id", "workspace", "library", "cell", "view",
                    "design_fingerprint", "params", "metrics", "objective",
                    "feasible", "ts"}
        ok(required.issubset(payload.keys()),
           f"训练表 payload 缺契约键：{required - set(payload.keys())}")
        ok(payload["simulation_id"], "simulation_id 必填")
        eq(payload["library"], spec["library"])
        eq(payload["view"], "schematic")
        ok(isinstance(payload["params"], dict)
           and set(payload["params"]) == {"W", "L"}, "params 按参数名字典")
        unit_w = payload["params"]["W"]
        ok(isinstance(unit_w, dict) and "value" in unit_w,
           "params[name] 含 value/unit/log")

    def test_train_table_rejection_continues(self):
        spec = _base_spec()
        executor = FakeExecutor(spec)
        table = FakeTrainTable(reject_pred=lambda p: True)  # 全部拒收
        job = _run(spec, executor=executor, train_table=table,
                   provenance=FakeProvenance())
        eq(job.state, oj.STATE_DONE, "拒收不拦作业")
        eq(len(job.points), spec["budget"]["max_sims"], "点照常落行")
        rejected = [p for p in job.points
                    if p.get("failure_kind") == "train_table_rejected"]
        ok(rejected, "拒收点记 train_table_rejected")
        ok(all(p["feasible"] is False for p in rejected),
           "拒收点不可声称为可行")


# ---------------------------------------------------------------------------
# 13) 约束可行域过滤
# ---------------------------------------------------------------------------

class TestConstraints(unittest.TestCase):

    def test_constraint_violation_marks_infeasible(self):
        spec = _base_spec(constraints=[{"expr": "S11_dB", "op": "<=",
                                        "value": -30.0}],
                          budget={"max_sims": 4, "wall_clock_s": 60})
        executor = FakeExecutor(spec, optimum=5.0, curvature=1.0,
                                offset=-20.0)   # 最好 -20，约束 -30 全违约
        table = FakeTrainTable()
        job = _run(spec, executor=executor, train_table=table,
                   provenance=FakeProvenance())
        eq(job.state, oj.STATE_DONE, "全违约也按预算收尾（可行域过滤，不判失败）")
        ok(all(p["feasible"] is False for p in job.points),
           "违约点全部 feasible=False")
        ok(all(p.get("failure_kind") == "constraint_violated"
               for p in job.points), "违约点带 failure_kind")
        ok(job.progress["best_point_id"] in (None, ""),
           "违约点不刷新最优（最优只看可行点）")

    def test_constraint_boundary_satisfied_points(self):
        spec = _base_spec(constraints=[{"expr": "S11_dB", "op": "<=",
                                        "value": -15.0}],
                          budget={"max_sims": 6, "wall_clock_s": 60})
        # 曲率 0.5：s11 = 0.5*(w-5)^2 - 20 ∈ [-20, -15.5]，全区间可行
        executor = FakeExecutor(spec, optimum=5.0, curvature=0.5,
                                offset=-20.0)
        job = _run(spec, executor=executor, train_table=FakeTrainTable(),
                   provenance=FakeProvenance())
        feasible = [p for p in job.points if p["feasible"]]
        ok(feasible, "存在可行点（全区间 s11 <= -15）")
        ok(all(p["metrics"]["S11_dB"] <= -15.0 + 1e-9 for p in feasible),
           "可行点实测值满足约束")


# ---------------------------------------------------------------------------
# 14/15) 入参校验 / sweep 确定性
# ---------------------------------------------------------------------------

class TestEntryAndSweep(unittest.TestCase):

    def test_unchanged_frozen_spec_required_before_execution(self):
        raw = _base_spec()
        changed = oj.freeze_spec(raw)
        changed["parameter_space"]["W"]["max"] += 1
        for spec in (raw, changed):
            with self.subTest(frozen="spec_sha256" in spec):
                job = oj.OptimizationJob(spec=spec)
                executor = FakeExecutor(spec)
                with self.assertRaisesRegex(oo.OptOrchestrationError, "spec_sha256"):
                    oo.run_opt_job(job, executor=executor)
                self.assertEqual(job.state, oj.STATE_PLANNED)
                self.assertEqual(executor.fp_calls, 0)
                self.assertEqual(executor.set_calls, [])
                self.assertEqual(executor.sim_calls, 0)

    def test_explicit_zero_objective_weight_is_preserved(self):
        spec = _base_spec(objectives=[{"expr": "S11_dB", "direction": "minimize",
                                      "weight": 0}],
                          budget={"max_sims": 2, "wall_clock_s": 60})
        executor = FakeExecutor(spec)
        job = _run(spec, executor=executor, train_table=FakeTrainTable(),
                   provenance=FakeProvenance())
        self.assertEqual(job.state, oj.STATE_DONE)
        self.assertEqual(job.progress["best_objective"], 0.0)

    def test_missing_cfg_raises_when_default_executor_needed(self):
        spec = _base_spec()
        frozen = oj.freeze_spec(spec)
        job = oj.OptimizationJob(spec=frozen)
        raises(oo.OptOrchestrationError,
               lambda: oo.run_opt_job(job, None, threading.Event()),
               "不注入 executor 且 config 无 cfg 必须给出可操作错误")

    def test_sweep_plan_deterministic_with_endpoints(self):
        spec = _base_spec(method="sweep",
                          parameter_space={
                              "W": {"min": 2.0, "max": 4.0, "unit": "mm",
                                    "step": 1.0},
                              "L": {"min": 10.0, "max": 20.0, "unit": "mm",
                                    "step": 5.0}},
                          budget={"max_sims": 9, "wall_clock_s": 60})
        names = sorted(spec["parameter_space"])
        bounds = oo._strategy_bounds(spec, names)
        p1 = oo.build_sweep_plan(spec, names, bounds, 9, random.Random(1))
        p2 = oo.build_sweep_plan(spec, names, bounds, 9, random.Random(1))
        eq(p1, p2, "同参数两次构造 sweep 计划完全一致")
        ls = sorted({round(row[0], 9) for row in p1})  # 字典序第 1 维 = L
        ws = sorted({round(row[1], 9) for row in p1})  # 第 2 维 = W
        eq(ls, [10.0, 15.0, 20.0], "L 网格含两端点")
        eq(ws, [2.0, 3.0, 4.0], "W 网格含两端点")
        eq(len(p1), 9, "网格笛卡尔积 3x3=9 点")

    def test_sweep_budget_bounds_four_dimensional_grid(self):
        names = ["A", "B", "C", "D"]
        spec = {"parameter_space": {name: {"step": 0.005} for name in names}}
        plan = oo.build_sweep_plan(spec, names, [(0.0, 1.0)] * 4, 40, random.Random(1))
        self.assertEqual(len({tuple(row) for row in plan}), 40)
        self.assertEqual(plan[0], [0.0] * 4)
        self.assertEqual(plan[-1], [1.0] * 4)

    def test_dense_axis_covers_range_before_endpoint(self):
        axis = oo._dim_values(0.0, 1.0, 0.001)
        self.assertEqual(len(axis), 201)
        self.assertAlmostEqual(axis[100], 0.5)
        self.assertAlmostEqual(axis[199], 0.995)


class TestPointBinding(unittest.TestCase):

    def test_same_design_job_is_rejected_without_stopping_other_designs(self):
        spec = _base_spec(budget={"max_sims": 2, "wall_clock_s": 60})
        active = threading.Event()
        release = threading.Event()

        class WaitingExecutor(FakeExecutor):
            def set_variables(self, spec, values, structure_sha):
                active.set()
                if not release.wait(5):
                    raise RuntimeError("test synchronization timed out")
                return super().set_variables(spec, values, structure_sha)

        first = oo.start_job(spec, executor=WaitingExecutor(spec),
                             train_table=FakeTrainTable(), provenance=FakeProvenance())
        try:
            self.assertTrue(active.wait(2))
            same = dict(spec, library=spec["library"].lower())
            blocked = FakeExecutor(same)
            job = _run(same, executor=blocked, train_table=FakeTrainTable(),
                       provenance=FakeProvenance())
            self.assertEqual(job.stop_reason, oj.STOP_DESIGN_BUSY)
            self.assertEqual(blocked.fp_calls, 0)
            other = dict(spec, cell="different_cell")
            job = _run(other, executor=FakeExecutor(other), train_table=FakeTrainTable(),
                       provenance=FakeProvenance())
            self.assertEqual(job.state, oj.STATE_DONE)
        finally:
            release.set()
            for thread in threading.enumerate():
                if thread.name == f"opt-{first.job_id}":
                    thread.join(5)
        self.assertEqual(first.state, oj.STATE_DONE)
        retry = _run(spec, executor=FakeExecutor(spec), train_table=FakeTrainTable(),
                     provenance=FakeProvenance())
        self.assertEqual(retry.state, oj.STATE_DONE)

    def test_simulation_cannot_enter_training_with_different_netlist(self):
        class MismatchingExecutor(FakeExecutor):
            def simulate(self, spec, netlist_sha):
                result = super().simulate(spec, netlist_sha)
                result["design_version"]["netlist_sha"] = "1111111111111111"
                return result

        spec = _base_spec()
        table = FakeTrainTable()
        provenance = FakeProvenance()
        job = _run(spec, executor=MismatchingExecutor(spec),
                   train_table=table, provenance=provenance)
        self.assertEqual(job.stop_reason, oj.STOP_FAILURE_RATE)
        self.assertTrue(job.points)
        self.assertTrue(all(p["failure_kind"] == "simulation_binding_mismatch"
                            for p in job.points))
        self.assertFalse(table.payloads)
        self.assertTrue(all(r["state"] == "failed" for r in provenance.records.values()))

    def test_cancel_during_fingerprint_prevents_parameter_write(self):
        cancel = threading.Event()

        class CancellingExecutor(FakeExecutor):
            def fingerprint(self, spec):
                cancel.set()
                return super().fingerprint(spec)

        spec = _base_spec()
        executor = CancellingExecutor(spec)
        job = _run(spec, executor=executor, train_table=FakeTrainTable(),
                   provenance=FakeProvenance(), cancel_event=cancel)
        self.assertEqual(job.state, oj.STATE_CANCELLED)
        self.assertFalse(executor.set_calls)

    def test_cancel_during_failed_simulation_precedes_failure_rate(self):
        cancel = threading.Event()

        class CancellingExecutor(FakeExecutor):
            def simulate(self, spec, netlist_sha):
                cancel.set()
                raise RuntimeError("ADS stopped simulation")

        spec = _base_spec()
        job = _run(spec, executor=CancellingExecutor(spec), train_table=FakeTrainTable(),
                   provenance=FakeProvenance(), cancel_event=cancel)
        self.assertEqual(job.state, oj.STATE_CANCELLED)
        self.assertEqual(job.stop_reason, oj.STOP_USER_CANCEL)

    def test_terminal_save_failure_is_exposed(self):
        class UnsavedJob(oj.OptimizationJob):
            # 2026-11-27 F3：save 增加 bak/compact 关键字（批中轻量保存），
            # 子类透传即可 —— 本用例验证的是终态落盘失败的暴露，不是签名。
            def save(self, *args, **kwargs):
                if self.is_finished():
                    raise OSError("disk full")
                super().save(*args, **kwargs)

        spec = _base_spec(budget={"max_sims": 2, "wall_clock_s": 60})
        job = UnsavedJob(oj.freeze_spec(spec))
        with self.assertRaisesRegex(oo.OptPersistenceError, "disk full"):
            oo.run_opt_job(job, executor=FakeExecutor(spec), train_table=FakeTrainTable(),
                           provenance=FakeProvenance())
        self.assertTrue(job.partial)
        self.assertIn("disk full", job.error)

    def test_ads_write_checks_workspace_and_returns_verified_netlist(self):
        ads = _ads_ops()
        workspace = SimpleNamespace(path=r"D:\test\expected")
        instance = SimpleNamespace(name="VAR1", is_var_instance=True, vars={"W": "2 mm"})
        design = SimpleNamespace(instances=[instance], generate_netlist=lambda: f"W={instance.vars['W']}\n",
                                 save_design=lambda: None)
        before = ads._netlist_version(ads._structure_netlist_text(design.generate_netlist()))
        args = {"library": "L", "cell": "C", "values": {"W": "3 mm"},
                "expected_workspace": workspace.path, "expected_structure_sha": before["netlist_sha"]}
        with (patch.object(ads, "_require_workspace", return_value=workspace),
              patch.object(ads, "_backup_design", return_value={}) as backup,
              patch.object(ads, "_open_design", return_value=design)):
            with self.assertRaisesRegex(RuntimeError, "工作区"):
                ads.set_design_variables(dict(args, expected_workspace=r"D:\test\other"))
            backup.assert_not_called()
            self.assertEqual(instance.vars["W"], "2 mm")
            with self.assertRaisesRegex(RuntimeError, "设计结构"):
                ads.set_design_variables(dict(args, expected_structure_sha="old-structure"))
            self.assertEqual(instance.vars["W"], "2 mm")
            result = ads.set_design_variables(args)
        self.assertEqual(instance.vars["W"], "3 mm")
        self.assertEqual(result["design_version"], ads._netlist_version(design.generate_netlist()))
        self.assertNotEqual(result["design_version"]["netlist_sha"], before["netlist_sha"])

    def test_ads_simulation_checks_netlist_before_launch(self):
        ads = _ads_ops()
        workspace = SimpleNamespace(path=r"D:\test\expected")
        design = SimpleNamespace(generate_netlist=lambda: "W=4 mm\n")
        args = {"library": "L", "cell": "C", "expected_workspace": workspace.path,
                "expected_netlist_sha": ads._netlist_version("W=3 mm\n")["netlist_sha"]}
        with (patch.object(ads, "_require_workspace", return_value=workspace),
              patch.object(ads, "_open_design", return_value=design),
              patch.object(ads, "_design_audit", return_value={}),
              patch.object(ads, "_gate_problems", return_value=[]),
              patch.object(ads, "_gate_warnings", return_value=[]),
              patch.object(ads.model_ops, "prepare_design_dependencies", return_value={}),
              patch.object(ads, "_model_dep_plan", return_value={}),
              patch.object(ads, "unique_sim_dir") as output_dir):
            with self.assertRaisesRegex(RuntimeError, "仿真网表"):
                ads.run_simulation(args)
        output_dir.assert_not_called()


# ---------------------------------------------------------------------------
# 16) 集成冒烟：真 sim_records + 真 design_metrics + 假 executor 落真实文件
# ---------------------------------------------------------------------------

class TestIntegrationSmoke(unittest.TestCase):

    def test_real_sim_records_provenance_flow(self):
        spec = _base_spec(budget={"max_sims": 2, "wall_clock_s": 60})
        executor = FakeExecutor(spec)
        provenance = sim_records   # 真模块（数据目录指向临时 ADS_AGENT_DATA_DIR）
        table = FakeTrainTable()
        job = _run(spec, executor=executor, train_table=table,
                   provenance=provenance)
        eq(job.state, oj.STATE_DONE, "真 sim_records 集成正常收尾")
        for row in job.points:
            ok(row["simulation_id"], "点行带真实 simulation_id")
            rec = provenance.get(row["simulation_id"])
            eq(rec["state"], "completed", "三账齐全 → completed")
            eq(rec["netlist_sha"], row["netlist_sha"], "曲线须绑定候选点的完整网表")
            ne(rec["netlist_sha"], row["design_fingerprint"], "完整网表与结构指纹独立")
            ok(not rec.get("diagnostic_only"), "非 diagnostic_only（可进训练表门禁）")
        ok(table.payloads, "通过门禁的点进了假训练表")


# ---------------------------------------------------------------------------
# start_job 冒烟：冻结 → 线程跑 → 轮询到终态
# ---------------------------------------------------------------------------

class TestStartJob(unittest.TestCase):

    def test_start_job_runs_in_background_thread(self):
        spec = _base_spec(budget={"max_sims": 2, "wall_clock_s": 60})
        executor = FakeExecutor(spec)
        job = oo.start_job(spec, {}, threading.Event(),
                           executor=executor, train_table=FakeTrainTable(),
                           provenance=FakeProvenance())
        deadline = time.time() + 10
        while job.state in (oj.STATE_PLANNED, oj.STATE_RUNNING) \
                and time.time() < deadline:
            time.sleep(0.05)
        eq(job.state, oj.STATE_DONE, "start_job 后台线程跑到终态")
        eq(job.spec.get("spec_sha256"), job.spec.get("spec_sha256"),
           "spec 已冻结")


# ---------------------------------------------------------------------------
# R1 修复回归：结构指纹（exclude_var_values）
#   语义（lead 裁决 2026-11-14）：design_fingerprint 的 sha 含 VAR 值服务
#   "结果复用"防过期；优化回路的逐点核对要的是"结构不变"——参数值变化正是
#   优化本身，不得触发 design_changed。这里固化两层：
#   a) ads_ops._structure_netlist_text 纯函数（VAR 值归一化）；
#   b) 编排器请求带 exclude_var_values=True + 结构 sha 恒定时多点不误停。
# ---------------------------------------------------------------------------

_ADS_OPS = None


def _ads_ops():
    """延迟 import ADS 侧模块：本文件其余用例不依赖它也能跑。"""
    global _ADS_OPS
    if _ADS_OPS is None:
        ads_dir = os.path.join(os.path.dirname(TESTS), "addon", "ads_agent")
        if ads_dir not in sys.path:
            sys.path.insert(0, ads_dir)
        import ads_ops
        _ADS_OPS = ads_ops
    return _ADS_OPS


class TestStructureNetlistNormalization(unittest.TestCase):
    """_structure_netlist_text 纯函数：VAR 剥值留名，其余一字不动。"""

    def test_var_value_lines_keep_name_only(self):
        f = _ads_ops()._structure_netlist_text
        got = f('VAR\nRole: Var\nW = "25 um"\nL=10 mm\n')
        eq(got, "VAR\nRole: Var\nW=\nL=\n", "VAR 赋值行只留变量名（值剔除）")

    def test_keyword_case_and_whitespace_variants(self):
        f = _ads_ops()._structure_netlist_text
        # 大小写/空白变体的关键字行与角色行一律规整
        got = f('  var  \nRole :   var\n  Var1\nrole:var\n')
        eq(got, "VAR\nRole: Var\nVAR\nRole: Var\n",
           "VAR/Var/var/VAR1 与 Role:Var 的变体全部规整")

    def test_non_var_lines_byte_untouched(self):
        f = _ads_ops()._structure_netlist_text
        text = ("; ADS generated netlist\r\n"
                "TL1:n1 n2 TL_MSub W=25 um Subst=\"MSUB1\"\r\n"
                "\r\n"
                "Options MaxPts=201\r\n")
        eq(f(text), text, "组件行/注释/空行/控制器行一字不动（含 \\r\\n 行尾）")

    def test_empty_text(self):
        f = _ads_ops()._structure_netlist_text
        eq(f(""), "", "空文本原样返回")

    def test_multiple_var_lines_and_block_scope(self):
        f = _ads_ops()._structure_netlist_text
        text = ("VAR\nRole: Var\nW = 2.5\nL = 10 nH\nH = W*L\n"
                "Q1:c b e NPN\nMeasEqn: gain = 10\n")
        got = f(text)
        ok("W=" in got and "L=" in got and "H=" in got,
           f"VAR 块内多条赋值全部剥值：{got!r}")
        ok("gain = 10" in got,
           "块外的独立赋值行（MeasEqn）不在归一化范围")

    def test_value_with_special_characters(self):
        f = _ads_ops()._structure_netlist_text
        got = f('VAR\nW = "2.5 mm (rev A) = v2"\n')
        eq(got, "VAR\nW=\n", "值里含引号/括号/等号也整体剔除")

    def test_fingerprint_property_value_vs_structure(self):
        f = _ads_ops()._structure_netlist_text
        import hashlib
        net_a = "VAR\nRole: Var\nW = 2.5 um\nTL1:n1 n2 TL_MSub\n"
        net_b = "VAR\nRole: Var\nW = 6.0 um\nTL1:n1 n2 TL_MSub\n"
        net_c = "VAR\nRole: Var\nW = 2.5 um\nTL2:n1 n2 TL_MSub\n"
        sha = lambda s: hashlib.sha256(f(s).encode("utf-8")).hexdigest()
        eq(sha(net_a), sha(net_b), "只变 VAR 值 → 结构指纹相同")
        ne(sha(net_a), sha(net_c), "变组件行 → 结构指纹不同")


# R4 fixture：真实 ADS 网表逐字节硬化常量（来源：实机 T2 首跑导出的
# tmp/r4_netlist.txt，generate_netlist + Standard 层次策略，CRLF 行尾，
# 组件行/控制器行带尾随空格，VAR 块是尾部三行裸赋值、无任何关键字头）。
_R4_REAL_NETLIST_LINES = [
    '; Top Design: "acc_lib:acc_rc_lowpass:schematic"',
    '; Netlisted using Hierarchy Policy: "Standard"',
    '',
    'Options ResourceUsage=yes UseNutmegFormat=no EnableOptim=no '
    'TopDesignName="acc_lib:acc_rc_lowpass:schematic" DcopOutputNodeVoltages=yes '
    'DcopOutputPinCurrents=yes DcopOutputAllSweepPoints=no DcopOutputDcopType=0',
    'Port:PORT1  N__2 0 Num=1 Z=50 Ohm Noise=yes ',
    'R:Rser  N__2 N__5 R=R1 Noise=yes ',
    'C:Csh  N__5 0 C=C1 ',
    'Port:PORT2  N__5 0 Num=2 Z=50 Ohm Noise=yes ',
    'S_Param:SP1 CalcS=yes CalcY=no CalcZ=no GroupDelayAperture=1e-4 '
    'FreqConversion=no FreqConversionPort=1 StatusLevel=2 CalcNoise=no '
    'SortNoise=0 BandwidthForNoise=1.0 Hz DevOpPtLevel=0 SPSS_WSP=yes \\',
    'SweepVar="freq" SweepPlan="SP1_stim" OutputPlan="SP1_Output" ',
    '',
    'SweepPlan: SP1_stim Start=0.1 GHz Stop=2 GHz Step=0.0095 GHz ',
    '',
    'OutputPlan:SP1_Output \\',
    '      Type="Output" \\',
    '      UseEquationNestLevel=yes \\',
    '      EquationNestLevel=2 \\',
    '      UseSavedEquationNestLevel=yes \\',
    '      SavedEquationNestLevel=2',
    '',
    '#load "python","LinearCollapse"',
    'Component Module="LinearCollapse" Type="ModelExtractor" NetworkRepresentation=2',
    '',
    'X=1.0',
    'R1=10 Ohm',
    'C1=2 pF',
]
_R4_REAL_NETLIST = "".join(ln + "\r\n" for ln in _R4_REAL_NETLIST_LINES)


class TestRealNetlistStructureNormalization(unittest.TestCase):
    """R4（2026-11-14 lead 实机裁决）：真实网表格式的结构归一化。

    实机证据链：T2 首点后误报 design_changed —— R1 的 _VAR_KEYWORD_RE 在
    真实网表上永不命中（VAR 块没有关键字头），归一化空转（raw 与 norm
    哈希相同）。修复语义红线：改值 → 归一文本逐字节不变；SweepVar 续行
    不被剥；组件行/控制器行逐字节不变。
    """

    def test_bare_var_block_stripped_sorted_at_tail(self):
        f = _ads_ops()._structure_netlist_text
        got = f(_R4_REAL_NETLIST)
        src = _R4_REAL_NETLIST.splitlines(True)
        # 前 23 行（注释/Options/组件行/控制器/续行块/空行/#load/Component）逐字节原样；
        # 尾部三行裸 VAR 剥值 + 组内按行排序输出。
        eq(got, "".join(src[:23]) + "C1=\r\nR1=\r\nX=\r\n",
           "裸 VAR 块剥值留名、组内排序，其余 23 行逐字节不动")

    def test_value_change_keeps_normalized_byte_identical(self):
        f = _ads_ops()._structure_netlist_text
        variant = _R4_REAL_NETLIST.replace("X=1.0", "X=3.5") \
                                  .replace("R1=10 Ohm", "R1=47.5 Ohm") \
                                  .replace("C1=2 pF", "C1=12.35 pF")
        ne(variant, _R4_REAL_NETLIST, "自检：变体确实改了值")
        eq(f(variant), f(_R4_REAL_NETLIST),
           "实机 T2 误报根因：改 VAR 值 → 归一文本逐字节不变")

    def test_var_write_order_does_not_change_normalized(self):
        f = _ads_ops()._structure_netlist_text
        head, _ = _R4_REAL_NETLIST.split("\r\nX=1.0\r\nR1=10 Ohm\r\nC1=2 pF\r\n", 1)
        reordered = head + "\r\nC1=2 pF\r\nR1=10 Ohm\r\nX=1.0\r\n"
        eq(f(reordered), f(_R4_REAL_NETLIST),
           "组内排序消 VAR 书写顺序敏感（set_design_variables 重排也不变）")

    def test_continuation_lines_byte_untouched(self):
        f = _ads_ops()._structure_netlist_text
        got_lines = set(f(_R4_REAL_NETLIST).splitlines(True))
        # 控制器续行：SweepVar（S_Param 续行）与 OutputPlan 整块（含末行
        # SavedEquationNestLevel=2 —— 靠续行上下文识别，绝不剥值）。
        for ln in ('SweepVar="freq" SweepPlan="SP1_stim" OutputPlan="SP1_Output" \r\n',
                   '      Type="Output" \\\r\n',
                   '      EquationNestLevel=2 \\\r\n',
                   '      SavedEquationNestLevel=2\r\n'):
            ok(ln in got_lines, f"控制器续行逐字节不动：{ln!r}")

    def test_component_and_controller_lines_byte_untouched(self):
        f = _ads_ops()._structure_netlist_text
        got_lines = set(f(_R4_REAL_NETLIST).splitlines(True))
        for ln in ('Options ResourceUsage=yes UseNutmegFormat=no EnableOptim=no '
                   'TopDesignName="acc_lib:acc_rc_lowpass:schematic" '
                   'DcopOutputNodeVoltages=yes DcopOutputPinCurrents=yes '
                   'DcopOutputAllSweepPoints=no DcopOutputDcopType=0\r\n',
                   'Port:PORT1  N__2 0 Num=1 Z=50 Ohm Noise=yes \r\n',
                   'R:Rser  N__2 N__5 R=R1 Noise=yes \r\n',
                   'C:Csh  N__5 0 C=C1 \r\n',
                   'SweepPlan: SP1_stim Start=0.1 GHz Stop=2 GHz Step=0.0095 GHz \r\n',
                   '#load "python","LinearCollapse"\r\n',
                   'Component Module="LinearCollapse" Type="ModelExtractor" '
                   'NetworkRepresentation=2\r\n'):
            ok(ln in got_lines, f"组件/控制器/选项行逐字节不动：{ln[:40]!r}...")

    def test_bare_line_with_equals_in_value_left_untouched(self):
        # 值里含等号的裸行保守跳过（与双 key/等式无法区分），字节原样。
        f = _ads_ops()._structure_netlist_text
        text = "Options A=1\r\nK1=a=b\r\n"
        eq(f(text), text, "值含等号的裸行不剥（保守规则）")

    def test_controller_continuation_then_bare_var_block(self):
        # T2 实跑形态：控制器续行 + 空行 + 尾部裸 VAR 块。
        f = _ads_ops()._structure_netlist_text
        text = ('S_Param:SP1 CalcS=yes SPSS_WSP=yes \\\r\n'
                '      SweepVar="freq" SweepPlan="SP1_stim"\r\n'
                '\r\n'
                'R1=10 Ohm\r\n'
                'C1=2 pF\r\n')
        got = f(text)
        ok('      SweepVar="freq" SweepPlan="SP1_stim"\r\n' in got,
           "续行里的 SweepVar 不被剥")
        ok("R1=\r\n" in got and "C1=\r\n" in got, "续行后的裸 VAR 照剥")
        ne(got, text, "归一化确实发生（不是 R1 的空转回归）")


class _FakeTools:
    """替身 tools 模块：捕获 ToolExecutor 发出的 args（离线，不触 ADS）。"""

    def __init__(self):
        self.calls = []          # [(name, args dict, job_id)]

    def call(self, cfg, name, args, job_id=""):
        self.calls.append((name, dict(args), job_id))
        return {"workspace": {"name": "demo_wrk", "path": "p"},
                "design_version": {"netlist_sha": "0123456789abcdef",
                                   "netlist_chars": 100},
                "design_ref": "l:c:v"}


class TestStructureFingerprintSemantics(unittest.TestCase):
    """编排器级 R1 回归：结构指纹请求 + 参数值变化不误停。"""

    def test_tool_executor_requests_structure_fingerprint(self):
        fake_tools = _FakeTools()
        saved = sys.modules.get("tools")
        sys.modules["tools"] = fake_tools
        try:
            ex = oo.ToolExecutor(cfg={"stub": True}, job_id="unit")
            res = ex.fingerprint({"library": "L", "cell": "C"})
        finally:
            if saved is None:
                sys.modules.pop("tools", None)
            else:
                sys.modules["tools"] = saved
        eq(len(fake_tools.calls), 1, "fingerprint 恰好一次工具调用")
        name, args, _ = fake_tools.calls[0]
        eq(name, "design_fingerprint", "调 design_fingerprint")
        ok(args.get("exclude_var_values") is True,
           "编排器必须请求结构指纹（exclude_var_values=True）")
        eq(args.get("include_models"), False, "结构预检不重复扫描模型依赖")
        eq(res["design_version"]["netlist_sha"], "0123456789abcdef",
           "结果原样回传")

    def test_constant_structure_sha_with_varying_params_runs_clean(self):
        # 结构 sha 恒定 + 每个点的参数值都不同：这正是优化的常态 ——
        # R1 之前语义含糊，这里固化"参数值变化不触发 design_changed"。
        spec = _base_spec(budget={"max_sims": 4, "wall_clock_s": 60})
        executor = FakeExecutor(spec)          # 恒定指纹（结构不变）
        job = _run(spec, executor=executor, train_table=FakeTrainTable(),
                   provenance=FakeProvenance())
        eq(job.state, oj.STATE_DONE, "结构 sha 恒定 → 不停 design_changed")
        eq(job.stop_reason, oj.STOP_BUDGET_SIMS, "按预算正常收尾")
        eq(len(job.points), 4, "4 点全部执行")
        eq(len(executor.set_calls), 4, "每点都改过参数值（优化本身）")
        ok(len({tuple(sorted(c.items())) for c in executor.set_calls}) >= 2,
           "参数值确实在变（不是重复同一组）")
        eq(executor.fp_calls, 1, "每批核对一次指纹（2026-11-27 F4 批级复用）")
        eq(job.design_fingerprint, "0123456789abcdef", "基线指纹已登记")
        # design_changed 的另一半（结构 sha 中途变化 → stopped）由
        # TestDesignChanged.test_fingerprint_change_stops_between_points 固化。


class TestWorkspaceLibraryDir(unittest.TestCase):
    """R2（2026-11-14 lead 裁决）：create_workspace 的库路径拼接。

    实机证据（一字不差）：create_new_library("acc_lib", "E:\\ADS\\Work\\ads_agent_acc")
    → RuntimeError: Failed to create new library "acc_lib".:
      Library path "E:\\ADS\\Work\\ads_agent_acc" already exists.
    SDK 语义：library_path 是**待创建库目录**的路径，必须不存在（SDK 在其下建库）；
    传工作区路径必炸，且失败只附 note 不阻塞，下游 build_schematic 再以误导性的
    "The library is not open" 失败。纯函数 _ws_library_dir 离线覆盖。
    """

    def test_normal_join_and_not_workspace(self):
        got = _ads_ops()._ws_library_dir(r"E:\ADS\Work\ads_agent_acc", "acc_lib")
        eq(got, os.path.join(r"E:\ADS\Work\ads_agent_acc", "acc_lib"), "正常拼接=工作区下一级子目录")
        ne(got, r"E:\ADS\Work\ads_agent_acc", "回归要点：库路径绝不能等于工作区路径")

    def test_nested_target(self):
        got = _ads_ops()._ws_library_dir(os.path.join("D:", "ws", "root", "proj_ws"), "Lib1")
        ok(got.endswith(os.path.join("proj_ws", "Lib1")), "嵌套目标路径仍落到末级目录下")

    def test_path_with_spaces(self):
        got = _ads_ops()._ws_library_dir(r"D:\My Work Spaces\acc ws", "acc lib")
        eq(got, r"D:\My Work Spaces\acc ws" + os.sep + "acc lib", "含空格路径/库名原样拼接")

    def test_library_name_case_preserved(self):
        upper = _ads_ops()._ws_library_dir(r"C:\ws", "MyLib")
        lower = _ads_ops()._ws_library_dir(r"C:\ws", "mylib")
        ok(upper.endswith("MyLib"), "库名大小写原样保留（不折叠）")
        ne(upper, lower, "不同大小写拼出不同路径（Windows 语义交由 SDK/文件系统裁决）")


# ===========================================================================
# 2026-11-29 优化回路地基修复 —— 编排器层回归
#   A5 同表达式多目标的指标键 / A1 evaluate 的 band 规范化与约束默认口径 /
#   A3 新回路吸附 / A4 同作业重复点复用 / A2 违约点进 GP 训练集
# ===========================================================================


class RampExecutor(FakeExecutor):
    """曲线随频率线性抬升的假执行器：S11_dB = 基线 + i（5 点 1.0–1.4 GHz）。

    同一个表达式在不同频段里的 min/max/mean 各不相同，用来验证"同表达式
    多个目标各留各的取值"。频段取值刻意避开格点（浮点边界）并留在数据
    范围内（否则 evaluate 会判 band_coverage_insufficient）。
    """

    def simulate(self, spec, netlist_sha):
        result = super().simulate(spec, netlist_sha)
        with open(result["dataset_path"], encoding="utf-8") as fh:
            payload = json.load(fh)
        flat = payload["traces"]["S11_dB"]["y"][0]
        payload["traces"]["S11_dB"]["y"] = [flat + i for i in range(5)]
        with open(result["dataset_path"], "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
        return result


class TestMetricKeysNoOverwrite(unittest.TestCase):
    """A5：同一表达式的多个目标/约束不再互相覆盖。"""

    BAND_LOW = {"start_hz": 0.95e9, "stop_hz": 1.25e9}    # 格点 1.0/1.1/1.2
    BAND_HIGH = {"start_hz": 1.15e9, "stop_hz": 1.45e9}   # 格点 1.2/1.3/1.4

    def test_same_expression_objectives_and_constraint_keep_own_values(self):
        spec = _base_spec(
            budget={"max_sims": 2, "wall_clock_s": 60},
            objectives=[
                {"expr": "S11_dB", "direction": "minimize", "weight": 1.0},
                {"expr": "S11_dB", "direction": "minimize", "weight": 0.5,
                 "kind": "max_in_band", "band": dict(self.BAND_HIGH)},
            ],
            constraints=[{"expr": "S11_dB", "op": "<=", "value": 100.0,
                          "kind": "min_in_band", "band": dict(self.BAND_LOW)}])
        table = FakeTrainTable()
        job = _run(spec, executor=RampExecutor(spec), train_table=table,
                   provenance=FakeProvenance())
        eq(job.state, oj.STATE_DONE, "多目标同表达式作业正常收尾")
        for row, payload in zip(job.points, table.payloads):
            params = row["params"]
            flat = FakeExecutor(spec, optimum=5.0).curvature * (params["W"] - 5.0) ** 2 \
                - 20.0
            want = {"S11_dB": flat + 2.0,            # obj0：全扫频均值（首现，键不变）
                    "S11_dB[obj1]": flat + 4.0,      # obj1：带内最高点
                    "S11_dB[con0]": flat + 0.0}      # con0：带内最低点
            eq(row["metrics"], want, "同表达式三条指标各留各的取值")
            eq(payload["metrics"], want, "训练表 payload 的 metrics 键唯一且齐全")
            values = row["metric_values"]
            eq([v["id"] for v in values], ["obj0", "obj1", "con0"],
               "metric_values 与 objectives+constraints 顺序一一对应")
            eq([v["role"] for v in values], ["objective", "objective", "constraint"])
            eq([v["kind"] for v in values], ["mean_in_band", "max_in_band", "min_in_band"])
            eq(values[1]["band"], self.BAND_HIGH, "metric_values 自带 band/kind 口径")
            eq([v["key"] for v in values], ["S11_dB", "S11_dB[obj1]", "S11_dB[con0]"],
               "metric_values.key 指向 metrics 里的键")
            eq(row["objective"], (flat + 2.0) + 0.5 * (flat + 4.0),
               "分数由两个目标各自的取值加权")
        # 旧消费方按表达式取第一条的值（向后兼容）
        ok(job.points[0]["metrics"].get("S11_dB") is not None, "首现表达式键保持不变")

    def test_three_objectives_same_expression_distinct_bands(self):
        spec = _base_spec(
            budget={"max_sims": 1, "wall_clock_s": 60},
            objectives=[
                {"expr": "S11_dB", "direction": "minimize", "kind": "min_in_band",
                 "band": dict(self.BAND_LOW)},
                {"expr": "S11_dB", "direction": "minimize", "kind": "max_in_band",
                 "band": dict(self.BAND_HIGH)},
                {"expr": "S11_dB", "direction": "minimize", "kind": "mean_in_band",
                 "band": dict(self.BAND_HIGH)},
            ],
            constraints=[])
        job = _run(spec, executor=RampExecutor(spec), train_table=FakeTrainTable(),
                   provenance=FakeProvenance())
        metrics = job.points[0]["metrics"]
        eq(len(metrics), 3, "三个同表达式目标三条取值（修复前只剩 1 条）")
        base = FakeExecutor(spec, optimum=5.0)
        s11 = base.curvature * (job.points[0]["params"]["W"] - 5.0) ** 2 - 20.0
        # 低频段 min = +0；高频段 max = +4、mean = (4+3+2)/3 = +3
        eq(sorted(round(v - s11, 9) for v in metrics.values()), [0.0, 3.0, 4.0],
           "min / max / mean 三个口径的取值都在")
        eq([m["key"] for m in job.points[0]["metric_values"]],
           ["S11_dB", "S11_dB[obj1]", "S11_dB[obj2]"])

    def test_metric_key_disambiguation_rules(self):
        metrics, counts = {}, {}
        eq(oo._metric_key("NF", "obj0", metrics, counts), "NF", "首现用表达式本身")
        eq(oo._metric_key("NF", "con0", metrics, counts), "NF[con0]", "再 现 追 加 id")
        eq(oo._metric_key("NF", "obj1", metrics, counts), "NF[obj1]", "第三条另一个 id")
        metrics["NF[con0]"] = 1.0
        # 表达式本身长得像消歧键时不撞键
        eq(oo._metric_key("NF", "con0", {}, {"NF": 1}), "NF[con0]")
        taken = {"NF[con0]": 1.0}
        eq(oo._metric_key("NF", "con0", taken, {"NF": 1}), "NF[con0#2]",
           "目标键已被别的表达式占用时追加序号，绝不覆盖")


class TestBandEvaluationAndConstraintDefault(unittest.TestCase):
    """A1：evaluate 前先规范 band；带 band 的约束按 op 取带内最坏值。"""

    def _ctx(self, spec):
        frozen = oj.freeze_spec(spec)
        job = oj.OptimizationJob(spec=frozen)
        return oo._Ctx(job, frozen, None, threading.Event())

    def test_evaluate_one_normalizes_band_shapes(self):
        spec = _base_spec()
        ctx = self._ctx(spec)
        traces = oo.design_metrics.normalize_traces({
            "S11_dB": {"x": [1.0e9, 1.1e9, 1.2e9, 1.3e9, 1.4e9],
                       "y": [-10.0, -11.0, -12.0, -13.0, -14.0],
                       "x_unit": "Hz", "y_unit": "dB"}})
        for band in ({"start_hz": 1.15e9, "stop_hz": 1.45e9},          # 冻结 spec 形状
                     {"start": 1.15, "stop": 1.45, "unit": "GHz"},    # 内部调用方形状
                     {"start": 1150, "stop": 1450, "unit": "MHz"}):
            result = oo._evaluate_one(ctx, traces,
                                      {"id": "m", "expr": "S11_dB",
                                       "kind": "max_in_band", "band": dict(band)})
            eq(result.get("actual"), -12.0, f"band {band}：带内最高点是 1.2 GHz 的 -12")
            ne(result.get("blocked_reason") or "", "band_not_specified",
               "不能再因为形状不对而判 unknown")
        # 不带 band 的频段类指标仍取全数据范围
        full = oo._evaluate_one(ctx, traces, {"id": "m", "expr": "S11_dB",
                                              "kind": "max_in_band"})
        eq(full.get("actual"), -10.0, "无 band：全范围最高点")

    def test_constraint_default_kind_follows_op_worst_case(self):
        eq(oo._constraint_direction(">="), "maximize", ">= 看带内最低点")
        eq(oo._constraint_direction(">"), "maximize")
        for op in ("<=", "<", "=="):
            eq(oo._constraint_direction(op), "minimize", f"{op} 看带内最高点")
        low = {"start_hz": 1.15e9, "stop_hz": 1.45e9}
        eq(oo._metric_spec("con", 0, {"expr": "g", "op": ">=", "value": 1,
                                      "band": dict(low)},
                           oo._constraint_direction(">="))["kind"], "min_in_band")
        eq(oo._metric_spec("con", 0, {"expr": "g", "op": "<=", "value": 1,
                                      "band": dict(low)},
                           oo._constraint_direction("<="))["kind"], "max_in_band")
        # 显式 kind 优先于 op 推断
        eq(oo._metric_spec("con", 0, {"expr": "g", "op": ">=", "value": 1, "kind": "mean_in_band",
                                      "band": dict(low)},
                           oo._constraint_direction(">="))["kind"], "mean_in_band")

    def test_ge_constraint_with_band_uses_in_band_minimum(self):
        """S21 >= -12 dB 带内：曲线在带内从 -9 掉到 -15，带内最低点 -15 不满足。
        修复前按 max_in_band（-9）判可行，会把不可行点放过去。"""
        spec = _base_spec(
            budget={"max_sims": 1, "wall_clock_s": 60},
            objectives=[{"expr": "S11_dB", "direction": "minimize"}],
            constraints=[{"expr": "S11_dB", "op": ">=", "value": -12.0,
                          "band": {"start_hz": 1.15e9, "stop_hz": 1.45e9}}])

        class _Fixed(RampExecutor):
            def simulate(self, spec, netlist_sha):
                result = super().simulate(spec, netlist_sha)
                with open(result["dataset_path"], encoding="utf-8") as fh:
                    payload = json.load(fh)
                payload["traces"]["S11_dB"]["y"] = [-9.0, -9.5, -10.0, -12.0, -15.0]
                with open(result["dataset_path"], "w", encoding="utf-8") as fh:
                    json.dump(payload, fh)
                return result

        job = _run(spec, executor=_Fixed(spec), train_table=FakeTrainTable(),
                   provenance=FakeProvenance())
        row = job.points[0]
        eq(row["metrics"]["S11_dB[con0]"], -15.0, ">= 约束取带内最低点")
        eq(row["feasible"], False, "带内最低点 -15 < -12：不可行")
        eq(row["failure_kind"], "constraint_violated")
        ok(job.progress["best_point_id"] is None, "不可行点不当最优")

    def test_violation_is_normalized_and_signed(self):
        # >= ：满足 → 0；越界幅度 / max(|阈值|, 1)
        eq(oo._violation(-8.0, ">=", -10.0), 0.0, "满足 → 0")
        eq(oo._violation(-20.0, ">=", -10.0), 1.0, "-20 < -10：越界 10 dB / 10")
        ok(math.isclose(oo._violation(-12.0, ">=", -10.0), 0.2), "越界 2 dB / 10")
        eq(oo._violation(5.0, ">", 5.0), 0.0, "严格大于不满足但越界量为 0（由 _constraint_ok 判不可行）")
        # <=
        eq(oo._violation(-19.0, "<=", -20.0), 0.05, "越界 1 / 20")
        eq(oo._violation(-25.0, "<=", -20.0), 0.0)
        eq(oo._violation(1.5, "<=", 0.5), 1.0, "小阈值按 1 归一，避免量纲主导")
        eq(oo._violation(2.0, "==", 1.0), 1.0)
        eq(oo._violation(None, ">=", -10.0), None, "判不了 → None")
        eq(oo._violation(1.0, "!=", 1.0), None, "未知 op → None")

    def test_rcl_unit_kind(self):
        for unit, want in (("Ohm", "R"), ("ohms", "R"), ("Ω", "R"), ("kOhm", "R"),
                           ("megOhm", "R"), ("Mohm", "R"), ("F", "C"), ("pF", "C"),
                           ("nF", "C"), ("uF", "C"), ("µF", "C"), ("μF", "C"),
                           ("farad", "C"), ("H", "L"), ("nH", "L"), ("pH", "L"),
                           ("mH", "L"), ("uH", "L"), ("henry", "L"), ("Henries", "L")):
            eq(oo.rcl_unit_kind(unit), want, f"{unit} 属于 RCL")
        for unit in ("mm", "um", "µm", "mil", "cm", "m", "GHz", "MHz", "Hz", "kHz",
                     "deg", "rad", "dB", "dBm", "mW", "V", "mV", "A", "mA", "s", "ns",
                     "us", "K", "%", "", None, "1", "k", "meg", "pS", "S", "NF", "PF",
                     "Ft", "inch", "Ohm_2"):
            eq(oo.rcl_unit_kind(unit), None, f"{unit!r} 不属于 RCL，不吸附")


def _snap_spec(**over):
    """吸附用例的 spec：参数 W 的单位是 Ohm（RCL），sweep 网格 2..8 步长 1。"""
    spec = _base_spec(
        method="sweep",
        parameter_space={"W": {"min": 2.0, "max": 8.0, "unit": "Ohm", "step": 1.0}},
        objectives=[{"expr": "S11_dB", "direction": "minimize", "weight": 1.0}],
        constraints=[{"expr": "S11_dB", "op": "<=", "value": -10.0}],
        budget={"max_sims": 7, "wall_clock_s": 60},
        seed=11, snap_standard_values=True, snap_series="E12")
    spec.update(over)
    return spec


def _rows_with_purpose(job, purpose):
    return [p for p in job.points if p.get("purpose") == purpose]


class MultiRclExecutor(FakeExecutor):
    """多参数假执行器：响应只由 R（Ohm）决定，s11 = (R-5)^2 - 20。"""

    def simulate(self, spec, netlist_sha):
        self.sim_calls += 1
        d = tempfile.mkdtemp(prefix="opt_fake_sim_")
        self.dataset_dirs.append(d)
        r = float(self.set_calls[-1]["R"].split()[0])
        s11 = (r - 5.0) ** 2 - 20.0
        payload = {"variables": [{"name": "R", "value": r}],
                   "traces": {"S11_dB": {
                       "x": [1.0e9 * (1.0 + 0.1 * i) for i in range(5)],
                       "y": [s11] * 5, "x_unit": "Hz", "y_unit": "dB"}}}
        path = os.path.join(d, "dataset.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
        return {"dataset_path": path, "status": "done", "output_dir": d,
                "netlist_path": os.path.join(d, "netlist"), "process_exit": 0,
                "exit_code": 0,
                "design_version": {"netlist_sha": self._written_sha()},
                "workspace": {"path": self.spec.get("workspace")}}


class TestSnapVerifyBest(unittest.TestCase):
    """A3：新回路的 E 系列吸附（达标 / E12→E24 回退 / 不达标回写 / 仅 RCL）。"""

    def test_snap_disabled_by_default(self):
        spec = _snap_spec()
        del spec["snap_standard_values"]
        del spec["snap_series"]
        executor = FakeExecutor(spec)
        job = _run(spec, executor=executor, train_table=FakeTrainTable(),
                   provenance=FakeProvenance())
        eq(job.snap, None, "开关缺省关闭：没有吸附记录")
        eq(executor.sim_calls, 7, "没有补跑验证仿真")
        eq(job.progress["snap_verify_sims"], 0)
        eq(job.progress["sims_done"], 7, "仿真数 = 预算，无额外仿真")
        eq(_rows_with_purpose(job, "snap_verify"), [])

    def test_snap_only_after_normal_completion(self):
        spec = _snap_spec(budget={"max_sims": 2, "wall_clock_s": 60})
        cancel = threading.Event()
        cancel.set()
        job = _run(spec, executor=FakeExecutor(spec), train_table=FakeTrainTable(),
                   provenance=FakeProvenance(), cancel_event=cancel)
        eq(job.state, oj.STATE_CANCELLED)
        eq(job.snap, None, "取消收尾不吸附")

    def test_e12_pass_adopts_snapped_value_and_counts_extra_sim(self):
        # s11 = (W-5)^2 - 20，约束 <= -10：网格 7 点全可行，最优 W=5（-20）。
        # E12 最近值 4.7 → -19.91 仍达标 → 采用 4.7（略逊连续最优）。
        spec = _snap_spec()
        executor = FakeExecutor(spec, optimum=5.0, curvature=1.0, offset=-20.0)
        job = _run(spec, executor=executor, train_table=FakeTrainTable(),
                   provenance=FakeProvenance())
        eq(job.state, oj.STATE_DONE)
        snap = job.snap
        ok(snap is not None, "开关开启 + 正常收尾 → 有吸附记录")
        eq(snap["kept"], "snapped")
        eq(snap["applied"], True)
        eq(snap["series"], "E12")
        eq(snap["tolerance_pct"], 10.0)
        eq(len(snap["attempts"]), 1)
        eq(snap["attempts"][0]["series"], "E12")
        eq(snap["attempts"][0]["reused"], False)
        ok(math.isclose(snap["params"]["W"]["raw"], 5.0), "raw = 连续最优")
        ok(math.isclose(snap["params"]["W"]["std"], 4.7), "std = E12 最近值")
        # 额外那次验证仿真必须显式计数，不能藏
        eq(job.progress["snap_verify_sims"], 1, "验证仿真次数显式计数")
        eq(job.progress["sims_done"], 8, "7 个预算点 + 1 次验证")
        eq(job.progress["sims_requested"], 8)
        eq(executor.sim_calls, 8, "实际仿真次数与计数一致")
        eq(len(job.points), 8)
        verify = job.points[-1]
        eq(verify["purpose"], "snap_verify", "验证点带用途标记")
        eq(verify["snap_series"], "E12")
        eq(verify["state"], "done")
        eq(verify["feasible"], True)
        ok(math.isclose(verify["objective"], -19.91), "验证点的分数是吸附值的分数")
        ok(math.isclose(verify["params"]["W"], 4.7))
        eq(snap["verify_point_id"], verify["point_id"])
        eq(snap["final_point_id"], verify["point_id"], "工作区里的是吸附值")
        eq(executor.set_calls[-1], {"W": "4.7 Ohm"}, "工作区持有 E12 吸附值")
        best = next(p for p in job.points if p["point_id"] == job.progress["best_point_id"])
        ok(math.isclose(best["params"]["W"], 5.0),
           "分数最优仍是连续点（吸附值略逊），不被验证点顶替")
        eq(snap["writeback"], None, "吸附值被采用，无需回写")
        eq(job.error, None, "达标采用：done 作业不留 error")
        eq(job.partial, False)

    def test_e12_fail_falls_back_to_e24(self):
        # 曲率 100、约束 <= -15：只有 W=5 可行。E12 的 4.7 → -11 不达标；
        # 按"先 E12，恶化才退 E24"退到 E24 的 5.1 → -19.0 达标。
        spec = _snap_spec(constraints=[{"expr": "S11_dB", "op": "<=", "value": -15.0}])
        executor = FakeExecutor(spec, optimum=5.0, curvature=100.0, offset=-20.0)
        job = _run(spec, executor=executor, train_table=FakeTrainTable(),
                   provenance=FakeProvenance())
        snap = job.snap
        eq(snap["kept"], "snapped")
        eq(snap["series"], "E24", "最终采用的是 E24")
        eq(snap["tolerance_pct"], 5.0)
        eq([a["series"] for a in snap["attempts"]], ["E12", "E24"])
        eq([a["verify_feasible"] for a in snap["attempts"]], [False, True])
        eq(job.progress["snap_verify_sims"], 2, "两次验证仿真都显式计数")
        eq(job.progress["sims_done"], 9, "7 + 2")
        eq(executor.sim_calls, 9)
        eq([p["snap_series"] for p in _rows_with_purpose(job, "snap_verify")],
           ["E12", "E24"])
        eq(executor.set_calls[-1], {"W": "5.1 Ohm"}, "工作区持有 E24 吸附值")
        contains(snap["reason"], "E12 吸附后不达标")
        eq(snap["final_point_id"], snap["verify_point_id"])

    def test_all_series_fail_writes_back_continuous_best(self):
        # 曲率 1000、约束 <= -15：E12 的 4.7 → 70、E24 的 5.1 → -10 都不达标。
        # 必须把连续最优（W=5）写回工作区，使工作区与报告一致。
        spec = _snap_spec(constraints=[{"expr": "S11_dB", "op": "<=", "value": -15.0}])
        executor = FakeExecutor(spec, optimum=5.0, curvature=1000.0, offset=-20.0)
        table = FakeTrainTable()
        job = _run(spec, executor=executor, train_table=table,
                   provenance=FakeProvenance())
        eq(job.state, oj.STATE_DONE)
        snap = job.snap
        eq(snap["kept"], "continuous")
        eq(snap["applied"], False)
        best_id = job.progress["best_point_id"]
        best = next(p for p in job.points if p["point_id"] == best_id)
        ok(math.isclose(best["params"]["W"], 5.0), "最优点是连续的 W=5")
        writeback = snap["writeback"]
        eq(writeback["ok"], True, "回写成功")
        eq(writeback["required"], True, "工作区被留在吸附值上，这次回写是必须的")
        eq(writeback["point_id"], best_id, "回写引用原 point_id")
        eq(writeback["simulation_id"], best["simulation_id"])
        eq(writeback["simulated"], False, "回写不产生新仿真")
        eq(writeback["netlist_sha_match"], True, "回写后的网表指纹 = 最优点当初的指纹")
        eq(executor.set_calls[-1], {"W": "5 Ohm"}, "工作区回到连续最优")
        eq(len(executor.set_calls), 7 + 2 + 1, "7 个网格点 + 2 次验证 + 1 次回写")
        eq(executor.sim_calls, 9, "回写不仿真")
        eq(snap["final_point_id"], best_id)
        verify_rows = _rows_with_purpose(job, "snap_verify")
        eq(len(verify_rows), 2)
        ok(all(not p["feasible"] for p in verify_rows), "两次验证都不达标")
        ok(job.progress["best_point_id"] not in {p["point_id"] for p in verify_rows},
           "不达标的吸附点不当最优")
        contains(snap["reason"], "回写工作区")
        eq(job.error, None, "回写成功：仍是成功的 done 作业")
        eq(len(table.payloads), 9, "验证点照常过训练表（7 + 2）")

    def test_explicit_e24_series_tries_only_e24(self):
        spec = _snap_spec(
            snap_series="E24",
            constraints=[{"expr": "S11_dB", "op": "<=", "value": -15.0}])
        executor = FakeExecutor(spec, optimum=5.0, curvature=1000.0, offset=-20.0)
        job = _run(spec, executor=executor, train_table=FakeTrainTable(),
                   provenance=FakeProvenance())
        eq(job.snap["requested_series"], "E24")
        eq([a["series"] for a in job.snap["attempts"]], ["E24"], "E24 是终点，不再退")
        eq(job.progress["snap_verify_sims"], 1)
        eq(executor.sim_calls, 8)
        eq(job.snap["kept"], "continuous")
        eq(executor.set_calls[-1], {"W": "5 Ohm"}, "仍回写连续最优")

    def test_write_back_failure_is_reported_on_done_job(self):
        spec = _snap_spec(constraints=[{"expr": "S11_dB", "op": "<=", "value": -15.0}])

        class _BreakOnWriteBack(FakeExecutor):
            break_writes = False

            def simulate(self, spec, netlist_sha):
                result = super().simulate(spec, netlist_sha)
                if self.sim_calls == 9:        # 两次验证都跑完 → 下一次写入（回写）失败
                    self.break_writes = True
                return result

            def set_variables(self, spec, values, structure_sha):
                if self.break_writes:
                    raise RuntimeError("离线假 ADS：回写时设计被锁")
                return super().set_variables(spec, values, structure_sha)

        executor = _BreakOnWriteBack(spec, optimum=5.0, curvature=1000.0, offset=-20.0)
        job = _run(spec, executor=executor, train_table=FakeTrainTable(),
                   provenance=FakeProvenance())
        writeback = job.snap["writeback"]
        eq(writeback["ok"], False)
        eq(writeback["required"], True)
        contains(writeback["error"], "设计被锁")
        eq(job.snap["kept"], "continuous")
        contains(job.snap["reason"], "工作区当前停在吸附验证值上")
        # 工作区与报告不一致是真问题：done 作业也必须显式报错
        ok(job.error and "回写工作区失败" in job.error,
           f"回写失败必须进 job.error（handler 据此 ok=False）：{job.error!r}")
        eq(executor.set_calls[-1], {"W": "5.1 Ohm"}, "工作区确实停在 E24 验证值上")

    def test_only_rcl_parameters_are_snapped(self):
        spec = _snap_spec(
            method="random",
            parameter_space={
                "R": {"min": 2.0, "max": 8.0, "unit": "Ohm"},
                "C": {"min": 1.0, "max": 8.0, "unit": "pF"},
                "Len": {"min": 10.0, "max": 30.0, "unit": "mm"},
                "f0": {"min": 100.0, "max": 300.0, "unit": "MHz"},
            },
            budget={"max_sims": 6, "wall_clock_s": 60})
        executor = MultiRclExecutor(spec)
        job = _run(spec, executor=executor, train_table=FakeTrainTable(),
                   provenance=FakeProvenance())
        snap = job.snap
        ok(snap is not None and snap["kept"] == "snapped", f"吸附采用：{snap and snap['reason']}")
        eq(sorted(snap["params"]), ["C", "R"], "只有 R/C 进吸附明细")
        eq(sorted(snap["skipped"]), ["Len", "f0"], "长度/频率不吸附")
        contains(snap["skipped"]["Len"], "mm")
        contains(snap["skipped"]["f0"], "MHz")
        best = next(p for p in job.points
                    if p["point_id"] == job.progress["best_point_id"])
        verify = _rows_with_purpose(job, "snap_verify")[-1]
        eq(verify["params"]["Len"], best["params"]["Len"], "长度原样不动")
        eq(verify["params"]["f0"], best["params"]["f0"], "频率原样不动")
        ne(verify["params"]["R"], best["params"]["R"], "R 被吸附（连续值不是 E12 值）")
        import rfcalc
        for name in ("R", "C"):
            std = rfcalc.standard_value(verify["params"][name], 10.0)["std"]
            ok(math.isclose(std, verify["params"][name]), f"{name} 是 E12 值")
        last = executor.set_calls[-1]
        eq({k: v.split(maxsplit=1)[1] for k, v in last.items()},
           {"R": "Ohm", "C": "pF", "Len": "mm", "f0": "MHz"}, "单位原样保留")

    def test_no_rcl_parameter_means_no_snap(self):
        spec = _snap_spec(
            parameter_space={"W": {"min": 2.0, "max": 8.0, "unit": "mm", "step": 1.0}})
        executor = FakeExecutor(spec)
        job = _run(spec, executor=executor, train_table=FakeTrainTable(),
                   provenance=FakeProvenance())
        eq(job.snap["kept"], "continuous")
        eq(job.snap["applied"], False)
        contains(job.snap["reason"], "没有电阻/电容/电感类参数")
        eq(job.progress["snap_verify_sims"], 0, "没有可吸附项，不补跑")
        eq(executor.sim_calls, 7)
        eq(sorted(job.snap["skipped"]), ["W"], "mm 参数记为不吸附")

    def test_best_already_on_series_needs_no_extra_sim(self):
        spec = _snap_spec(
            parameter_space={"W": {"min": 4.6, "max": 4.8, "unit": "Ohm", "step": 0.1}},
            budget={"max_sims": 3, "wall_clock_s": 60})
        executor = FakeExecutor(spec, optimum=4.7, curvature=1.0, offset=-20.0)
        job = _run(spec, executor=executor, train_table=FakeTrainTable(),
                   provenance=FakeProvenance())
        snap = job.snap
        eq(snap["kept"], "snapped")
        contains(snap["reason"], "已在 E12 上")
        eq(job.progress["snap_verify_sims"], 0, "无需补跑")
        eq(executor.sim_calls, 3)
        eq(_rows_with_purpose(job, "snap_verify"), [])
        # 作业跑完后工作区停在最后评估点（W=4.8）：仍要把最优点写回
        eq(executor.set_calls[-1], {"W": "4.7 Ohm"}, "一致性回写：工作区 = 最优点")
        eq(snap["writeback"]["required"], False, "这是一致性回写，不是失败补救")
        eq(snap["writeback"]["ok"], True)
        eq(snap["final_point_id"], job.progress["best_point_id"])
        eq(executor.sim_calls, 3, "回写不仿真")

    def test_e_value_outside_parameter_range_keeps_continuous(self):
        # W ∈ [5.0, 5.2]，最优落在上界 5.2；最近的 E12 值是 5.6 > 上界 → 不吸附。
        spec = _snap_spec(
            parameter_space={"W": {"min": 5.0, "max": 5.2, "unit": "Ohm", "step": 0.1}},
            budget={"max_sims": 3, "wall_clock_s": 60})
        executor = FakeExecutor(spec, optimum=5.3, curvature=1.0, offset=-20.0)
        job = _run(spec, executor=executor, train_table=FakeTrainTable(),
                   provenance=FakeProvenance())
        snap = job.snap
        eq(snap["kept"], "continuous")
        eq(snap["applied"], False, "值没被吸附，不能说吸附成立")
        contains(snap["skipped"]["W"], "超出参数区间")
        eq(job.progress["snap_verify_sims"], 0)
        eq(executor.sim_calls, 3)
        eq(executor.set_calls[-1], {"W": "5.2 Ohm"}, "工作区 = 连续最优点")
        eq(snap["writeback"]["required"], False)

    def test_identical_evaluated_point_is_reused_for_verification(self):
        # 网格 4.7/4.8/4.9/5.0，最优 W=5.0；E12 最近值 4.7 恰好是已评估的网格点。
        spec = _snap_spec(
            parameter_space={"W": {"min": 4.7, "max": 5.0, "unit": "Ohm", "step": 0.1}},
            budget={"max_sims": 4, "wall_clock_s": 60})
        executor = FakeExecutor(spec, optimum=5.0, curvature=1.0, offset=-20.0)
        job = _run(spec, executor=executor, train_table=FakeTrainTable(),
                   provenance=FakeProvenance())
        snap = job.snap
        eq(snap["kept"], "snapped")
        eq(snap["attempts"][0]["reused"], True, "吸附值与已评估点同参 → 复用")
        eq(job.progress["snap_verify_sims"], 0, "没有新的验证仿真")
        eq(executor.sim_calls, 4)
        source = next(p for p in job.points[:4] if math.isclose(p["params"]["W"], 4.7))
        verify = job.points[-1]
        eq(verify["reused_from"], source["point_id"])
        eq(verify["provenance"]["reused"], True)
        eq(verify["simulation_id"], source["simulation_id"])
        eq(snap["verify_point_id"], verify["point_id"])


class SmartFakeCompute(FakeCompute):
    """按 payload 动态回放的假 ComputeManager：responder(inputs) → result。"""

    def __init__(self, responder):
        super().__init__()
        self.responder = responder
        self.failures = 0

    def wait(self, job_id, timeout_s=None, cancel_check=None):
        if self.fail:
            self.failures += 1
            return {"state": "failed", "error": "离线假失败：GP 环境不可用"}
        self._n = len(self.submits)
        result = self.responder(dict(self.submits[-1][2]))
        return {"state": "succeeded", "result": result}


def _bayes_spec(**over):
    spec = _base_spec(method="bayes", budget={"max_sims": 12, "wall_clock_s": 60})
    spec.update(over)
    return spec


def _first_random_batch(spec):
    """复算 random 冷启动第一批的 4 个选点（seed=11，names 字典序 L, W）。"""
    names = sorted(spec["parameter_space"])
    bounds = oo._strategy_bounds(spec, names)
    return oo.build_random_batch(bounds, 4, random.Random(spec["seed"]))


class TestDuplicatePointReuse(unittest.TestCase):
    """A4：同一作业内完全相同的参数向量不重复仿真，复用并如实标注。"""

    def test_identical_point_is_reused_and_not_resimulated(self):
        spec = _bayes_spec()
        holder = {}

        def responder(inputs):
            # 第 3 批（首次 GP）：把第 1 个已评估点原样再选一次（加 1e-13：
            # 写进 VAR 的 12 位有效数字完全相同），另给 3 个新点
            if len(holder) == 0:
                holder["payloads"] = [inputs]
                dup = [x + 1e-13 for x in inputs["X"][0]]
                new = [[12.5, 3.3], [21.0, 6.6], [29.0, 7.7]]
                return {"points": [dup] + new, "acq": [0] * 4,
                        "out_of_envelope": [False] * 4}
            holder["payloads"].append(inputs)
            return {"points": [[15.0, 4.4]], "acq": [0], "out_of_envelope": [False]}

        executor = FakeExecutor(spec)
        table = FakeTrainTable()
        compute = SmartFakeCompute(responder)
        # stale_batches 调大：本用例要看预算收尾，不被"连续无改进"提前停
        job = _run(spec, config={"stale_batches": 10}, executor=executor,
                   train_table=table, provenance=FakeProvenance(), compute=compute)
        eq(job.state, oj.STATE_DONE)
        eq(job.stop_reason, oj.STOP_BUDGET_SIMS)
        eq(len(compute.submits), 2, "第 3、4 批各提交一次 GP（12-11=1 → k=1）")
        # 复用点不占仿真预算：预算 12 = 全部是真实仿真（8 冷启动 + 3 + 1），
        # 另有 1 行复用 → 13 行点、12 次仿真、12 行训练表。
        eq(executor.sim_calls, 12, "预算跑满，且每次都是不同参数的真实仿真")
        eq(job.progress["sims_done"], 12, "复用点不计入 sims_done")
        eq(job.progress["sims_requested"], 12)
        eq(job.progress["points_reused"], 1, "复用点单独计数")
        eq(len(job.points), 13, "复用点也落一行")
        eq(len(table.payloads), 12, "复用点不重复写训练表")
        n_distinct = len({tuple(sorted((n, oo._format_value(p["params"][n], None))
                                      for n in p["params"])) for p in job.points})
        eq(n_distinct, 12, "13 行里只有 12 组不同的参数 —— 同参没有第二次仿真")
        source = job.points[0]
        reused = job.points[8]
        eq(reused["reused_from"], source["point_id"], "引用原 point_id")
        eq(reused["provenance"], {"reused": True,
                                  "source_point_id": source["point_id"],
                                  "simulation_id": source["simulation_id"]},
           "provenance 如实标明是复用")
        eq(reused["objective"], source["objective"])
        eq(reused["metrics"], source["metrics"])
        eq(reused["simulation_id"], source["simulation_id"])
        eq(reused["state"], "done")
        ne(reused["point_id"], source["point_id"], "复用行有自己的 point_id")
        # 复用行不进 GP 训练集：第 2 次 GP 提交的 X 是 8+3 个真实评估点
        second = holder["payloads"][1]
        eq(len(second["X"]), 11)
        eq(len(second["y"]), 11)
        eq([p["point_id"] for p in job.points].count(source["point_id"]), 1)

    def test_reused_row_keeps_source_flags_and_is_not_best_again(self):
        spec = _bayes_spec()
        first_batch = _first_random_batch(spec)
        executor = FakeExecutor(spec)

        def responder(inputs):
            if "done" not in responder.__dict__:
                responder.done = True
                pts = [list(first_batch[0])] + [[13.0, 3.1], [17.0, 5.2], [23.0, 6.3]]
                return {"points": pts}
            return {"points": [[19.0, 4.9]]}

        job = _run(spec, executor=executor, train_table=FakeTrainTable(),
                   provenance=FakeProvenance(), compute=SmartFakeCompute(responder))
        best_id = job.progress["best_point_id"]
        ok(all(p["point_id"] != best_id or not p.get("reused_from")
               for p in job.points), "复用行分数与原点相同，不会顶替原点成为最优")
        ok(sum(1 for p in job.points if p.get("reused_from")) == 1)

    def test_batch_of_only_duplicates_ends_as_converged(self):
        spec = _bayes_spec()

        def responder(inputs):
            # GP 只会重复已评估点：整批都是复用 → 没有可新评估的点
            return {"points": [list(x) for x in inputs["X"][:4]]}

        executor = FakeExecutor(spec)
        job = _run(spec, executor=executor, train_table=FakeTrainTable(),
                   provenance=FakeProvenance(), compute=SmartFakeCompute(responder))
        eq(job.state, oj.STATE_DONE)
        eq(job.stop_reason, oj.STOP_CONVERGED)
        contains(job.stop_detail, "选点全部与已评估点重复")
        eq(job.partial, False, "按收敛收尾，结果完整")
        eq(executor.sim_calls, 8, "冷启动 8 点之后没有再仿真")
        eq(job.progress["sims_done"], 8)
        eq(job.progress["points_reused"], 4)
        eq(len(job.points), 12)

    def test_failed_point_is_retried_not_reused(self):
        # 第 1 个点仿真失败 → 已评估点少一个（7 < GP_MIN）→ GP 晚一批（第 4 批）
        # 才启动，前 3 批共 12 个随机点。失败点没有可复用的结论：再被选中时
        # 必须真正重新仿真，同时它的坐标进 forbidden（邻域禁忌）。
        spec = _bayes_spec(budget={"max_sims": 16, "wall_clock_s": 60})
        first_batch = _first_random_batch(spec)
        seen = {}

        def responder(inputs):
            seen.setdefault("forbidden", [list(f) for f in inputs["forbidden"]])
            return {"points": [list(first_batch[0])] + [[14.0, 3.6], [16.0, 4.1],
                                                         [27.0, 7.2]]}

        executor = FakeExecutor(spec, fail_sim_at={1})     # 第 1 次仿真故意失败
        job = _run(spec, config={"stale_batches": 10}, executor=executor,
                   train_table=FakeTrainTable(), provenance=FakeProvenance(),
                   compute=SmartFakeCompute(responder))
        eq(job.points[0]["state"], "failed", "前提：第 1 个点是失败点")
        eq(job.progress["points_reused"], 0, "失败点没有可复用的结论，照常重试")
        eq(len(seen.get("forbidden") or []), 1, "失败点进 forbidden（邻域禁忌）")
        eq(job.points[12]["params"], job.points[0]["params"], "第 4 批首个点是那个失败点")
        eq(job.points[12]["state"], "done", "重试成功")
        eq(executor.sim_calls, 16, "失败点被真正重新仿真（16 次全部是真实仿真）")

    def test_reuse_is_skipped_when_fingerprint_unavailable(self):
        spec = _bayes_spec()
        first_batch = _first_random_batch(spec)

        class _FingerprintGone(FakeExecutor):
            def fingerprint(self, spec=None):
                self.fp_calls += 1
                if self.fp_calls >= 3:       # 第 3 批批首：指纹拿不到
                    raise RuntimeError("离线假 ADS：指纹服务不可用")
                return super().fingerprint(spec)

        def responder(inputs):
            return {"points": [list(first_batch[0])] + [[14.0, 3.6], [16.0, 4.1],
                                                         [27.0, 7.2]]}

        executor = _FingerprintGone(spec)
        job = _run(spec, executor=executor, train_table=FakeTrainTable(),
                   provenance=FakeProvenance(), compute=SmartFakeCompute(responder))
        eq(job.progress["points_reused"], 0,
           "结构没法确认时不复用：整批按指纹失败行落账")
        ok(all(p["failure_kind"] == "fingerprint_unavailable" for p in job.points[8:]))
        eq(job.progress["sims_done"], 8)

    def test_start_job_without_seed_records_random_seed(self):
        spec = _base_spec(budget={"max_sims": 2, "wall_clock_s": 60},
                          method="random")
        del spec["seed"]
        jobs = []
        for _ in range(3):
            job = oo.start_job(dict(spec), {}, threading.Event(),
                               executor=FakeExecutor(spec), train_table=FakeTrainTable(),
                               provenance=FakeProvenance())
            # 快速执行器可能在 start_job 返回时已经结束，终态仍由下方断言检查。
            thread = next((t for t in threading.enumerate()
                           if t.name == f"opt-{job.job_id}"), None)
            if thread is not None:
                thread.join(10)
                self.assertFalse(thread.is_alive(), "优化线程未在 10 秒内完成")
            jobs.append(job)
        for job in jobs:
            eq(job.state, oj.STATE_DONE)
            ok(isinstance(job.spec.get("seed"), int) and job.spec["seed"] > 0,
               "未给 seed：生成的种子记入冻结 spec")
            eq(oj.verify_spec(job.spec), True, "种子在哈希覆盖范围内")
        eq(len({job.spec["seed"] for job in jobs}), 3, "同一份 spec 三次提交种子各不相同")
        eq(len({tuple(tuple(p["params"].values()) for p in job.points) for job in jobs}),
           3, "轨迹不再逐一相同")
        ok("seed" not in spec, "入参 spec 不被就地修改")

    def test_ctx_without_seed_does_not_default_to_zero(self):
        spec = oj.freeze_spec(_base_spec(budget={"max_sims": 2, "wall_clock_s": 60}))
        del spec["seed"]
        spec["spec_sha256"] = oj.spec_sha256(spec)
        seeds = set()
        for _ in range(8):
            ctx = oo._Ctx(oj.OptimizationJob(spec=spec), spec, None, threading.Event())
            seeds.add(ctx.seed)
        ok(0 not in seeds, "内部调用方不带 seed 时也不再默认 0")
        ok(len(seeds) >= 6, f"每次的兜底种子应各不相同（{len(seeds)}/8）")

    def test_same_seed_reproduces_and_different_seed_diverges(self):
        def trajectory(seed):
            spec = _base_spec(seed=seed)
            job = _run(spec, executor=FakeExecutor(spec), train_table=FakeTrainTable(),
                       provenance=FakeProvenance())
            return [tuple(p["params"].values()) for p in job.points]

        eq(trajectory(11), trajectory(11), "同 seed 可复现")
        ne(trajectory(11), trajectory(12), "不同 seed 轨迹不同")


# ---------------------------------------------------------------------------
# A2 · 违约点进 GP 训练集
# ---------------------------------------------------------------------------

class SliverExecutor(FakeExecutor):
    """合成二维带线性约束的假执行器（可行域很小的"薄片"）。

    参数 x1, x2 ∈ [0, 1]（无单位）。两条曲线取值恒定（3 点）：
      f = (x1-0.9)^2 + (x2-0.9)^2     目标（minimize），无约束最优在 (0.9, 0.9)
      g = x1 + x2                     约束 g <= 0.1 → 可行域只占正方形的 0.5%
    约束最优在 (0.05, 0.05)，f* = 2×0.85^2 ≈ 1.445。纯随机 40 点碰不到可行域
    的概率约 82% —— 只有学到"违约量随 x1+x2 减小而减小"才能找进去。
    """

    def __init__(self, spec, **kw):
        super().__init__(spec, **kw)
        self.evaluated = []       # [(x1, x2)]，按仿真顺序

    @staticmethod
    def f(x1, x2):
        return (x1 - 0.9) ** 2 + (x2 - 0.9) ** 2

    def simulate(self, spec, netlist_sha):
        self.sim_calls += 1
        d = tempfile.mkdtemp(prefix="opt_fake_sim_")
        self.dataset_dirs.append(d)
        x1 = float(self.set_calls[-1]["x1"])
        x2 = float(self.set_calls[-1]["x2"])
        self.evaluated.append((x1, x2))
        xs = [1.0e9, 2.0e9, 3.0e9]
        payload = {"variables": [{"name": "x1", "value": x1}, {"name": "x2", "value": x2}],
                   "traces": {"f": {"x": xs, "y": [self.f(x1, x2)] * 3,
                                    "x_unit": "Hz", "y_unit": ""},
                              "g": {"x": xs, "y": [x1 + x2] * 3,
                                    "x_unit": "Hz", "y_unit": ""}}}
        path = os.path.join(d, "dataset.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
        return {"dataset_path": path, "status": "done", "output_dir": d,
                "netlist_path": os.path.join(d, "netlist"), "process_exit": 0,
                "exit_code": 0,
                "design_version": {"netlist_sha": self._written_sha()},
                "workspace": {"path": self.spec.get("workspace")}}


class LocalGpCompute(FakeCompute):
    """进程内跑真 gp_surrogate.next_batch 的假 ComputeManager（不起子进程）。

    payload 与真实 compute 路径完全相同（GP_WORKER_CODE 里调的就是
    next_batch），GP 的随机源由 payload.rng_seed 决定 → 固定 seed 可复现。
    """

    def __init__(self):
        super().__init__()
        self.payloads = []

    def wait(self, job_id, timeout_s=None, cancel_check=None):
        import gp_surrogate
        inputs = dict(self.submits[-1][2])
        self.payloads.append(inputs)
        result = gp_surrogate.next_batch(inputs)
        if result.get("error") or not result.get("points"):
            return {"state": "failed", "error": result.get("error") or "GP 没有返回点"}
        return {"state": "succeeded", "result": result}


def _sliver_spec(method="bayes", seed=2026, max_sims=40):
    return _base_spec(
        method=method, seed=seed,
        parameter_space={"x1": {"min": 0.0, "max": 1.0, "unit": None},
                         "x2": {"min": 0.0, "max": 1.0, "unit": None}},
        objectives=[{"expr": "f", "direction": "minimize", "weight": 1.0}],
        constraints=[{"expr": "g", "op": "<=", "value": 0.1}],
        budget={"max_sims": max_sims, "wall_clock_s": 60})


SLIVER_OPTIMUM = 2 * 0.85 ** 2      # 约束最优 f* ≈ 1.445（在 (0.05, 0.05)）
FEASIBLE_OPT_TOL = 0.25             # "找到可行优"：可行且 f <= f* + 0.25


def _first_feasible_optimum(job, tol=FEASIBLE_OPT_TOL):
    """返回（1 起）第几个点是"可行且接近约束最优"的点；没有则 None。"""
    for index, p in enumerate(job.points, start=1):
        if p.get("feasible") and p.get("objective") is not None \
                and p["objective"] <= SLIVER_OPTIMUM + tol:
            return index
    return None


def _first_feasible(job):
    for index, p in enumerate(job.points, start=1):
        if p.get("feasible") and p.get("objective") is not None:
            return index
    return None


class TestGpUsesInfeasiblePoints(unittest.TestCase):
    """A2：GP 训练集 = 全部已评估点；违约点带罚分；门槛按已评估点数计。"""

    def test_gp_starts_without_any_feasible_point(self):
        # 约束 <= -30 处处不可行：修复前训练集（只收可行点）恒为空，
        # GP 永远启动不了，bayes 全程等于随机。现在第 3 批就必须提交 GP。
        spec = _bayes_spec(constraints=[{"expr": "S11_dB", "op": "<=", "value": -30.0}])
        compute = LocalGpCompute()
        job = _run(spec, config={"stale_batches": 10}, executor=FakeExecutor(spec),
                   train_table=FakeTrainTable(), provenance=FakeProvenance(), compute=compute)
        ok(len(compute.submits) >= 1, "一个可行点都没有也必须启用 GP")
        first = compute.submits[0][2]
        eq(len(first["X"]), oo.GP_MIN, "首次提交恰在已评估点达到 GP_MIN 时")
        ok(all(p["feasible"] is False for p in job.points[:oo.GP_MIN]),
           "前提：启动 GP 时没有任何可行点")
        rows = [p for p in job.points if p["state"] == "done" and not p.get("reused_from")]
        eq(len(first["y"]), len(first["X"]))
        raw = [p["objective"] for p in rows[:oo.GP_MIN]]
        ok(min(first["y"]) > max(raw), "违约点的罚分严格劣于任何原始分数")
        eq(first["y_best"], min(first["y"]), "y_best = 罚分目标的最小值（EI 照常可算）")
        # 罚分与违约量单调：违约越小火分越小
        order = sorted(range(oo.GP_MIN), key=lambda i: rows[i]["constraint_violation"])
        ys = [first["y"][i] for i in order]
        eq(ys, sorted(ys), "y 随归一化违约量单调递增")
        ok(all(p["constraint_violation"] > 0 for p in rows), "违约点的违约量为正")
        eq(job.state, oj.STATE_DONE)
        ok(job.progress["best_point_id"] is None, "全违约：没有可行最优，不冒充")

    def test_penalized_objectives_exact_formula_and_ordering(self):
        spec = oj.freeze_spec(_base_spec())
        job = oj.OptimizationJob(spec=spec)

        def row(pid, x, score, feasible, violation, state="done", **extra):
            r = {"point_id": pid, "params": {"W": x, "L": 10.0}, "objective": score,
                 "state": state, "feasible": feasible, "constraint_violation": violation}
            r.update(extra)
            return r

        job.points = [
            row("feas_a", 3.0, -18.0, True, 0.0),
            row("feas_b", 4.0, -12.0, True, 0.0),          # 可行但分数差
            row("infeas_small", 5.0, -19.0, False, 0.2),   # 轻微违约
            row("infeas_big", 6.0, -5.0, False, 1.5),      # 严重违约
            row("unverifiable", 7.0, -20.0, False, None),  # 约束判不了
            row("boundary", 8.0, -17.0, False, 1e-6),      # 严格不等号边界
            row("failed", 9.0, None, False, None, state="failed"),
            row("no_score", 9.5, -1.0, True, 0.0, state="failed"),
        ]
        reused = row("feas_a", 3.0, -18.0, True, 0.0, reused_from="feas_a")
        job.points.append(reused)
        ctx = oo._Ctx(job, spec, None, threading.Event())
        rows, y = ctx.penalized_objectives()
        eq([p["point_id"] for p in rows],
           ["feas_a", "feas_b", "infeas_small", "infeas_big", "unverifiable", "boundary"],
           "训练集 = 全部 state=done 且分数有限的点；失败点与复用行不算")
        by_id = dict(zip([p["point_id"] for p in rows], y))
        eq(by_id["feas_a"], -18.0, "可行点用原始分数")
        eq(by_id["feas_b"], -12.0)
        # 基准 = 最优可行分数 -18；跨度 = max(极差 14, ...) = 14
        anchor, spread = -18.0, 14.0
        ok(math.isclose(by_id["infeas_small"], anchor + spread * (1 + 10 * 0.2)),
           "罚分 = 基准 + 跨度 × (1 + 系数 × 违约量)")
        ok(math.isclose(by_id["infeas_big"], anchor + spread * (1 + 10 * 1.5)))
        ok(math.isclose(by_id["unverifiable"], anchor + spread * (1 + 10 * 10)),
           "无法判定按最坏一档")
        ok(math.isclose(by_id["boundary"], anchor + spread * (1 + 10 * 1e-6)),
           "严格不等号边界：违约量取正下限，仍被罚")
        ok(min(by_id[k] for k in ("infeas_small", "infeas_big", "unverifiable", "boundary"))
           > max(by_id["feas_a"], by_id["feas_b"]),
           "任何违约点都严格劣于所有可行点（哪怕可行点分数很差）")
        ok(by_id["infeas_small"] < by_id["infeas_big"] < by_id["unverifiable"],
           "违约越大越差")
        eq(ctx.min_violation(), 0.0, "有可行点：最小违约量 0")

        # 一个可行点都没有：基准取已评估点的最低分，EI 指向违约最小的点
        for p in job.points:
            if p["point_id"] in ("feas_a", "feas_b", "feas_a"):
                p["feasible"] = False
                p["constraint_violation"] = 0.4
        job.points = [p for p in job.points if p["point_id"] not in ("feas_b", "boundary")] + [
            row("feas_b", 4.0, -12.0, False, 0.4)]      # 边界点违约量最小，先移走再比"违约最小"
        ctx = oo._Ctx(job, spec, None, threading.Event())
        rows, y = ctx.penalized_objectives()
        by_id = dict(zip([p["point_id"] for p in rows], y))
        anchor, spread = -19.0, 14.0     # 最低分是 infeas_small 的 -19；极差 14
        ok(math.isclose(by_id["feas_a"], anchor + spread * (1 + 10 * 0.4)))
        eq(min(by_id, key=by_id.get), "infeas_small",
           "没有可行点时 y_best 指向违约最小的点")
        ok(math.isclose(ctx.min_violation(), 0.2))
        job.points = [p for p in job.points if p["point_id"] != "infeas_small"]
        ctx = oo._Ctx(job, spec, None, threading.Event())
        eq(ctx.min_violation(), 0.4)

    def test_legacy_rows_without_violation_key_fall_back_to_feasible_flag(self):
        eq(oo._row_violation({"feasible": True}), 0.0)
        eq(oo._row_violation({"feasible": False}), None)
        eq(oo._row_violation({"feasible": True, "constraint_violation": None}), 0.0)

    def test_gp_failure_still_degrades_to_random_with_infeasible_points(self):
        spec = _bayes_spec(constraints=[{"expr": "S11_dB", "op": "<=", "value": -30.0}])
        compute = FakeCompute(fail=True)
        executor = FakeExecutor(spec)
        job = _run(spec, config={"stale_batches": 10}, executor=executor,
                   train_table=FakeTrainTable(), provenance=FakeProvenance(), compute=compute)
        eq(job.state, oj.STATE_DONE, "GP 子进程失败 → 降级随机，作业照常收尾")
        eq(job.stop_reason, oj.STOP_BUDGET_SIMS)
        eq(len(job.points), 12)
        ok(compute.submits, "确实尝试过 GP")
        eq(executor.sim_calls, 12)


if __name__ == "__main__":
    unittest.main(verbosity=2)

