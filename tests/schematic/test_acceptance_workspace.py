"""离线测试：tools/acceptance_workspace.py（优化回路实机验收 B 路）。

不连 toolserver、不启 ADS、不创建任何真实 ADS workspace 目录。
验证：plan schema / 指标口径与 design_metrics 对齐 / objectives-constraints
与 run_optimization 校验函数一致 / workspace 路径隔离 / 电路可行域。
"""
import copy
import json
import ntpath
from types import SimpleNamespace
from unittest.mock import patch
import os
import subprocess
import sys
import tempfile

from _harness import PROJECT_ROOT, add_path, ok, eq, ne, contains, raises, run

add_path("tools")
add_path("backend")

import acceptance_workspace as aw  # noqa: E402

# 模块级只建一次计划（build_plan 是纯函数，多次构造结果一致）。
_PLAN = aw.build_plan()
_SCRIPT = os.path.join(PROJECT_ROOT, "tools", "acceptance_workspace.py")


# 验收工具明确要求 Windows 盘符。非 Windows 仅在受测模块内模拟路径语义，
# 文件读写和子进程仍使用宿主系统；另测原生 POSIX 路径确实会被生产代码拒绝。
_TEST_ROOT = str(PROJECT_ROOT) if os.name == "nt" else ntpath.join("D:/", "repo", "ads_agent")
_TEST_OS = os if os.name == "nt" else SimpleNamespace(path=ntpath, sep=ntpath.sep)


def _cli(*args):
    if os.name == "nt":
        return [sys.executable, _SCRIPT, *args]
    bootstrap = (
        "import ntpath,sys,types; "
        "sys.path.insert(0, 'tools'); import acceptance_workspace as aw; "
        "aw.os=types.SimpleNamespace(path=ntpath,sep=ntpath.sep); "
        "aw.PROJECT_ROOT=sys.argv[1]; sys.exit(aw.main(sys.argv[2:]))"
    )
    return [sys.executable, "-c", bootstrap, _TEST_ROOT, *args]


def test_native_path_guard():
    if os.name != "nt":
        raises(ValueError, lambda: aw.check_workspace_isolation(aw.DEFAULT_WORKSPACE_PATH))
        raises(ValueError, lambda: aw.check_workspace_isolation("/tmp/ads_agent_acc"))
    else:
        aw.check_workspace_isolation(aw.DEFAULT_WORKSPACE_PATH)


@patch.object(aw, "os", _TEST_OS)
@patch.object(aw, "PROJECT_ROOT", _TEST_ROOT)
def test_plan_builds_and_self_validates():
    plan = aw.build_plan()
    eq(aw.validate_plan(plan), [], "build_plan 产物必须通过自身校验")
    eq(plan["plan_version"], aw.PLAN_VERSION)
    # JSON 往返（写盘/传输后）仍可机读、仍通过校验
    round_trip = json.loads(json.dumps(plan, ensure_ascii=False))
    eq(aw.validate_plan(round_trip), [], "JSON 往返后校验必须仍通过")
    eq(round_trip, plan, "JSON 往返不得改变计划内容")


def test_plan_schema_and_steps():
    ws = _PLAN["workspace"]
    eq(ws["path"], aw.DEFAULT_WORKSPACE_PATH)
    eq(ws["library"], "acc_lib")
    eq(ws["cell"], "acc_rc_lowpass")
    eq(ws["view"], "schematic")
    eq([s["tool"] for s in _PLAN["steps"]],
       ["create_workspace", "build_schematic", "run_optimization"])
    # run_optimization args 全文：顶层键与 steps 引用同一份内容
    eq(_PLAN["run_optimization_args"], _PLAN["steps"][2]["args"])
    # 建图步与 workspace 一致
    eq(_PLAN["steps"][0]["args"]["path"], ws["path"])
    eq(_PLAN["steps"][0]["args"]["library"], ws["library"])
    eq(_PLAN["steps"][1]["args"]["library"], ws["library"])
    eq(_PLAN["steps"][1]["args"]["cell"], ws["cell"])


