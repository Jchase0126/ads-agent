"""backend/optimization_job.py 的离线单元测试。

覆盖点（契约《docs/specs/优化回路接口契约.md》§1.2 与第 5 节相关条目）：
  1. spec_sha256 冻结：freeze_spec 先算哈希再盖 frozen_at/spec_sha256，
     哈希不含这两键本身；同 spec 两次冻结哈希一致；篡改任一业务键后
     重算哈希必然不同（防抵赖）。
  2. 状态机：planned→running→done|stopped|failed|cancelled|timed_out
     全部合法迁移各走一遍；planned 直接跳 done、终态再迁移等非法迁移
     抛 IllegalTransition；mark_stopped/mark_done/mark_timed_out/mark_failed
     都置 partial=True（partial 语义：只有 done 才可能完整成功，其中
     stop_reason=budget_sims/converged 视为"按计划收尾"）。
  3. 进度与点行：add_point 自动补 point_id 与缺省键；note_best 分数
     越小越好（刷新返回 True，否则 False）；progress 缺省键齐全。
  4. 落盘与恢复：save→load 往返字段一致；旧文件替换后留 .bak；主文件
     损坏时 load_job_ex 自动回退 .bak（recovered_from_backup=True）；
     两者都坏时返回 (None, info) 且 info 标注损坏；job_id 白名单清洗
     （路径穿越字符被剔除）。
  5. verify_spec：objectives 非空、direction 合法、log 维区间为正、
     budget 上限（wall_clock_s ≤ 14400）等校验各触一条。

运行：python tests/test_optimization_job.py
      （或 python -m unittest tests.test_optimization_job -v）
全程离线：不触 ADS，不依赖队友 B/C 的模块。
"""

import json
import os
import sys

sys.path.insert(0, "tests")  # _harness 与本测试文件同目录
from _harness import add_path, contains, eq, ne, not_contains, ok, raises, run

add_path("backend")
import optimization_job as oj


def _base_spec():
    """一份合法的最小 spec（各测试按需改字段）。"""
    return {
        "workspace": r"D:\ws\demo_wrk",
        "library": "AntLib",
        "cell": "patch_w4",
        "view": "schematic",
        "parameter_space": {
            "W": {"min": 2.0, "max": 8.0, "unit": "mm"},
            "L": {"min": 10.0, "max": 30.0, "unit": "mm", "log": False},
        },
        "objectives": [
            {"expr": "S11_dB", "direction": "minimize", "weight": 1.0},
        ],
        "constraints": [
            {"expr": "S11_dB", "op": "<=", "value": -10.0},
        ],
        "method": "bayes",
        "budget": {"max_sims": 12, "wall_clock_s": 600},
        "seed": 7,
    }


# ---------------------------------------------------------------------------
# 1. spec 冻结与哈希
# ---------------------------------------------------------------------------

def test_freeze_spec_fills_sha_and_frozen_at():
    spec = _base_spec()
    frozen = oj.freeze_spec(dict(spec))
    ok(isinstance(frozen.get("frozen_at"), str) and frozen["frozen_at"],
       "freeze_spec 必须盖 frozen_at 时间戳")
    ok(isinstance(frozen.get("spec_sha256"), str)
       and len(frozen["spec_sha256"]) == 64,
       "freeze_spec 必须盖 64 位 spec_sha256")
    # 哈希只覆盖业务键：从冻结结果里剔除两个元数据键重算必须一致
    again = oj.spec_sha256(frozen)
    eq(again, frozen["spec_sha256"], "spec_sha256 应可由冻结结果复算出来")
    # 同一业务内容两次冻结（不同时间戳）哈希一致
    frozen2 = oj.freeze_spec(dict(spec))
    eq(frozen2["spec_sha256"], frozen["spec_sha256"],
       "同一 spec 两次冻结哈希必须一致（键序无关）")


def test_spec_sha256_order_insensitive_and_tamper_detecting():
    spec = _base_spec()
    a = dict(spec)
    b = dict(reversed(list(spec.items())))  # 键序不同
    eq(oj.spec_sha256(a), oj.spec_sha256(b),
       "哈希必须对键序不敏感（sort_keys）")
    tampered = dict(spec)
    tampered["budget"] = {"max_sims": 99, "wall_clock_s": 600}
    ne(oj.spec_sha256(tampered), oj.spec_sha256(spec),
       "篡改 budget 后哈希必须变化（冻结防抵赖）")
    tampered2 = dict(spec)
    tampered2["objectives"] = [
        {"expr": "S21_dB", "direction": "minimize", "weight": 1.0}]
    ne(oj.spec_sha256(tampered2), oj.spec_sha256(spec),
       "篡改 objectives 后哈希必须变化")


