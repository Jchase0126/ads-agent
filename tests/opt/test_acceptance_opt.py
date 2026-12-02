# -*- coding: utf-8 -*-
"""tools/acceptance_opt.py 离线测试：不依赖 ADS，假 toolserver 走 handler 真链路。

mock 点：backend.tools.call（ToolExecutor 的唯一出口 —— design_fingerprint /
set_design_variables / run_simulation / read_traces 全走它），handler /
opt_orchestrator / optimization_job / sim_records / opt_train_table 全部真件。

覆盖（13 个用例）：
  1  done 端到端：完整成功 → 证据齐全、训练表入表、退出码 0
  2  partial → 轮询：wait_timeout 请求取消，harness 追到 cancelled，退出码 1
  3  stopped(failure_rate)：仿真全败 → 失败点如实、不入训练表、退出码 1
  4  stopped(workspace_mismatch)：工作区不一致 → 0 点、退出码 1
  5  plan schema 校验拒绝非法参数（7 个子例，不开作业不写证据）
  6  plan/config 文件级错误（缺文件 / 非 JSON / 顶层非对象 / config 缺失）
  7  证据 JSON 结构断言 + 密钥零泄漏（值级 + 键级双查）
  8  build_recheck 单元：复核点命中 / 未命中 / 时序 / 可行性 / 无最优点
  9  轮询放弃：--timeout 内未到终态 → 退出码 1，reached_terminal=False
  10 wait_timeout 语义：覆盖 TIMEOUTS / 缺省不动后端默认
  11 load_config：读 ini 语义 + 缺文件拒绝
  12 真产物形状（acceptance_workspace 嵌套 plan）：参数从
     run_optimization_args 块读、终审通过、workspace 两处不一致拒绝、
     块内缺 view 默认 schematic、wait_timeout 只认顶层
  13 嵌套 plan 端到端：main 全链路吃真产物形状不 KeyError，退出码 0
"""

import atexit
import contextlib
import io
import hashlib
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import uuid
from unittest.mock import patch

_HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_ROOT = os.path.dirname(_HERE)
BACKEND = os.path.join(_ROOT, "backend")
TOOLS_DIR = os.path.join(_ROOT, "tools")
# 必须放在 sys.path **最前**：用户 site-packages 下若装了同名包（本机实测有
# 一个叫 tools 的第三方包），append 到末尾会让 `import tools` 命中它而不是
# backend/tools.py，整个文件在第一条用例就 AttributeError（与 tests/__init__.py
# 防 tests 被遮蔽是同一类问题）。顺序 BACKEND → TOOLS_DIR → _HERE。
for _p in reversed((BACKEND, TOOLS_DIR, _HERE)):
    if _p in sys.path:
        sys.path.remove(_p)
    sys.path.insert(0, _p)

import _harness
from _harness import eq, ne, ok, raises, contains, not_contains, run

# 数据隔离：必须先设 env 再 import 任何 backend 模块
DATA_DIR = os.environ.get("ADS_AGENT_DATA_DIR") or \
    tempfile.mkdtemp(prefix="acc_drv_")
os.environ["ADS_AGENT_DATA_DIR"] = DATA_DIR
atexit.register(lambda: shutil.rmtree(DATA_DIR, ignore_errors=True))

import acceptance_opt  # noqa: E402
import tools as backend_tools  # noqa: E402
import optimization_job  # noqa: E402

NETLIST_SHA = "cafe1234" * 8
SECRET = "sk-TEST-SECRET-abc123"


def _write_config_ini() -> str:
    path = os.path.join(DATA_DIR, "acceptance_config.ini")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("[llm]\n"
                 f"api_key = {SECRET}\n\n"
                 "[optimization]\n"
                 "max_sims = 12\n"
                 "batch_k = 3\n"
                 "wall_clock_s = 300\n"
                 "stale_batches = 2\n"
                 "enable_bayes = true\n")
    return path


CONFIG_INI = _write_config_ini()


# ---------------------------------------------------------------------------
# 假件
# ---------------------------------------------------------------------------