def test_metric_kinds_align_design_metrics():
    """metric_plan 的 kind 必须在 design_metrics.KINDS 白名单内，且与
    opt_orchestrator._metric_spec 对 plan 条目的真实翻译逐字段一致。"""
    import design_metrics
    import opt_orchestrator
    mp = _PLAN["metric_plan"]
    for m in mp["objectives"] + mp["constraints"]:
        ok(m["kind"] in design_metrics.KINDS,
           f"kind {m['kind']!r} 不在 design_metrics.KINDS {design_metrics.KINDS}")
    ro = _PLAN["run_optimization_args"]
    m1 = opt_orchestrator._metric_spec("obj", 0, ro["objectives"][0], "maximize")
    eq(m1, mp["objectives"][0], "objective0 翻译（maximize+band→min_in_band）")
    m2 = opt_orchestrator._metric_spec("obj", 1, ro["objectives"][1], "minimize")
    eq(m2, mp["objectives"][1], "objective1 翻译（显式 kind=flatness_in_band）")
    c0 = opt_orchestrator._metric_spec("con", 0, ro["constraints"][0], "minimize")
    eq(c0, mp["constraints"][0], "constraint 翻译（<=+band→max_in_band）")


def test_synthetic_traces_evaluate():
    """201 点合成曲线（ABCD 模型、名义点 R1=10/C1=2pF）过 design_metrics.evaluate：
    objectives expr 可判、constraint 判定通过 —— 电路与指标口径对齐的实证。"""
    import design_job
    import design_metrics
    freqs = aw.scan_freqs_hz()
    eq(len(freqs), 201)
    s11, s21 = [], []
    for f in freqs:
        a, b = aw.rc_lowpass_sparams(f, 10.0, 2e-12)
        s11.append(a)
        s21.append(b)
    traces = {
        "dB(S(2,1))": {"x": freqs, "y": s21, "x_unit": "Hz", "y_unit": "dB"},
        "dB(S(1,1))": {"x": freqs, "y": s11, "x_unit": "Hz", "y_unit": "dB"},
    }
    # normalize_traces 直接消费 {expr: payload}（opt_orchestrator 传 raw["traces"]）
    norm = design_metrics.normalize_traces(traces, max_points=0)
    band = design_job.normalize_band(dict(aw.BAND_GHZ))
    specs = [dict(m) for m in _PLAN["metric_plan"]["objectives"]]
    con = dict(_PLAN["metric_plan"]["constraints"][0])
    con["target"] = -15.0
    con["unit"] = "dB"
    specs.append(con)
    res = design_metrics.evaluate(norm, specs, band=band)
    by_id = {r["id"]: r for r in res["results"]}
    r0, r1, rc = by_id["obj0"], by_id["obj1"], by_id["con0"]
    for r in (r0, r1, rc):
        ok(r["actual"] is not None,
           f"{r['id']} actual 不得为 None（表达式必须可判）")
        ne(r.get("blocked_reason") or "", "expression_missing")
    # objectives 无 target：只影响 pass 判定，actual 照常产出（orchestrator 只取 actual）
    contains(r0.get("blocked_reason") or "", "missing_target_or_value")
    # 名义点数值范围：低通带内最差 S21 约 -0.96 dB@0.5GHz，平坦度约 0.12 dB
    ok(-1.2 < r0["actual"] < -0.75,
       f"min_in_band(S21)={r0['actual']}，预期≈-0.96")
    ok(0.05 < r1["actual"] < 0.25,
       f"flatness={r1['actual']}，预期≈0.12")
    # 约束：名义点带内 S11 最大 ≈ -16.9 dB（可行点的直接证据）
    ok(rc["actual"] <= -15.0,
       f"名义点带内 S11 最大 {rc['actual']} 违反 <= -15 约束")
    eq(rc["pass"], True, "补 target 后约束判定必须为 True")
    summary = res["summary"]
    eq(summary["n_passed"], 1)
    eq(summary["n_unknown"], 2)
    eq(summary["verdict"], "partial")