def test_verify_spec_rejects_bad_shapes():
    spec = _base_spec()
    oj.verify_spec(oj.freeze_spec(dict(spec)))  # 合法不抛
    bad = dict(_base_spec()); bad["objectives"] = []
    raises(ValueError, lambda: oj.verify_spec(oj.freeze_spec(bad)),
           "objectives 为空必须拒绝")
    bad = dict(_base_spec())
    bad["objectives"] = [{"expr": "x", "direction": " downwards"}]
    raises(ValueError, lambda: oj.verify_spec(oj.freeze_spec(bad)),
           "direction 非法必须拒绝")
    bad = dict(_base_spec())
    bad["parameter_space"] = {
        "W": {"min": 2.0, "max": 8.0, "unit": "mm"},
        "L": {"min": 0.0, "max": 30.0, "unit": "mm", "log": True},
    }
    raises(ValueError, lambda: oj.verify_spec(oj.freeze_spec(bad)),
           "log 维区间含非正值必须拒绝")
    bad = dict(_base_spec())
    bad["budget"] = {"max_sims": 12, "wall_clock_s": 999999}
    raises(ValueError, lambda: oj.verify_spec(oj.freeze_spec(bad)),
           "wall_clock_s 超上限必须拒绝")
    bad = dict(_base_spec())
    bad["method"] = "genetic"
    raises(ValueError, lambda: oj.verify_spec(oj.freeze_spec(bad)),
           "未知 method 必须拒绝")


# ---------------------------------------------------------------------------
# 2. 状态机
# ---------------------------------------------------------------------------

def _fresh_job():
    return oj.OptimizationJob(spec=oj.freeze_spec(_base_spec()))


def test_state_machine_happy_paths():
    # done 路线
    j = _fresh_job()
    eq(j.state, oj.STATE_PLANNED, "新作业从 planned 起步")
    eq(j.partial, False, "新作业 partial 初始为 False")
    j.mark_running()
    eq(j.state, oj.STATE_RUNNING, "running 迁移")
    j.mark_done(oj.STOP_BUDGET_SIMS)
    eq(j.state, oj.STATE_DONE, "done 迁移")
    eq(j.stop_reason, oj.STOP_BUDGET_SIMS, "done 携带 stop_reason")
    eq(j.partial, False, "budget_sims 正常收尾不是 partial")
    j.mark_done(oj.STOP_CONVERGED)
    eq(j.stop_reason, oj.STOP_CONVERGED, "终态内改 stop_reason 不迁移状态")
    # stopped 路线：partial=True
    j = _fresh_job(); j.mark_running()
    j.mark_stopped(oj.STOP_DESIGN_CHANGED)
    eq(j.state, oj.STATE_STOPPED, "stopped 迁移")
    ok(j.partial is True, "design_changed 停止必须 partial=True")
    # cancelled
    j = _fresh_job(); j.mark_running()
    j.mark_cancelled()
    eq(j.state, oj.STATE_CANCELLED, "cancelled 迁移")
    ok(j.partial is True, "取消必须 partial=True")
    # timed_out
    j = _fresh_job(); j.mark_running()
    j.mark_timed_out()
    eq(j.state, oj.STATE_TIMED_OUT, "timed_out 迁移")
    eq(j.stop_reason, oj.STOP_BUDGET_WALL, "timed_out 的 stop_reason=budget_wall")
    ok(j.partial is True, "超时必须 partial=True")
    # failed
    j = _fresh_job(); j.mark_running()
    j.mark_failed("boom")
    eq(j.state, oj.STATE_FAILED, "failed 迁移")
    ok("boom" in (j.error or ""), "mark_failed 记录错误信息")
    ok(j.partial is True, "failed 必须 partial=True")