class FakeToolServer:
    """假 toolserver：拦 backend.tools.call，按 ADS 契约回放响应。

    run_simulation 产出的响应面（opt_orchestrator._run_single_point 消费）：
    dataset_path + status=="done" + process_exit + design_version.netlist_sha
    + workspace.path；read_traces 返回 {"traces": {expr: {x,y,单位}}}。
    曲线是抛物线 y = (W-5)^2 - 20（W∈[2,8] → y∈[-20,-11]，
    约束 y<=-10 恒成立 → 全可行）。
    """

    def __init__(self, workspace, *, sim_sleep=0.0, fail_all_sims=False,
                 fingerprint_error=False, workspace_path=None):
        self.workspace = workspace
        self.workspace_path = workspace_path or workspace
        self.sim_sleep = float(sim_sleep)
        self.fail_all_sims = bool(fail_all_sims)
        self.fingerprint_error = bool(fingerprint_error)
        self.calls = []
        self._last_values = {}  # set_design_variables 建立的设计变量状态

    def _candidate_sha(self):
        payload = json.dumps(self._last_values, sort_keys=True).encode("utf-8")
        return hashlib.sha256(payload).hexdigest()[:16]

    def __call__(self, cfg, name, args=None, job_id=""):
        args = dict(args or {})
        self.calls.append((name, args))
        if name == "design_fingerprint":
            if self.fingerprint_error:
                raise RuntimeError("假 ADS：指纹生成失败")
            return {"workspace": {"path": self.workspace_path},
                    "design_version": {"netlist_sha": NETLIST_SHA}}
        if name == "set_design_variables":
            # ADS 真实语义：仿真器按"已设置的设计变量状态"出曲线；
            # run_simulation 调用本身不带 values（见 ToolExecutor.simulate）。
            self._last_values = dict(args.get("values") or {})
            eq(args["expected_workspace"], self.workspace_path)
            eq(args["expected_structure_sha"], NETLIST_SHA)
            return {"ok": True, "design_version": {"netlist_sha": self._candidate_sha()}}
        if name == "run_simulation":
            eq(args["expected_workspace"], self.workspace_path)
            eq(args["expected_netlist_sha"], self._candidate_sha())
            if self.sim_sleep:
                time.sleep(self.sim_sleep)
            if self.fail_all_sims:
                return {"status": "error", "error": "假 ADS：仿真失败"}
            raw = str((self._last_values or {}).get("W", "0"))
            w = float(raw.split()[0])
            y = (w - 5.0) ** 2 - 20.0
            traces = {"S11_dB": {
                "x": [1e9, 2e9], "y": [y, y], "x_unit": "Hz", "y_unit": "dB"}}
            if "R1" in self._last_values:
                axis = [1e8, 3e8, 5e8]
                traces = {
                    "dB(S(2,1))": {"x": axis, "y": [-1.0, -1.5, -2.0],
                                  "x_unit": "Hz", "y_unit": "dB"},
                    "dB(S(1,1))": {"x": axis, "y": [-20.0, -19.0, -18.0],
                                  "x_unit": "Hz", "y_unit": "dB"},
                }
            ds_dir = os.path.join(DATA_DIR, "datasets")
            os.makedirs(ds_dir, exist_ok=True)
            ds_path = os.path.join(ds_dir, f"ds_{uuid.uuid4().hex}.json")
            with open(ds_path, "w", encoding="utf-8") as fh:
                json.dump({"traces": traces}, fh)
            return {"dataset_path": ds_path, "status": "done",
                    "process_exit": 0, "exit_code": 0,
                    "design_version": {"netlist_sha": self._candidate_sha()},
                    "workspace": {"path": self.workspace_path}}
        if name == "read_traces":
            with open(str(args.get("path")), encoding="utf-8") as fh:
                return json.load(fh)  # {"traces": {...}} —— 消费方取 payload["traces"]
        raise AssertionError(f"假 toolserver 收到未知工具调用 {name!r}")


@contextlib.contextmanager
def _fake_toolserver(fake):
    orig = backend_tools.call
    backend_tools.call = fake
    try:
        yield fake
    finally:
        backend_tools.call = orig


@contextlib.contextmanager
def _timeouts_guard():
    saved = dict(backend_tools.TIMEOUTS)
    try:
        yield
    finally:
        backend_tools.TIMEOUTS.clear()
        backend_tools.TIMEOUTS.update(saved)


# ---------------------------------------------------------------------------
# 驱动帮手
# ---------------------------------------------------------------------------

def make_plan(cell, **over):
    plan = {
        "workspace": os.path.join(DATA_DIR, "ws", cell),
        "library": "AntLib",
        "cell": cell,
        "view": "schematic",
        "parameter_space": {"W": {"min": 2.0, "max": 8.0, "unit": "mm"}},
        "objectives": [{"expr": "S11_dB", "direction": "minimize",
                        "weight": 1.0}],
        "constraints": [{"expr": "S11_dB", "op": "<=", "value": -10.0}],
        "method": "random",
        "budget": {"max_sims": 3, "wall_clock_s": 60},
        "seed": 7,
    }
    plan.update(over)
    return plan