def test_validator_accepts_plan_args():
    import tools
    args = _PLAN["run_optimization_args"]
    spec, err = tools._validate_run_optimization_args(
        args, {"max_sims": 16, "wall_clock_s": 7200})
    eq(err, None, "plan 的 run_optimization args 必须通过官方校验函数")
    # 2026-11-29 地基修复 A3：吸附开关/系列的生效值也冻结进 spec
    eq(sorted(spec.keys()),
       ["budget", "cell", "constraints", "library", "method", "objectives",
        "parameter_space", "seed", "snap_series", "snap_standard_values",
        "view", "workspace"])
    eq(spec["budget"], {"max_sims": 24, "wall_clock_s": 3600.0})
    eq(spec["method"], "bayes")
    eq(spec["seed"], 2026)
    eq(spec["view"], "schematic")
    eq(spec["snap_standard_values"], False, "吸附缺省关闭（保持旧行为）")
    eq(spec["snap_series"], "E12")
    # A1：band/kind 提示键不再被入口丢弃；band 规范成 {start_hz, stop_hz} 进冻结 spec
    import math
    for entry in spec["objectives"] + spec["constraints"]:
        eq(sorted(entry["band"]), ["start_hz", "stop_hz"], "band 规范成 Hz 形状")
        ok(math.isclose(entry["band"]["start_hz"], 0.1e9, rel_tol=1e-12)
           and math.isclose(entry["band"]["stop_hz"], 0.5e9, rel_tol=1e-12),
           f"band 换算成 Hz：{entry['band']}")
    ok("kind" not in spec["objectives"][0], "未显式给 kind 时不擅自补 kind（口径留给编排器）")
    eq(spec["objectives"][1]["kind"], "flatness_in_band", "显式 kind 原样透传")
    eq([m["expr"] for m in spec["objectives"]],
       [m["expr"] for m in _PLAN["run_optimization_args"]["objectives"]],
       "expr / direction / weight 等基础字段不受影响")
    # 常量镜像防漂移：本地校验规则与 backend/tools.py 必须同步
    eq(aw._WALL_CLOCK_MAX_S, tools._OPT_WALL_CLOCK_MAX_S)
    eq(aw._CONSTRAINT_OPS, tools._OPT_CONSTRAINT_OPS)


def test_validator_rejects_mutations():
    """对 plan args 逐字段破坏，官方校验函数必须每次都拒绝。"""
    import tools
    base = _PLAN["run_optimization_args"]
    opt_cfg = {"max_sims": 16, "wall_clock_s": 7200}

    def mutate(fn):
        a = copy.deepcopy(base)
        fn(a)
        return a

    cases = [
        ("workspace 置空", lambda a: a.__setitem__("workspace", "")),
        ("缺 cell", lambda a: a.pop("cell")),
        ("objectives 空", lambda a: a.__setitem__("objectives", [])),
        ("direction 非法", lambda a: a["objectives"][0].__setitem__("direction", "max")),
        ("expr 置空", lambda a: a["objectives"][0].__setitem__("expr", "")),
        ("min>=max", lambda a: a["parameter_space"].__setitem__(
            "R1", {"min": 200.0, "max": 1.0, "unit": "Ohm"})),
        ("parameter_space 空", lambda a: a.__setitem__("parameter_space", {})),
        ("constraint op 非法", lambda a: a["constraints"][0].__setitem__("op", "!=")),
        ("constraint value 非数值", lambda a: a["constraints"][0].__setitem__("value", "low")),
        ("wall_clock 超上限", lambda a: a["budget"].__setitem__("wall_clock_s", 20000)),
        ("max_sims=1", lambda a: a["budget"].__setitem__("max_sims", 1)),
        ("method 非法", lambda a: a.__setitem__("method", "genetic")),
        ("seed 非整数", lambda a: a.__setitem__("seed", "abc")),
    ]
    for label, fn in cases:
        spec, err = tools._validate_run_optimization_args(mutate(fn), opt_cfg)
        ok(err, f"破坏（{label}）未被官方校验函数拒绝")


@patch.object(aw, "os", _TEST_OS)
@patch.object(aw, "PROJECT_ROOT", _TEST_ROOT)
def test_workspace_isolation():
    """验收工作区绝不等于/嵌套于用户工程路径，也绝不包含项目根。"""
    # 默认路径必须通过（且不触发任何目录创建）
    aw.check_workspace_isolation(aw.DEFAULT_WORKSPACE_PATH)
    root = _TEST_ROOT
    # 等于项目根
    raises(ValueError, lambda: aw.check_workspace_isolation(root))
    # 嵌套于项目根之下（大小写变体同样拒绝）
    raises(ValueError, lambda: aw.check_workspace_isolation(
        ntpath.join(root, "sub", "ws")))
    raises(ValueError, lambda: aw.check_workspace_isolation(
        os.path.join(root.upper(), "elsewhere")))
    # 包含项目根（如盘根）
    raises(ValueError, lambda: aw.check_workspace_isolation(ntpath.dirname(root)))
    raises(ValueError, lambda: aw.check_workspace_isolation("D:\\"))
    raises(ValueError, lambda: aw.check_workspace_isolation("E:\\"))
    # 相对路径 / 空路径
    raises(ValueError, lambda: aw.check_workspace_isolation("relative\\ws"))
    raises(ValueError, lambda: aw.check_workspace_isolation(""))
    # build_plan 对非法路径的产物必须被 validate_plan 抓住
    bad = aw.build_plan(ntpath.join(root, "invade"))
    ok(aw.validate_plan(bad), "嵌套用户工程的计划必须被 validate_plan 拒绝")