def test_state_machine_illegal_transitions():
    j = _fresh_job()
    raises(oj.IllegalTransition, lambda: j.mark_done(oj.STOP_BUDGET_SIMS),
           "planned 直接 done 必须拒绝（必须先 running）")
    raises(oj.IllegalTransition, j.mark_cancelled,
           "planned 直接 cancelled 必须拒绝")
    j.mark_running()
    j.mark_done(oj.STOP_BUDGET_SIMS)
    raises(oj.IllegalTransition, j.mark_running, "终态不能再转 running")
    raises(oj.IllegalTransition, j.mark_cancelled, "终态不能再转 cancelled")
    raises(oj.IllegalTransition, lambda: j.mark_stopped(oj.STOP_FAILURE_RATE),
           "终态不能再转 stopped")
    raises(oj.IllegalTransition, j.mark_timed_out, "终态不能再转 timed_out")


def test_stop_reason_wordlist():
    for reason in (oj.STOP_DESIGN_CHANGED, oj.STOP_BUDGET_SIMS,
                   oj.STOP_BUDGET_WALL, oj.STOP_CONVERGED,
                   oj.STOP_USER_CANCEL, oj.STOP_FAILURE_RATE):
        ok(reason in oj.STOP_REASONS, f"词表必须含契约 stop_reason {reason}")


# ---------------------------------------------------------------------------
# 3. 进度与点行
# ---------------------------------------------------------------------------

def test_add_point_and_progress_defaults():
    j = _fresh_job()
    for key, default in (("sims_done", 0), ("sims_requested", 0),
                         ("batches", 0)):
        ok(key in j.progress, f"progress 缺省必须含 {key}")
    ok("best_objective" in j.progress and "best_point_id" in j.progress,
       "progress 缺省必须含 best_objective/best_point_id")
    pid = j.add_point({"params": [3.0, 12.0], "state": "done"})
    ok(pid and len(j.points) == 1, "add_point 返回并追加点行")
    eq(j.points[0]["point_id"], pid, "点行带自动生成的 point_id")
    for key in ("objective", "metrics", "simulation_id", "error",
                "out_of_envelope"):
        ok(key in j.points[0], f"点行缺省必须补 {key}")
    eq(j.points[0]["objective"], None, "点行 objective 缺省 None")


def test_note_best_is_min_first():
    j = _fresh_job()
    p1 = j.add_point({"params": [1, 1], "objective": 5.0, "state": "done"})
    ok(j.note_best(p1, 5.0) is True, "首个有效分数必须刷新最优")
    eq(j.progress["best_objective"], 5.0)
    p2 = j.add_point({"params": [2, 2], "objective": 3.0, "state": "done"})
    ok(j.note_best(p2, 3.0) is True, "更小分数必须刷新")
    eq(j.progress["best_point_id"], p2)
    p3 = j.add_point({"params": [3, 3], "objective": 4.0, "state": "done"})
    ok(j.note_best(p3, 4.0) is False, "更大分数不刷新（越小越好）")
    eq(j.progress["best_objective"], 3.0, "最优分数保持 3.0")


# ---------------------------------------------------------------------------
# 4. 序列化与落盘
# ---------------------------------------------------------------------------

def test_to_dict_from_dict_roundtrip():
    j = _fresh_job()
    j.mark_running()
    pid = j.add_point({"params": [2.5, 15.0], "objective": -12.5,
                       "state": "done", "simulation_id": "sim_abc",
                       "out_of_envelope": False})
    j.note_best(pid, -12.5)
    j.progress["sims_done"] = 1
    j.progress["sims_requested"] = 1
    j.design_fingerprint = "abcdef1234567890"
    data = j.to_dict()
    ok(isinstance(data, dict) and data["job_id"] == j.job_id,
       "to_dict 产出含 job_id 的字典")
    j2 = oj.OptimizationJob.from_dict(json.loads(json.dumps(data)))
    eq(j2.job_id, j.job_id, "job_id 往返一致")
    eq(j2.state, oj.STATE_RUNNING, "state 往返一致")
    eq(j2.spec, j.spec, "spec 往返一致（含 spec_sha256）")
    eq(j2.progress, j.progress, "progress 往返一致")
    eq(j2.points, j.points, "points 往返一致")
    eq(j2.design_fingerprint, "abcdef1234567890", "基线指纹往返一致")


def test_from_dict_tolerates_missing_keys():
    minimal = {"job_id": "opt_abcdefghijkl", "spec": {}}
    j = oj.OptimizationJob.from_dict(minimal)
    eq(j.state, oj.STATE_PLANNED, "缺 state 补 planned")
    ok(j.points == [] and isinstance(j.progress, dict),
       "缺 points/progress 补空缺省")