def _write_plan_file(plan, directory):
    path = os.path.join(directory, "plan.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(plan, fh, ensure_ascii=False)
    return path


def _job_file_count() -> int:
    d = optimization_job.optimization_jobs_dir(None)
    if not os.path.isdir(d):
        return 0
    return len(os.listdir(d))


def run_e2e(plan, *, timeout=60.0, job_id="", fake=None, plan_path=None):
    """跑 acceptance_opt.main 并回收 (rc, stdout, stderr, 证据 dict)。"""
    out_dir = tempfile.mkdtemp(prefix="acc_out_", dir=DATA_DIR)
    if plan_path is None:
        plan_path = _write_plan_file(plan, out_dir)
    argv = ["--config", CONFIG_INI, "--plan", plan_path, "--out", out_dir,
            "--timeout", str(timeout)]
    if job_id:
        argv += ["--job-id", job_id]
    if fake is None:
        fake = FakeToolServer(plan["workspace"])
    stdout_io, stderr_io = io.StringIO(), io.StringIO()
    with _fake_toolserver(fake):
        with _timeouts_guard():
            with contextlib.redirect_stdout(stdout_io), \
                    contextlib.redirect_stderr(stderr_io):
                rc = acceptance_opt.main(argv)
    ev_path = None
    for name in sorted(os.listdir(out_dir)):
        if name.startswith("acceptance_") and name.endswith(".json"):
            ev_path = os.path.join(out_dir, name)
    evidence = None
    if ev_path:
        with open(ev_path, encoding="utf-8") as fh:
            evidence = json.load(fh)
    return {"rc": rc, "out": stdout_io.getvalue(),
            "err": stderr_io.getvalue(), "out_dir": out_dir,
            "fake": fake, "evidence_path": ev_path, "evidence": evidence}


def _walk_secret_keys(obj, path=""):
    """递归收集证据树里"密钥形键名"的路径（scrub 键级检查的独立实现）。"""
    hits = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            kp = f"{path}.{k}" if path else str(k)
            if isinstance(k, str) and \
                    k.strip().lower() in acceptance_opt._SECRET_KEY_NAMES:
                hits.append(kp)
            hits.extend(_walk_secret_keys(v, kp))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            hits.extend(_walk_secret_keys(v, f"{path}[{i}]"))
    return hits


# ---------------------------------------------------------------------------
# 用例
# ---------------------------------------------------------------------------

def test_e2e_done_path():
    """① done 端到端：假 toolserver 全链路成功 → 退出码 0、证据齐全。"""
    plan = make_plan("acc_done")
    r = run_e2e(plan, job_id="lbl-done-001")
    eq(r["rc"], acceptance_opt.EXIT_OK, "done 路径退出码 0")
    ok(r["evidence"] is not None, "done 路径写了证据文件")
    ev = r["evidence"]
    eq(ev["job"]["state"], "done", "终态 done")
    eq(ev["job"]["partial"], False, "partial=False")
    ok(ev["acceptance_pass"] is True, "acceptance_pass=True")
    eq(ev["job"]["n_points"], 3, "跑满 3 个预算点")
    eq(len(ev["points"]), 3, "points 全量落证据")
    ok(ev["job"]["best_point"], "登记了可行最优点")
    objs = [p["objective"] for p in ev["points"]]
    eq(ev["job"]["best_point"]["objective"], min(objs),
       "best_point.objective 是三点最优")
    for p in ev["points"]:
        ok(p.get("feasible") is True, f"点 {p.get('point_id')} 可行")
        ok(not p.get("failure_kind"), f"点 {p.get('point_id')} 无失败类别")
        prov = p.get("provenance") or {}
        ok(prov.get("found") is True, f"点 {p.get('point_id')} 有 sim_records 记录")
        eq((prov.get("record") or {}).get("state"), "completed",
           f"点 {p.get('point_id')} 三账 completed")
        eq(prov.get("dataset_sha_recheck_ok"), True,
           f"点 {p.get('point_id')} 数据集 SHA 复核通过")
    tt = ev["train_table"]
    ok(tt.get("exists") is True, "训练表文件存在")
    eq(tt.get("rows_this_job"), 3, "本作业 3 行入训练表")
    eq(tt.get("missing_feasible_point_ids"), [], "可行点全部入表")
    ok(tt.get("path") and os.path.isfile(tt["path"]), "训练表路径真实存在")
    sim_calls = [n for n, _ in r["fake"].calls if n == "run_simulation"]
    eq(len(sim_calls), 3, "假 toolserver 被仿真 3 次")
    eq(ev["requested_job_label"], "lbl-done-001", "标签进证据")
    ok("lbl-done-001" in os.path.basename(r["evidence_path"]),
       "标签进证据文件名")
    contains(r["out"], "[acceptance] 验收结果: PASS", "stdout 报 PASS")


def test_evidence_rejects_done_job_with_mismatched_point_netlist():
    load_job_ex = optimization_job.load_job_ex

    def load_with_mismatched_point(path):
        job, info = load_job_ex(path)
        job.points[0]["netlist_sha"] = "different"
        return job, info

    with patch.object(optimization_job, "load_job_ex", load_with_mismatched_point):
        result = run_e2e(make_plan("acc_mismatched_provenance"))
    evidence = result["evidence"]
    eq(result["rc"], acceptance_opt.EXIT_FAILED)
    eq(evidence["job"]["state"], "done")
    eq(evidence["acceptance_pass"], False)
    eq(evidence["points"][0]["provenance"]["netlist_sha_match"], False)
    contains(evidence["fail_reason"], "仿真证据校验失败")


def test_e2e_partial_then_poll_to_terminal():
    """② 等待超时请求取消，harness 轮询直到作业实际收尾。"""
    plan = make_plan("acc_poll", wait_timeout=1)
    fake = FakeToolServer(plan["workspace"], sim_sleep=0.6)
    try:
        r = run_e2e(plan, timeout=90.0, job_id="lbl-poll", fake=fake)
    finally:
        fake.sim_sleep = 0.0  # 兜底：即使断言前抛错也让作业线程尽快收敛
    eq(r["rc"], acceptance_opt.EXIT_FAILED, "取消后的部分结果不能通过完整实机验收")
    ev = r["evidence"]
    eq(ev["wait"]["handler_wait_timeout"], True,
       "handler 因 wait_timeout 返回 partial")
    eq(ev["wait"]["reached_terminal"], True, "轮询追到终态")
    eq(ev["wait"]["plan_wait_timeout_s"], 1, "plan.wait_timeout 进证据")
    eq(ev["job"]["state"], "cancelled", "最终终态 cancelled")
    eq(ev["job"]["partial"], True, "终态保留部分结果")
    ok(0 < ev["job"]["n_points"] < 3, "保留已完成点且取消后不跑满预算")


def test_e2e_stopped_failure_rate():
    """③ stopped(failure_rate)：仿真全败 → 失败点如实、退出码 1。"""
    plan = make_plan("acc_fail")
    fake = FakeToolServer(plan["workspace"], fail_all_sims=True)
    r = run_e2e(plan, job_id="lbl-fail", fake=fake)
    eq(r["rc"], acceptance_opt.EXIT_FAILED, "失败作业退出码 1")
    ev = r["evidence"]
    eq(ev["job"]["state"], "stopped", "终态 stopped")
    eq(ev["job"]["stop_reason"], "failure_rate", "停止原因 failure_rate")
    eq(ev["job"]["partial"], True, "stopped 作业 partial=True")
    eq(ev["job"]["n_points"], 3, "3 个失败点都进点列表")
    for p in ev["points"]:
        eq(p.get("failure_kind"), "simulation_failed",
           f"点 {p.get('point_id')} 记 simulation_failed")
        eq(p.get("feasible"), False, f"点 {p.get('point_id')} 不可行")
        prov = p.get("provenance") or {}
        ok(prov.get("found") is True, f"点 {p.get('point_id')} 有失败记录")
        eq((prov.get("record") or {}).get("state"), "failed",
           f"点 {p.get('point_id')} 三账 failed")
    tt = ev["train_table"]
    eq(tt.get("rows_this_job"), 0, "失败点不入训练表")
    ok(ev["acceptance_pass"] is False, "acceptance_pass=False")
    contains(ev["fail_reason"], "stopped", "fail_reason 点名 stopped")
    contains(r["err"], "FAIL", "stderr 报 FAIL")


def test_e2e_stopped_workspace_mismatch():
    """④ stopped(workspace_mismatch)：指纹回错工作区 → 作业级停止。"""
    plan = make_plan("acc_mismatch")
    fake = FakeToolServer(plan["workspace"],
                          workspace_path=plan["workspace"] + "_OTHER")
    r = run_e2e(plan, job_id="lbl-mismatch", fake=fake)
    eq(r["rc"], acceptance_opt.EXIT_FAILED, "退出码 1")
    ev = r["evidence"]
    eq(ev["job"]["state"], "stopped", "终态 stopped")
    eq(ev["job"]["stop_reason"], "workspace_mismatch", "停止原因 workspace_mismatch")
    eq(ev["job"]["n_points"], 0, "未产生任何点")
    ok(ev["acceptance_pass"] is False, "acceptance_pass=False")
    contains(ev["fail_reason"], "workspace_mismatch",
             "fail_reason 点名 workspace_mismatch")
    contains(r["err"], "workspace_mismatch", "stderr 说人话")


def test_plan_schema_rejects_invalid_params():
    """⑤ plan schema 校验：7 类非法参数全部拒绝，不开作业不写证据。"""
    base = make_plan("acc_reject")
    cases = [
        ("缺 objectives",
         {k: v for k, v in base.items() if k != "objectives"}, "objectives"),
        ("min>=max",
         {**base, "parameter_space": {"W": {"min": 9.0, "max": 2.0}}},
         "min < max"),
        ("未知 method", {**base, "method": "ga"}, "method"),
        ("max_sims=1",
         {**base, "budget": {"max_sims": 1, "wall_clock_s": 60}}, "max_sims"),
        ("未知键", {**base, "typo_key": 1}, "未知键"),
        ("缺 workspace",
         {k: v for k, v in base.items() if k != "workspace"}, "workspace"),
        ("wall_clock_s 超上限",
         {**base, "budget": {"max_sims": 3, "wall_clock_s": 99999}},
         "wall_clock_s"),
    ]
    fake = FakeToolServer(base["workspace"])
    n_jobs_before = _job_file_count()
    for label, plan, expect in cases:
        r = run_e2e(plan, fake=fake)
        eq(r["rc"], acceptance_opt.EXIT_FAILED, f"{label}：退出码 1")
        ok(r["evidence"] is None, f"{label}：不开作业就不写证据")
        contains(r["err"], "拒绝执行", f"{label}：stderr 给人话原因")
        contains(r["err"], expect, f"{label}：stderr 点名 {expect}")
        ok(r["fake"].calls == [], f"{label}：没碰 toolserver")
    eq(_job_file_count(), n_jobs_before, "非法 plan 不产生任何作业文件")


def test_plan_and_config_file_errors():
    """⑥ 文件级错误：plan 缺失/非 JSON/顶层非对象、config 缺失。"""
    # plan 缺文件
    out_dir = tempfile.mkdtemp(prefix="acc_err_", dir=DATA_DIR)
    r = run_e2e(make_plan("acc_err"),
                plan_path=os.path.join(out_dir, "nope.json"))
    eq(r["rc"], acceptance_opt.EXIT_FAILED, "plan 缺文件退出码 1")
    contains(r["err"], "plan 文件不存在", "stderr 点名 plan 缺文件")
    # plan 非法 JSON
    bad = os.path.join(out_dir, "bad.json")
    with open(bad, "w", encoding="utf-8") as fh:
        fh.write("{oops")
    r = run_e2e(make_plan("acc_err"), plan_path=bad)
    eq(r["rc"], acceptance_opt.EXIT_FAILED, "非法 JSON 退出码 1")
    contains(r["err"], "JSON", "stderr 点名 JSON 解析失败")
    # plan 顶层不是对象
    arr = os.path.join(out_dir, "arr.json")
    with open(arr, "w", encoding="utf-8") as fh:
        json.dump([1, 2], fh)
    r = run_e2e(make_plan("acc_err"), plan_path=arr)
    eq(r["rc"], acceptance_opt.EXIT_FAILED, "顶层非对象退出码 1")
    contains(r["err"], "JSON 对象", "stderr 点名顶层必须是对象")
    # config 缺文件
    d = tempfile.mkdtemp(prefix="acc_err2_", dir=DATA_DIR)
    plan_path = _write_plan_file(make_plan("acc_err"), d)
    so, se = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(so), contextlib.redirect_stderr(se):
        rc = acceptance_opt.main(["--config",
                                  os.path.join(DATA_DIR, "missing.ini"),
                                  "--plan", plan_path,
                                  "--out", os.path.join(d, "out")])
    eq(rc, acceptance_opt.EXIT_FAILED, "config 缺文件退出码 1")
    contains(se.getvalue(), "配置文件不存在", "stderr 点名 config 缺文件")


def test_evidence_structure_and_no_secret_leak():
    """⑦ 证据结构 + 密钥零泄漏：值级（sk- 假密钥 / ads_token）+ 键级双查。"""
    plan = make_plan("acc_struct")
    cfg = acceptance_opt.load_config(CONFIG_INI)
    secrets = [s for s in (cfg.get("llm_api_key"), cfg.get("ads_token"))
               if isinstance(s, str) and s]
    ok(len(secrets) >= 1, "cfg 确实带着密钥（泄漏检查才有意义）")
    r = run_e2e(plan, job_id="lbl-struct")
    eq(r["rc"], acceptance_opt.EXIT_OK, "结构用例走 done 路径")
    ok(r["evidence"] is not None, "有证据文件")
    ev = r["evidence"]
    with open(r["evidence_path"], encoding="utf-8") as fh:
        raw = fh.read()
    for s in secrets:
        not_contains(raw, s, f"证据 JSON 不含密钥值 {s[:6]}…")
        not_contains(r["out"], s, "stdout 不含密钥值")
        not_contains(r["err"], s, "stderr 不含密钥值")
    eq(_walk_secret_keys(ev), [], "证据树里没有密钥形键名")
    # 结构断言
    eq(ev["schema"], acceptance_opt.EVIDENCE_SCHEMA, "schema 版本号")
    eq(ev["plan"], plan, "plan 原样回显")
    j = ev["job"]
    eq(j["state"], "done", "job.state")
    ok(isinstance(j["spec_sha256"], str) and len(j["spec_sha256"]) == 64,
       "spec_sha256 是 64 位十六进制")
    eq(j["spec_verify_ok"], True, "spec 冻结校验通过")
    eq(j["job_file_corrupt"], False, "作业文件未损坏")
    eq(j["design_fingerprint"], NETLIST_SHA, "设计指纹进证据")
    ok(j["created_at"] and j["updated_at"], "作业时间戳进证据")
    ok(j["job_file"] and os.path.isfile(j["job_file"]), "作业落盘路径真实")
    ok(isinstance(j["progress"], dict) and
       j["progress"].get("sims_done") == 3, "progress 进证据")
    for p in ev["points"]:
        prov = p.get("provenance") or {}
        ok(prov.get("found") is True, "每点都有 provenance")
        ok(isinstance(prov.get("record"), dict), "provenance 带完整记录")
        ok(isinstance(prov.get("dataset_sha_recheck_ok"), bool),
           "每点带数据集 SHA 复核结论")
    w = ev["wait"]
    eq(w["reached_terminal"], True, "wait.reached_terminal")
    eq(w["handler_wait_timeout"], False, "wait.handler_wait_timeout")
    eq(w["poll_timeout_s"], 60.0, "wait.poll_timeout_s 进证据")
    d = ev["duration_s"]
    ok(d["total"] > 0 and d["handler"] > 0, "耗时统计非零")
    rc = ev["recheck"]
    ok(rc.get("applicable") is True, "最优点复核 applicable")
    ok(rc.get("found") is False, "random 策略无重复访问 → found=False")
    ok(rc.get("note"), "复核块带说明")
    eq(ev["acceptance_pass"], True, "acceptance_pass")
    eq(ev["fail_reason"], None, "成功时 fail_reason 为空")


def test_build_recheck_unit():
    """⑧ build_recheck 单元：命中 / 未命中 / 时序 / 可行性 / 无最优点。"""

    def _pt(pid, w, feasible=True, objective=-18.0):
        return {"point_id": pid, "params": {"W": w}, "feasible": feasible,
                "objective": objective, "simulation_id": "sim-" + pid}

    # 命中：最优点之后有同参数可行复核点
    pts = [_pt("p1", 5.0), _pt("p2", 5.0 + 1e-9)]
    r = acceptance_opt.build_recheck(pts, "p1")
    ok(r["applicable"] is True and r["found"] is True, "复核点命中")
    eq(r.get("recheck_point_id"), "p2", "命中点 id 正确")
    # 未命中：没有同参数点
    r = acceptance_opt.build_recheck([_pt("p1", 5.0), _pt("p2", 3.0)], "p1")
    ok(r["applicable"] is True and r["found"] is False, "无重复访问如实报缺")
    ok(r.get("note"), "未命中带说明")
    # 时序：重复访问在最优点**之前**不算复核
    r = acceptance_opt.build_recheck([_pt("pdup", 5.0), _pt("p1", 5.0)], "p1")
    ok(r["found"] is False, "最优点之前的重复不算复核")
    # 可行性：复核点不可行不算
    r = acceptance_opt.build_recheck(
        [_pt("p1", 5.0), _pt("p2", 5.0, feasible=False)], "p1")
    ok(r["found"] is False, "不可行复核点不算")
    # 无最优点：复核不适用
    r = acceptance_opt.build_recheck([_pt("p1", 5.0)], None)
    ok(r["applicable"] is False, "无最优点 → applicable=False")
    # 最优点 id 不在点列表：不适用 + 说明
    r = acceptance_opt.build_recheck([_pt("p1", 5.0)], "ghost")
    ok(r["applicable"] is False, "找不到最优点 → applicable=False")
    ok("不在作业点列表" in str(r.get("note")), "异常情形有说明")


def test_poll_gives_up_honestly():
    """⑨ 轮询放弃：--timeout 内未到终态 → 退出码 1，reached=False。"""
    plan = make_plan("acc_giveup", wait_timeout=1,
                     budget={"max_sims": 4, "wall_clock_s": 60})
    finish_sim = threading.Event()

    class BlockingFakeToolServer(FakeToolServer):
        def __call__(self, cfg, name, args=None, job_id=""):
            if name == "run_simulation":
                finish_sim.wait(timeout=10)
                return {"status": "cancelled"}
            return super().__call__(cfg, name, args, job_id)

    try:
        r = run_e2e(plan, timeout=0.25, fake=BlockingFakeToolServer(plan["workspace"]))
    finally:
        finish_sim.set()
    eq(r["rc"], acceptance_opt.EXIT_FAILED, "未到终态退出码 1")
    ev = r["evidence"]
    ok(ev is not None, "放弃也有证据（如实记录未完成）")
    eq(ev["wait"]["reached_terminal"], False, "reached_terminal=False")
    ok(ev["acceptance_pass"] is False, "acceptance_pass=False")
    contains(ev["fail_reason"], "未到终态", "fail_reason 说清未到终态")
    ok(ev["job"]["state"] not in optimization_job.TERMINAL_STATES,
       "证据里作业确实不是终态")
    # 兜底：让遗留作业线程尽快自然收敛，不污染后续用例
    deadline = time.monotonic() + 20.0
    jp = ev["job"]["job_file"]
    while time.monotonic() < deadline:
        job, _info = optimization_job.load_job_ex(jp)
        if job is not None and str(job.state) in optimization_job.TERMINAL_STATES:
            break
        time.sleep(0.3)


def test_wait_timeout_semantics():
    """⑩ wait_timeout 语义：plan 带则覆盖 TIMEOUTS，缺省不动后端默认。"""
    saved = backend_tools.TIMEOUTS["run_optimization"]
    try:
        backend_tools.TIMEOUTS["run_optimization"] = 15000
        eq(acceptance_opt.apply_wait_timeout(make_plan("acc_wt")), 0.0,
           "缺省返回 0.0")
        eq(backend_tools.TIMEOUTS["run_optimization"], 15000,
           "缺省不动后端默认")
        eq(acceptance_opt.apply_wait_timeout(
            make_plan("acc_wt", wait_timeout=2.5)), 2.5, "覆盖返回实际值")
        eq(backend_tools.TIMEOUTS["run_optimization"], 2.5,
           "覆盖落到 TIMEOUTS")
    finally:
        backend_tools.TIMEOUTS["run_optimization"] = saved


def test_load_config_semantics():
    """⑪ load_config：照 config.load() 语义读 ini；缺文件拒绝。"""
    cfg = acceptance_opt.load_config(CONFIG_INI)
    eq(cfg.get("llm_api_key"), SECRET, "[llm] api_key 读进 llm_api_key")
    # [optimization] 段不进 config.load() 的 cfg——handler 用的是
    # config.optimization_cfg()（独立函数）。load_config 设好
    # ADS_AGENT_CONFIG 后，两层校验与 handler 读到同一口径。
    import config as backend_config  # noqa: E402
    eq(backend_config.optimization_cfg().get("max_sims"), 12,
       "[optimization] max_sims=12 经 optimization_cfg() 可读")
    exc = raises(acceptance_opt.ConfigError,
                 lambda: acceptance_opt.load_config(
                     os.path.join(DATA_DIR, "no_such.ini")))
    ok("配置文件不存在" in str(exc), "缺 config 文件给人话错误")


def test_acceptance_workspace_real_plan_shape():
    """⑫ 真产物形状（acceptance_workspace 嵌套 plan）：A↔B 集成缝。

    离线 import acceptance_workspace（模块顶层零后端 import，见其文件头）
    的 build_plan 生成真实形状 plan —— 顶层无平铺 library/cell，参数整体
    在 run_optimization_args 块内。曾因只读平铺顶层 KeyError: 'library'。
    """
    acceptance_opt.load_config(CONFIG_INI)  # 终审要用 optimization_cfg()
    import acceptance_workspace  # noqa: E402

    ws_root = os.path.join(DATA_DIR, "acc_ws_b")
    plan = acceptance_workspace.build_plan(ws_root)
    ok(isinstance(plan.get("run_optimization_args"), dict),
       "B 路产物确实是嵌套形状")
    ok("library" not in plan, "顶层无平铺 library（回归前提）")
    acceptance_opt.validate_plan(plan)  # 不抛即通过

    args = acceptance_opt.plan_to_handler_args(plan)
    src = plan["run_optimization_args"]
    eq(args["workspace"], src["workspace"], "workspace 取自块内")
    eq(args["library"], src["library"], "library 取自块内")
    eq(args["cell"], src["cell"], "cell 取自块内")
    eq(args["view"], src["view"], "view 取自块内")
    eq(args["parameter_space"], src["parameter_space"], "parameter_space 一致")
    eq(args["objectives"], src["objectives"],
       "objectives 一致（含 band/kind 提示键）")
    eq(args["constraints"], list(src.get("constraints") or []), "constraints 一致")
    eq(args["method"], src["method"], "method 一致")
    eq(args["budget"], {"max_sims": src["budget"]["max_sims"],
                        "wall_clock_s": src["budget"]["wall_clock_s"]},
       "budget 取 max_sims/wall_clock_s")
    eq(args.get("seed"), src["seed"], "seed 带进 args")

    # 终审：与 agent 提交过同一道门
    import config as backend_config  # noqa: E402
    _spec, err = backend_tools._validate_run_optimization_args(
        args, backend_config.optimization_cfg())
    ok(err is None, f"handler 终审通过（err={err!r}）")

    # workspace 一致性：顶层 workspace.path 与块内不一致 → 拒绝
    p3 = json.loads(json.dumps(plan))
    p3["workspace"] = dict(p3["workspace"])
    p3["workspace"]["path"] = os.path.join(DATA_DIR, "acc_ws_elsewhere")
    exc = raises(acceptance_opt.PlanError,
                 lambda: acceptance_opt.validate_plan(p3))
    contains(str(exc), "不一致", "workspace 两处不一致给人话报错")

    # 块内缺 view → 默认 schematic
    p2 = json.loads(json.dumps(plan))
    del p2["run_optimization_args"]["view"]
    acceptance_opt.validate_plan(p2)
    eq(acceptance_opt.plan_to_handler_args(p2)["view"], "schematic",
       "块内缺 view 默认 schematic")

    # harness 旋钮只认顶层：wait_timeout 塞进块内 → 未知键拒绝
    p4 = json.loads(json.dumps(plan))
    p4["run_optimization_args"]["wait_timeout"] = 30
    exc4 = raises(acceptance_opt.PlanError,
                  lambda: acceptance_opt.validate_plan(p4))
    contains(str(exc4), "wait_timeout", "块内 wait_timeout 按未知键拒绝并点名")
    # 顶层 wait_timeout 合法（形状二旋钮位）
    p5 = json.loads(json.dumps(plan))
    p5["wait_timeout"] = 25
    acceptance_opt.validate_plan(p5)


def test_nested_plan_e2e():
    """⑬ 嵌套 plan（真产物形状）端到端：main 全链路不 KeyError，退出码 0。

    预算缩到 3 个仿真保持离线速度，假件提供嵌套 plan 需要的 S 参数和频段。
    """
    import acceptance_workspace  # noqa: E402

    ws_root = os.path.join(DATA_DIR, "acc_ws_b_e2e")
    plan = acceptance_workspace.build_plan(ws_root)
    plan["run_optimization_args"]["budget"] = {"max_sims": 3, "wall_clock_s": 60}
    fake = FakeToolServer(ws_root)
    r = run_e2e(plan, job_id="lbl-nested-001", fake=fake)
    eq(r["rc"], acceptance_opt.EXIT_OK, "嵌套 plan e2e 退出码 0")
    ok(r["evidence"] is not None, "嵌套 plan e2e 写了证据文件")
    ev = r["evidence"]
    eq(ev["job"]["state"], "done", "嵌套 plan e2e 终态 done")
    eq(ev["job"]["partial"], False, "partial=False")
    eq(ev["job"]["n_points"], 3, "预算 3 个仿真 → 3 个点")
    contains(r["out"], "验收结果: PASS", "stdout 给人话结论")


if __name__ == "__main__":
    raise SystemExit(run(globals()))