def test_feasible_region_sampling():
    """约束可行域非空（≥3 组合可行且含 R1<10 的改善方向），且坏角点确实违约
    —— 约束必须有区分度，否则优化回路验收退化。"""
    band_fs = aw.band_freqs_hz()
    feasible = []
    for r in (1.0, 2.0, 5.0, 10.0, 20.0, 50.0):
        for c_pf in (0.5, 1.0, 2.0, 3.0, 5.0, 8.0, 15.0, 30.0):
            worst_s11 = max(
                aw.rc_lowpass_sparams(f, r, c_pf * 1e-12)[0] for f in band_fs)
            if worst_s11 <= -15.0:
                feasible.append((r, c_pf))
    ok(len(feasible) >= 3,
       f"可行组合仅 {len(feasible)} 个，约束可行域不足以支撑优化验收")
    ok(any(r < 10 for r, _ in feasible),
       "可行域里必须有 R1<10 的点（S21 最大化方向才存在于变量界内）")
    bad_corner = max(
        aw.rc_lowpass_sparams(f, 200.0, 100e-12)[0] for f in band_fs)
    ok(bad_corner > -15.0,
       f"坏角点 (R1=200, C1=100pF) S11={bad_corner} 未违约，约束无区分度")


def test_scan_band_points_alignment():
    scan = _PLAN["circuit"]["s_param_scan"]
    eq(scan["points"], 201)
    eq(scan["start"], "0.1 GHz")
    eq(scan["stop"], "2 GHz")
    eq(scan["step"], "0.0095 GHz")
    # 点数自洽：(stop-start)/step + 1 = 201
    n = round((2.0e9 - 0.1e9) / 0.0095e9) + 1
    eq(n, scan["points"])
    eq(len(aw.scan_freqs_hz()), scan["points"])
    # 目标频段必须落在扫描范围内
    band = _PLAN["metric_plan"]["band"]
    ok(0.1e9 <= band["start"] * 1e9 < band["stop"] * 1e9 <= 2.0e9)
    # 端口号唯一且为 1/2
    instances = _PLAN["steps"][1]["args"]["instances"]
    nums = sorted(i["params"]["Num"] for i in instances
                  if i["master"] == aw.M_TERM)
    eq(nums, ["1", "2"])


def test_var_and_param_references():
    """VAR 变量名 = parameter_space 键；元件参数引用的 token 全部有定义。"""
    bargs = _PLAN["steps"][1]["args"]
    ro = _PLAN["run_optimization_args"]
    eq(bargs["var"]["name"], "VAR1")
    eq(set(bargs["var"]["values"]), set(ro["parameter_space"]),
       "VAR 变量名必须与 parameter_space 键一致（优化器按名写 VAR）")
    refs = set()
    for inst in bargs["instances"]:
        for v in (inst.get("params") or {}).values():
            if v in bargs["var"]["values"]:
                refs.add(v)
    eq(refs, set(bargs["var"]["values"]),
       "每个 VAR 变量都必须被至少一个元件参数引用")
    # 实例名与变量名不撞名（fm_sc_case 惯例，避免歧义）
    inst_names = {i["name"] for i in bargs["instances"]}
    eq(inst_names & set(bargs["var"]["values"]), set(),
       "实例名不得与 VAR 变量同名")
    # master 全部在已验证白名单（fm_sc_case 实测）
    for inst in bargs["instances"]:
        ok(inst["master"] in aw.VERIFIED_MASTERS,
           f"master {inst['master']!r} 不在已验证白名单")


def test_cli_plan_stdout_and_out():
    env = dict(os.environ)
    env.setdefault("ADS_AGENT_DATA_DIR", "")  # 不污染；脚本本身不 import 后端
    env.pop("ADS_AGENT_DATA_DIR", None)
    p1 = subprocess.run(_cli("--plan"),
                        capture_output=True, text=True, timeout=120,
                        cwd=str(PROJECT_ROOT), env=env)
    eq(p1.returncode, 0, f"--plan 退出码非 0：{p1.stderr[:300]}")
    eq(json.loads(p1.stdout), _PLAN, "--plan 的 stdout 必须是完整计划 JSON")
    # --out 写文件
    with tempfile.TemporaryDirectory() as td:
        out_file = os.path.join(td, "plan.json")
        p2 = subprocess.run(
            _cli("--plan", "--out", out_file),
            capture_output=True, text=True, timeout=120,
            cwd=str(PROJECT_ROOT), env=env)
        eq(p2.returncode, 0, f"--out 退出码非 0：{p2.stderr[:300]}")
        ok(os.path.isfile(out_file), "--out 未写出文件")
        with open(out_file, encoding="utf-8") as fh:
            eq(json.load(fh), _PLAN, "--out 文件内容必须是完整计划 JSON")