def test_save_load_roundtrip_and_backup():
    j = _fresh_job()
    j.mark_running()
    j.add_point({"params": [3.3, 11.1], "state": "done"})
    j.save()
    path = oj._job_path(None, j.job_id)  # root=None → data_root()/optimization_jobs
    ok(os.path.isfile(path), "save 后主文件存在")
    loaded = oj.load_job(j.job_id)
    eq(loaded.job_id, j.job_id, "load 按 job_id 还原")
    eq(loaded.state, oj.STATE_RUNNING, "load 还原 state")
    # 二次 save：旧文件应留 .bak
    j.add_point({"params": [4.4, 12.2], "state": "done"})
    j.save()
    ok(os.path.isfile(path + ".bak"), "二次 save 必须给旧文件留 .bak")
    bak = json.load(open(path + ".bak", encoding="utf-8"))
    eq(len(bak["points"]), 1, ".bak 是上一版内容（1 个点）")
    eq(len(oj.load_job(j.job_id).points), 2, "主文件是新版（2 个点）")


def test_load_job_ex_recovers_from_bak():
    j = _fresh_job()
    j.mark_running()
    j.add_point({"params": [1.0, 2.0], "state": "done"})
    j.save()
    path = oj._job_path(None, j.job_id)
    j.add_point({"params": [3.0, 4.0], "state": "done"})
    j.save()
    # 主文件写坏 → load_job_ex 应回退 .bak
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("{corrupted json!!")
    job, info = oj.load_job_ex(path)
    eq(info.get("corrupt"), True, "info 标注主文件损坏")
    eq(info.get("recovered_from_backup"), True, "info 标注已从 .bak 恢复")
    ok(job is not None and len(job.points) == 1,
       "恢复出的是 .bak 里那份（1 个点）")
    # 两个文件都坏 → (None, info)
    with open(path + ".bak", "w", encoding="utf-8") as fh:
        fh.write("also broken")
    job2, info2 = oj.load_job_ex(path)
    ok(job2 is None, "两份都坏时 job 为 None")
    ok(info2.get("corrupt") or info2.get("error"),
       "info 如实标注不可恢复")


def test_job_path_sanitizes_id():
    root = oj.optimization_jobs_dir()  # root=None 时的真实作业目录
    p = oj._job_path(None, "../evil/x")
    not_contains(p, "..", "job_id 白名单清洗必须剔除路径穿越片段")
    p2 = oj._job_path(None, "opt_abc;del")
    not_contains(p2, ";", "job_id 白名单清洗剔除特殊字符")
    ok(os.path.dirname(p2) == root, "清洗后仍落在作业目录内")


def test_stop_detail_channel_r5():
    """R5：done 的停止详情走 stop_detail，与 error 语义分离。

    契约疑点裁决（lead m00617）：error 只装真异常/中断详情；成功收尾的
    停止理由（如 "连续 3 批无改进"）必须独立成字段，否则验收闸门
    （见 error 即判失败）会把 converged 的成功作业误判成失败。
    向后兼容：旧作业文件没有 stop_detail 键 → 读为 ""。
    """
    j = _fresh_job()
    eq(j.stop_detail, "", "新作业 stop_detail 初始为空串")
    # done + 详情 → 进 stop_detail，不进 error
    j.mark_running()
    j.mark_done(oj.STOP_CONVERGED, stop_detail="连续 3 批无改进")
    eq(j.state, oj.STATE_DONE, "状态机语义不变：done")
    eq(j.stop_reason, oj.STOP_CONVERGED, "stop_reason 照常登记")
    eq(j.stop_detail, "连续 3 批无改进", "done 的详情落 stop_detail")
    eq(j.error, None, "done 绝不写 error")
    # to_dict/from_dict 往返带上 stop_detail
    j2 = oj.OptimizationJob.from_dict(j.to_dict())
    eq(j2.stop_detail, "连续 3 批无改进", "序列化往返保留 stop_detail")
    eq(j2.error, None, "往返不污染 error")
    # 非 done 终态不占用该通道：stopped 的详情照旧进 error
    j3 = _fresh_job()
    j3.mark_running()
    j3.mark_stopped(oj.STOP_DESIGN_CHANGED)
    j3.error = "design_fingerprint 变化（aa → bb）"
    eq(j3.stop_detail, "", "stopped 不写 stop_detail")
    ok(j3.error, "stopped 的中断详情照旧进 error")
    # 旧作业文件（无 stop_detail 键）可加载 → 补空串
    legacy = j.to_dict()
    legacy.pop("stop_detail")
    j4 = oj.OptimizationJob.from_dict(legacy)
    eq(j4.stop_detail, "", "缺 stop_detail 键的旧文件读为空串（向后兼容）")


# ---------------------------------------------------------------------------
# 2026-11-29 地基修复：spec 形状校验 / 冻结哈希覆盖新键 / 随机 seed / 启动恢复
# ---------------------------------------------------------------------------

def _hinted_spec(**over):
    """带指标提示键与新增顶层键的合法 spec（A1/A3/A4）。"""
    spec = _base_spec()
    spec.update({
        "seed": 20261129,
        "snap_standard_values": True,
        "snap_series": "E12",
        "objectives": [
            {"expr": "dB(S(2,1))", "direction": "maximize", "weight": 1.0,
             "band": {"start_hz": 2.3e9, "stop_hz": 2.5e9}},
            {"expr": "dB(S(1,1))", "direction": "minimize", "weight": 0.5,
             "kind": "max_in_band", "band": {"start_hz": 2.3e9, "stop_hz": 2.5e9},
             "target": -15.0, "unit": "dB"},
            {"expr": "NF", "direction": "minimize",
             "kind": "value_at", "at_hz": 2.4e9},
        ],
        "constraints": [
            {"expr": "dB(S(2,1))", "op": ">=", "value": -10.0,
             "band": {"start_hz": 2.3e9, "stop_hz": 2.5e9}},
            {"expr": "dB(S(2,1))", "op": ">=", "value": 0.0,
             "kind": "bandwidth_above", "threshold": -10.0,
             "band": {"start_hz": 2.3e9, "stop_hz": 2.5e9}},
        ],
    })
    spec.update(over)
    return spec


def test_validate_spec_accepts_hint_keys_and_new_keys():
    """A1/A3/A4：提示键（规范化 band / kind / at_hz / threshold ...）与
    seed、snap 键都是合法 spec 形状，verify_spec 必须放行。"""
    frozen = oj.freeze_spec(_hinted_spec())
    eq(oj.verify_spec(frozen), True, "带提示键的冻结 spec 必须通过双重校验")
    # 不带任何新键的旧 spec 照旧合法（向后兼容）
    eq(oj.verify_spec(oj.freeze_spec(_base_spec())), True, "旧形状 spec 不受影响")


def test_validate_spec_rejects_bad_hint_keys():
    """A1：条目里不认识的键、未规范化的 band、非法 kind 等一律拒绝并点名。"""
    def _reject(mutate, *fragments):
        bad = _hinted_spec()
        mutate(bad)
        exc = raises(ValueError, lambda: oj.verify_spec(oj.freeze_spec(bad)))
        for frag in fragments:
            contains(str(exc), frag)

    _reject(lambda s: s["objectives"][0].__setitem__("bands", {"start": 1}),
            "objectives[0]", "bands", "允许的键")
    _reject(lambda s: s["objectives"][0].__setitem__("band",
                                                     {"start": 2.3, "stop": 2.5, "unit": "GHz"}),
            "objectives[0].band", "start_hz")
    _reject(lambda s: s["objectives"][0].__setitem__("band", {"start_hz": 2.5e9, "stop_hz": 2.3e9}),
            "start_hz < stop_hz")
    _reject(lambda s: s["objectives"][0].__setitem__("band", {"start_hz": 0.0, "stop_hz": 2.3e9}),
            "均为正")
    _reject(lambda s: s["objectives"][0].__setitem__("band", {"start_hz": 2.3e9}),
            "objectives[0].band")
    _reject(lambda s: s["objectives"][1].__setitem__("kind", "rms_in_band"),
            "objectives[1].kind", "min_in_band")
    _reject(lambda s: s["objectives"][2].__setitem__("at_hz", "2.4e9"), "at_hz")
    _reject(lambda s: s["constraints"][0].__setitem__("weight", 1.0), "constraints[0]", "weight")
    _reject(lambda s: s["objectives"][1].__setitem__("unit", ""), "objectives[1].unit")
    # 顶层新键的类型校验
    _reject(lambda s: s.__setitem__("snap_series", "E96"), "snap_series")
    _reject(lambda s: s.__setitem__("snap_standard_values", "yes"), "snap_standard_values")
    _reject(lambda s: s.__setitem__("seed", True), "seed")
    _reject(lambda s: s.__setitem__("seed", "7"), "seed")