def test_apply_requires_explicit_yes():
    """--apply 不带 --yes 必须拒绝且绝不触碰后端/网络（本会话不执行真建）。"""
    p = subprocess.run(_cli("--apply"),
                       capture_output=True, text=True, timeout=120,
                       cwd=str(PROJECT_ROOT))
    eq(p.returncode, 2, "无 --yes 的 --apply 必须以退出码 2 拒绝")
    contains(p.stderr, "--yes")
    ok(p.stdout.strip() == "", "拒绝路径不得产生计划输出")


def test_apply_gates_on_workspace_postcondition():
    """note 型半失败防线：create_workspace 返回 success 但缺
    library_created/workspace_open 时，apply_plan 必须当场中止 ——
    stderr 含 notes 原文与缺失字段，退出码非 0，绝不进 step 2。"""
    import contextlib
    import io
    plan = aw.build_plan()

    def fake_broken(name, args):
        eq(name, "create_workspace", "不得越过 step 1")
        # R6 真实形状：无 ok 键、无 error 键，note 是半失败痕迹
        return {"created": True, "note": "库 acc_lib 创建失败: disk full"}

    buf = io.StringIO()
    code = "not-raised"
    try:
        with contextlib.redirect_stderr(buf):
            aw.apply_plan(plan, execute=fake_broken)
    except SystemExit as exc:
        code = exc.code
    ne(code, "not-raised", "后置条件不满足必须以 SystemExit 中止")
    eq(code, 1, "中止退出码必须非 0")
    err = buf.getvalue()
    contains(err, "acc_lib 创建失败", "stderr 必须含 notes 原文")
    contains(err, "library_created", "stderr 必须点名缺失字段")
    contains(err, "workspace_open")
    # 健全返回不拦：门放行后继续 step 2（同样离线，假工具止步 build_schematic）
    calls = []

    def fake_ok(name, args):
        calls.append(name)
        if name == "create_workspace":
            # R6 真实形状：无 ok 键，error 缺失即成功
            return {"created": True, "library_created": aw.LIBRARY,
                    "workspace_open": True, "notes": []}
        return {"ok": True}  # build_schematic 无 error 即过；run_optimization 走 ok 门

    buf2 = io.StringIO()
    with contextlib.redirect_stderr(buf2):
        aw.apply_plan(plan, execute=fake_ok)
    eq(calls, ["create_workspace", "build_schematic", "run_optimization"])
    eq(buf2.getvalue(), "")


def test_apply_gate_treats_ok_as_authoritative():
    """R5+R6：ok 门只约束 run_optimization——ok=True 即成功，error 只作
    备注展示在 stderr，不判失败；ok 缺失或 False 才判失败（stderr 含
    fail_reason/error 原文）。ADS 侧步骤按真实形状放行。"""
    import contextlib
    import io
    plan = aw.build_plan()
    calls = []

    def fake_ok_with_remark(name, args):
        calls.append(name)
        if name == "create_workspace":
            return {"created": True, "library_created": aw.LIBRARY,
                    "workspace_open": True, "notes": []}
        if name == "build_schematic":
            return {"created": True, "notes": []}
        return {"ok": True, "error": "已收敛 (improvement 0.0%)"}

    buf = io.StringIO()
    with contextlib.redirect_stderr(buf):
        results = aw.apply_plan(plan, execute=fake_ok_with_remark)
    eq(calls, ["create_workspace", "build_schematic", "run_optimization"],
       "ok=True+备注 必须走完三步")
    eq(len(results), 3, "三步结果必须齐全")
    contains(buf.getvalue(), "已收敛", "error 备注须展示在 stderr")
    contains(buf.getvalue(), "备注")

    # run_optimization ok 缺失（error 独存）→ 判失败，stderr 含 error 原文
    def fake_missing(name, args):
        if name == "create_workspace":
            return {"created": True, "library_created": aw.LIBRARY,
                    "workspace_open": True, "notes": []}
        return {"created": True}

    def fake_missing_opt(name, args):
        return {"error": "库 acc_lib 创建失败: disk full"}

    def execute_missing(name, args):
        return (fake_missing_opt(name, args) if name == "run_optimization"
                else fake_missing(name, args))

    buf2 = io.StringIO()
    code = "not-raised"
    try:
        with contextlib.redirect_stderr(buf2):
            aw.apply_plan(plan, execute=execute_missing)
    except SystemExit as exc:
        code = exc.code
    ne(code, "not-raised", "run_optimization ok 缺失必须判失败中止")
    eq(code, 1, "中止退出码必须非 0")
    contains(buf2.getvalue(), "库 acc_lib 创建失败", "stderr 须含 error 原文")

    # run_optimization ok=False（带 fail_reason）→ 判失败，stderr 含 fail_reason
    def fake_false_opt(name, args):
        return {"ok": False, "fail_reason": "优化预算耗尽未收敛"}

    def execute_false(name, args):
        return (fake_false_opt(name, args) if name == "run_optimization"
                else fake_missing(name, args))

    buf3 = io.StringIO()
    code = "not-raised"
    try:
        with contextlib.redirect_stderr(buf3):
            aw.apply_plan(plan, execute=execute_false)
    except SystemExit as exc:
        code = exc.code
    ne(code, "not-raised", "run_optimization ok=False 必须判失败中止")
    contains(buf3.getvalue(), "优化预算耗尽未收敛", "stderr 须含 fail_reason")


def test_apply_gate_ad_tools_pass_without_ok():
    """R6：ADS 侧真实工具（create_workspace/build_schematic）返回体没有
    ok 键（ads_ops.py:968-980 真实键集），error 键才是失败信号。
    ①真实无-ok 形状 → 闸门通过进 step2；②同形状 notes 非空 → 仍通过
    （notes 只是备注）；③带 error 键 → SystemExit(1)。"""
    import contextlib
    import io
    plan = aw.build_plan()
    calls = []

    def fake_real_shapes(name, args):
        calls.append(name)
        if name == "create_workspace":
            return {"created": True, "name": "ads_agent_acc",
                    "path": aw.DEFAULT_WORKSPACE_PATH,
                    "workspace_open": True,
                    "library_created": aw.LIBRARY,
                    "writable_libraries": [aw.LIBRARY], "notes": []}
        if name == "build_schematic":
            return {"created": True, "notes": []}
        return {"ok": True}

    buf = io.StringIO()
    with contextlib.redirect_stderr(buf):
        results = aw.apply_plan(plan, execute=fake_real_shapes)
    eq(calls, ["create_workspace", "build_schematic", "run_optimization"],
       "真实无-ok 形状必须走完三步")
    eq(len(results), 3, "三步结果齐全")
    eq(buf.getvalue(), "", "无 error 时 stderr 必须干净")

    # ② notes 非空仍通过
    calls2 = []

    def fake_noisy_notes(name, args):
        calls2.append(name)
        if name == "create_workspace":
            return {"created": True, "workspace_open": True,
                    "library_created": aw.LIBRARY,
                    "notes": ["workspace 已存在，force 复用"]}
        if name == "build_schematic":
            return {"created": True, "notes": ["复用现有 cell"]}
        return {"ok": True}

    buf2 = io.StringIO()
    with contextlib.redirect_stderr(buf2):
        aw.apply_plan(plan, execute=fake_noisy_notes)
    eq(calls2, ["create_workspace", "build_schematic", "run_optimization"],
       "notes 非空不得判失败")
    eq(buf2.getvalue(), "", "notes 只是备注，不得打印为失败")

    # ③ error 键 → 判失败
    def fake_step1_error(name, args):
        eq(name, "create_workspace", "不得越过 step 1")
        return {"created": False, "error": "库 acc_lib 创建失败: disk full"}

    buf3 = io.StringIO()
    code = "not-raised"
    try:
        with contextlib.redirect_stderr(buf3):
            aw.apply_plan(plan, execute=fake_step1_error)
    except SystemExit as exc:
        code = exc.code
    ne(code, "not-raised", "error 键必须判失败中止")
    eq(code, 1, "中止退出码必须非 0")
    contains(buf3.getvalue(), "库 acc_lib 创建失败", "stderr 须含 error 原文")
    contains(buf3.getvalue(), "create_workspace", "stderr 须点名失败步骤")


if __name__ == "__main__":
    raise SystemExit(run(globals()))