def test_spec_hash_covers_new_keys():
    """A1/A3/A4：冻结哈希覆盖 band/kind/seed/snap —— 事后改动任一项都能被发现。"""
    frozen = oj.freeze_spec(_hinted_spec())
    eq(oj.verify_spec(frozen), True)

    def _tampered(mutate):
        bad = oj.freeze_spec(_hinted_spec())
        mutate(bad)   # 不重算哈希 = 模拟事后偷改
        return bad

    for label, mutate in (
            ("band", lambda s: s["objectives"][0]["band"].__setitem__("stop_hz", 2.6e9)),
            ("kind", lambda s: s["objectives"][1].__setitem__("kind", "min_in_band")),
            ("at_hz", lambda s: s["objectives"][2].__setitem__("at_hz", 2.5e9)),
            ("threshold", lambda s: s["constraints"][1].__setitem__("threshold", -20.0)),
            ("seed", lambda s: s.__setitem__("seed", 1)),
            ("snap_series", lambda s: s.__setitem__("snap_series", "E24")),
            ("snap_standard_values",
             lambda s: s.__setitem__("snap_standard_values", False))):
        bad = _tampered(mutate)
        ne(oj.spec_sha256(bad), frozen["spec_sha256"], f"改 {label} 必须改变哈希")
        eq(oj.verify_spec(bad), False, f"改 {label} 后冻结校验必须失败")
    # 哈希对"规范化前后"敏感：同一频段的两种写法不是同一份 spec
    legacy = oj.freeze_spec(_hinted_spec())
    ne(legacy["spec_sha256"], oj.freeze_spec(_base_spec())["spec_sha256"],
       "不同 spec 哈希不同（自检）")


def test_new_seed_is_non_constant():
    """A4：缺省种子必须非常量、为正整数，且落在 numpy/random 都接受的范围内。"""
    seeds = {oj.new_seed() for _ in range(64)}
    ok(len(seeds) >= 60, f"64 次生成的种子应几乎各不相同（去重后 {len(seeds)}）")
    for seed in seeds:
        ok(isinstance(seed, int) and not isinstance(seed, bool), "seed 是 int")
        ok(1 <= seed < 2 ** 31, f"seed 落在 [1, 2^31) 内：{seed}")


def test_recover_interrupted_jobs_marks_running_as_stopped():
    """A6：后端启动时把盘上残留的 running 作业标为 stopped，已完成点保留。"""
    import shutil
    import tempfile
    root = tempfile.mkdtemp(prefix="opt_recover_")
    try:
        # ① running + 2 个已完成点（后端在作业执行中退出的现场）
        running = oj.OptimizationJob(spec=oj.freeze_spec(_base_spec()), job_id="opt_running01")
        running.mark_running()
        p1 = running.add_point({"params": {"W": 3.0, "L": 12.0}, "objective": -12.5,
                                "state": "done", "feasible": True})
        running.add_point({"params": {"W": 4.0, "L": 13.0}, "objective": None,
                           "state": "failed", "feasible": False})
        running.note_best(p1, -12.5)
        running.progress["sims_done"] = 2
        oj.save_job(root, running)
        # ② done 作业：不许动
        done = oj.OptimizationJob(spec=oj.freeze_spec(_base_spec()), job_id="opt_done00001")
        done.mark_running()
        done.mark_done(oj.STOP_BUDGET_SIMS)
        oj.save_job(root, done)
        # ③ planned：start_job 落盘后线程没起跑就退出了，同样不会自己醒来
        planned = oj.OptimizationJob(spec=oj.freeze_spec(_base_spec()), job_id="opt_planned1")
        oj.save_job(root, planned)

        eq(oj.recover_interrupted_jobs(root), ["opt_planned1", "opt_running01"],
           "只处理 running 与 planned，按 job_id 排序")
        loaded = oj.load_job(root, "opt_running01")
        eq(loaded.state, oj.STATE_STOPPED, "running → stopped")
        eq(loaded.stop_reason, oj.STOP_INTERRUPTED_BY_RESTART, "stop_reason=interrupted_by_restart")
        ok(loaded.partial is True, "中断的作业绝不报完整成功")
        eq(len(loaded.points), 2, "已完成点原样保留")
        eq(loaded.points[0]["point_id"], p1, "点的 point_id 不变")
        eq(loaded.progress["best_point_id"], p1, "最优登记保留")
        eq(loaded.points[0]["state"], "done", "已完成点仍是 done")
        contains(loaded.error or "", "中断", "error 说清是重启中断")
        contains(loaded.error or "", "不会自行续跑", "不自动续跑")
        eq(loaded.progress["sims_done"], 2, "进度不动（没有证据表明它跑完了）")
        loaded_done = oj.load_job(root, "opt_done00001")
        eq(loaded_done.state, oj.STATE_DONE, "终态作业不受启动恢复影响")
        eq(loaded_done.error, None, "done 作业的 error 不被污染")
        eq(loaded_done.stop_reason, oj.STOP_BUDGET_SIMS)
        loaded_planned = oj.load_job(root, "opt_planned1")
        eq(loaded_planned.state, oj.STATE_STOPPED, "planned 同样标 stopped")
        eq(loaded_planned.stop_reason, oj.STOP_INTERRUPTED_BY_RESTART)
        eq(oj.recover_interrupted_jobs(root), [], "再跑一次恢复不重复处理")
        ok(oj.STOP_INTERRUPTED_BY_RESTART in oj.STOP_REASONS, "新 stop_reason 进词表")
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_recover_interrupted_jobs_keeps_good_backup():
    """A6：主文件损坏、靠 .bak 恢复出的 running 作业照常标记，且不毁掉那份
    完好的 .bak。"""
    import shutil
    import tempfile
    root = tempfile.mkdtemp(prefix="opt_recover_bak_")
    try:
        job = oj.OptimizationJob(spec=oj.freeze_spec(_base_spec()), job_id="opt_bak000001")
        job.mark_running()
        job.add_point({"params": {"W": 3.0, "L": 12.0}, "state": "done"})
        oj.save_job(root, job)
        path = oj._job_path(root, job.job_id)   # 此时主文件=1 个点的 running 版
        job.add_point({"params": {"W": 4.0, "L": 13.0}, "state": "done"})
        oj.save_job(root, job)                  # 再存：旧版进 .bak
        ok(os.path.isfile(path + ".bak"), "前提：.bak 存在")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("{corrupted")               # 主文件写坏（只剩 .bak 可用）
        before = open(path + ".bak", "rb").read()
        eq(oj.recover_interrupted_jobs(root), [job.job_id], "从 .bak 恢复并标记")
        loaded, info = oj.load_job_ex(path)
        eq(info.get("corrupt"), False, "主文件已被修复为可读")
        eq(loaded.state, oj.STATE_STOPPED, "恢复出的作业已标 stopped")
        eq(len(loaded.points), 1, "恢复出的是 .bak 那一版（1 个点）")
        eq(open(path + ".bak", "rb").read(), before, "完好的 .bak 必须原样保留")
        # 两份都坏：无能为力，跳过且不抛
        with open(path + ".bak", "w", encoding="utf-8") as fh:
            fh.write("also broken")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("broken too")
        eq(oj.recover_interrupted_jobs(root), [], "不可读的文件如实跳过")
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_startup_recovery_is_wired_in_server_main():
    """A6：server.main 的启动恢复段必须调用优化作业恢复（只读源码核对）。"""
    with open(os.path.join(os.path.dirname(oj.__file__), "server.py"), encoding="utf-8") as f:
        source = f.read()
    contains(source, "oj_mod.recover_interrupted_jobs()", "server.py 启动恢复必须调用")
    main_body = source[source.index("def main():"):]
    recovery = main_body.index("recover_interrupted_jobs()")
    serve = main_body.index("server.serve_forever()")
    ok(recovery < serve, "恢复必须发生在对外服务之前")


# ---------------------------------------------------------------------------
# 覆盖点小结（对应契约第 5 节）：spec 冻结哈希、状态机全部迁移与非法迁移、
# partial 语义、点行/进度、save/.bak/损坏恢复、job_id 白名单 —— 全离线。
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    sys.exit(run(globals()))
