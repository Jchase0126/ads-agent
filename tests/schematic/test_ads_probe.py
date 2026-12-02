"""ADS 2027 启动+就绪探针（tools/ads_probe.py）离线测试。

覆盖：根目录定位与 2022 路径防呆 / 候选 exe 枚举（注入假路径表）/
[ads] 配置到 URL 的解析 / 就绪判定（假 probe + 真 instance.evaluate，
口径与 backend/tools.py::_verify_toolserver 一致）/ 轮询超时与进程消失
语义（假时钟，不真等）/ --start 分支（已就绪不启动、已运行跳过、启动后
进程消失、找不到启动器如实列目录）/ JSON 报告字段白名单与令牌隔离。

全程离线：不真启 ADS、不发真实网络请求、不读真实用户配置
（[ads] 段解析用例的 config.ini 指向临时目录，随用例结束删除）。
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from _harness import add_path, contains, eq, ne, not_contains, ok, raises, run  # noqa: E402

add_path("tools")

import ads_probe  # noqa: E402  （其自身会把 backend/ 注入 sys.path）
import config  # noqa: E402
import instance  # noqa: E402
import paths  # noqa: E402

#: 假根目录：任何真机器上都不该存在，杜绝"顺手碰真安装"的可能
_FAKE_ROOT = r"D:\FakeMachines\ADS2027"
_FAKE_EXE = os.path.join(_FAKE_ROOT, "bin", "ads.exe")
_FAKE_2022_ROOT = r"D:\FakeMachines\ADS2022"
_FAKE_2022_EXE = os.path.join(_FAKE_2022_ROOT, "bin", "ads.exe")
_URL = "http://127.0.0.1:8761"


class _R:
    """tasklist/subprocess.run 的假返回值。"""

    def __init__(self, rc=0, out=""):
        self.returncode = rc
        self.stdout = out
        self.stderr = ""


class _Clock:
    """假时钟：sleep 按步长推进，now 读当前值 —— 轮询语义零真实等待。"""

    def __init__(self, step=0.0):
        self.t = 0.0
        self.step = step

    def now(self):
        return self.t

    def sleep(self, s):
        self.t += self.step


def _fake_evaluate_payload():
    """能通过**真** instance.evaluate("toolserver") 判定为 usable 的 /health
    载荷：service/protocol/install_id 全部取自本进程的真实值。
    （evaluate 只做字段比对，不发网络；ads_dir 两侧取同一个环境值，
    HPEESOF_DIR 设不设都能过。）"""
    return {
        "service": instance.SERVICE_TOOLSERVER,
        "protocol": paths.PROTOCOL_VERSION,
        "identity": {
            "install_id": paths.install_id(),
            "pid": 4242,
            "plugin_version": paths.PLUGIN_VERSION,
            "ads_dir": (os.environ.get(paths.ENV_ADS_DIR) or "").strip().strip('"'),
        },
    }


def _probe_ok(url, timeout=2.0):
    return {"reachable": True, "payload": _fake_evaluate_payload(), "error": ""}


def _probe_dead(url, timeout=2.0):
    return {"reachable": False, "payload": None, "error": "URLError: connection refused"}


def _check(unusable_first=None):
    """构造 check_fn：前 N 次不可用，之后按 payload 判定。"""
    seq = list(unusable_first or [])

    def fn(url):
        if seq:
            return seq.pop(0)
        return {"usable": True, "reason": "ok", "detail": "", "identity": {}}
    return fn


# ---------------------------------------------------------------------------
# 定位：根目录 + 候选 exe + 2022 防呆
# ---------------------------------------------------------------------------

def test_pick_ads_root_env_hook_then_hpeesof_then_default():
    calls = []

    def isdir(p):
        calls.append(p)
        return True
    # 测试钩子优先
    env = {"ADS_PROBE_ADS_DIR": _FAKE_ROOT, "HPEESOF_DIR": r"E:\ADS\Programfile\ADS2027"}
    eq(ads_probe.pick_ads_root(env, isdir), _FAKE_ROOT)
    # 没有钩子时用 HPEESOF_DIR（注册表同源）
    eq(ads_probe.pick_ads_root({"HPEESOF_DIR": r"E:\ADS\Programfile\ADS2027"}, isdir),
       r"E:\ADS\Programfile\ADS2027")
    # 两个环境值都缺失/目录不存在 → 默认根
    eq(ads_probe.pick_ads_root({}, isdir),
       os.path.normpath(ads_probe.DEFAULT_ADS_ROOT))
    # 目录都不存在 → 人话报错退出（config_error）
    e = raises(SystemExit, lambda: ads_probe.pick_ads_root({}, lambda p: False))
    contains(str(e), "找不到 ADS 2027 安装目录")


def test_pick_ads_root_refuses_2022():
    # 防呆核心：2022 路径无论从哪个来源进来都必须被拒
    e = raises(SystemExit, lambda: ads_probe.pick_ads_root(
        {"ADS_PROBE_ADS_DIR": _FAKE_2022_ROOT}, lambda p: True))
    contains(str(e), "2022")
    # HPEESOF_DIR 误指 2022 同样被拒
    e2 = raises(SystemExit, lambda: ads_probe.pick_ads_root(
        {"HPEESOF_DIR": r"E:\ADS\Programfile\ADS2022"}, lambda p: True))
    contains(str(e2), "2022")


def test_locate_launcher_with_fake_path_table():
    table = {_FAKE_EXE}
    info = ads_probe.locate_launcher(_FAKE_ROOT, exists=lambda p: p in table,
                                     listdir=lambda d: ["ads.exe", "de_sim.exe", "readme.txt"])
    eq(info["exe"], _FAKE_EXE)
    # 候选表落空：exe 为空，且如实列出 bin 下实际存在的 .exe（不猜名字）
    info2 = ads_probe.locate_launcher(_FAKE_ROOT, exists=lambda p: False,
                                      listdir=lambda d: ["de_sim.exe", "notes.txt", "gnumake.exe"])
    eq(info2["exe"], "")
    eq(info2["dir_exes"], ["de_sim.exe", "gnumake.exe"])  # 排序后的 .exe，txt 不入列
    # bin 目录本身不存在：同样空 exe + 空清单，由上层报"没有 .exe"
    info3 = ads_probe.locate_launcher(_FAKE_ROOT, exists=lambda p: False,
                                      listdir=lambda d: (_ for _ in ()).throw(OSError("无目录")))
    eq(info3["exe"], "")
    eq(info3["dir_exes"], [])


def test_assert_clean_command_blocks_2022():
    ok_cmd = [_FAKE_EXE]
    eq(ads_probe.assert_clean_command(ok_cmd), ok_cmd)
    # 启动器路径本身是 2022 → 拒
    e = raises(SystemExit, lambda: ads_probe.assert_clean_command([_FAKE_2022_EXE]))
    contains(str(e), "2022")
    # 即便 2022 只出现在命令的其它部分（误配参数）也不放行
    e2 = raises(SystemExit, lambda: ads_probe.assert_clean_command(
        [_FAKE_EXE, _FAKE_2022_EXE]))
    contains(str(e2), "2022")
    # 大小写不敏感（Windows 路径不区分大小写）
    e3 = raises(SystemExit, lambda: ads_probe.assert_clean_command(
        [r"D:\FakeMachines\ads2022\bin\ADS.EXE"]))
    contains(str(e3), "2022")


def test_ads_running_tasklist_parse():
    # 命中：CSV 行以映像名开头
    hit = ads_probe.ads_running(run=lambda *a, **k: _R(0, '"ads.exe","1234","Console","1","5,368 K"\r\n'))
    eq(hit["running"], True)
    # 未命中：tasklist 的 INFO/中文提示行不算进程
    miss = ads_probe.ads_running(run=lambda *a, **k: _R(1, "INFO: No tasks are running which match the specified criteria.\r\n"))
    eq(miss["running"], False)
    eq(miss["note"], "")
    # tasklist 本身不可用：如实注明，不装作探测成功
    boom = ads_probe.ads_running(
        run=lambda *a, **k: (_ for _ in ()).throw(FileNotFoundError("no tasklist")))
    eq(boom["running"], False)
    contains(boom["note"], "tasklist")


def test_ads_running_keeps_csv_rows_when_localized_output_cannot_decode():
    def run_localized_output(_cmd, **kwargs):
        script = "import sys; sys.stdout.buffer.write(b'\\xb4\\n\"ads.exe\",\"1234\"\\n')"
        return subprocess.run([sys.executable, "-c", script], encoding="utf-8", **kwargs)

    result = ads_probe.ads_running(run=run_localized_output)
    eq(result["running"], True)


# ---------------------------------------------------------------------------
# 配置 → URL
# ---------------------------------------------------------------------------

def test_toolserver_url_and_ads_section_parsing():
    # 纯函数：host/port → URL，与 backend/config.ads_base_url 同一实现
    eq(ads_probe.toolserver_url({"ads_host": "127.0.0.1", "ads_port": 9999}),
       "http://127.0.0.1:9999")
    # [ads] 段解析走真实 config.load()（临时 ini；token 会写进这个临时文件，
    # 用例结束删除 —— 不触碰真实用户配置）
    tmp = tempfile.mkdtemp(prefix="ads_probe 测试配置 ")
    ini = os.path.join(tmp, "config.ini")
    with open(ini, "w", encoding="utf-8") as f:
        f.write("[ads]\nhost = 127.0.0.1\nport = 8899\ntoken =\n")
    old = os.environ.get("ADS_AGENT_CONFIG")
    os.environ["ADS_AGENT_CONFIG"] = ini
    try:
        cfg = config.load()
        eq(cfg["ads_port"], 8899)
        eq(ads_probe.toolserver_url(cfg), "http://127.0.0.1:8899")
        # cfg 里确实带令牌（config.load 注入）—— 这正是报告必须走白名单的原因
        ok(isinstance(cfg.get("ads_token"), str) and cfg["ads_token"])
    finally:
        if old is None:
            os.environ.pop("ADS_AGENT_CONFIG", None)
        else:
            os.environ["ADS_AGENT_CONFIG"] = old
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------------------
# 就绪判定与轮询
# ---------------------------------------------------------------------------

def test_check_ready_uses_probe_then_real_evaluate():
    calls = []

    def fake_probe(url, timeout=2.0):
        calls.append((url, timeout))
        return {"reachable": True, "payload": _fake_evaluate_payload(), "error": ""}

    # 假 probe + **真** evaluate：口径与 _verify_toolserver 一致
    verdict = ads_probe.check_ready(_URL, probe=fake_probe)
    eq(calls, [(_URL, ads_probe.PROBE_TIMEOUT_S)])
    eq(verdict["usable"], True)
    eq(verdict["reason"], "ok")
    # 不可达 → usable False，reason 沿用 instance.evaluate 的判定
    verdict2 = ads_probe.check_ready(_URL, probe=_probe_dead)
    eq(verdict2["usable"], False)
    eq(verdict2["reason"], "unreachable")


def test_poll_timeout_semantics():
    clock = _Clock(step=0.2)
    stats = {"n": 0}

    def check(url):
        stats["n"] += 1
        return {"usable": False, "reason": "unreachable", "detail": "refused"}

    res = ads_probe.poll_ready(_URL, wait_s=1.0, interval_s=0.2, check_fn=check,
                               sleep=clock.sleep, now=clock.now)
    eq(res["ready"], False)
    eq(res["reason"], "timeout")
    ok(stats["n"] >= 2, "等待期间应反复探测过")
    ok(clock.t >= 1.0, "应等满预算才判超时")
    ok(res["elapsed_s"] >= 1.0)
    # 最后一次判定原因要如实带出来（超时的人话里不含糊）
    contains(res["detail"], "unreachable")


def test_poll_process_death_reports_before_timeout():
    clock = _Clock(step=0.5)
    seen = []

    def alive(pid):
        seen.append(pid)
        return False

    res = ads_probe.poll_ready(_URL, wait_s=60.0, interval_s=0.5,
                               check_fn=lambda u: {"usable": False, "reason": "unreachable", "detail": ""},
                               pid=3210, alive=alive, sleep=clock.sleep, now=clock.now)
    eq(res["ready"], False)
    eq(res["reason"], "process_died")
    ok(clock.t < 60.0, "进程一死就如实报告，不该等到超时")
    ok(res["elapsed_s"] < 60.0)
    eq(seen, [3210])
    # pid=0（非本工具启动，如"已运行跳过启动"的场合）不做死亡判定
    res2 = ads_probe.poll_ready(_URL, wait_s=0.4, interval_s=0.2,
                                check_fn=lambda u: {"usable": False, "reason": "unreachable", "detail": ""},
                                pid=0, alive=alive, sleep=clock.sleep, now=clock.now)
    eq(res2["reason"], "timeout")
    eq(seen, [3210])  # alive 没有被再次调用


def test_poll_ready_succeeds_after_retries():
    seq = [{"usable": False, "reason": "unreachable", "detail": ""},
           {"usable": False, "reason": "foreign_service", "detail": "端口被其它程序占用"}]
    clock = _Clock(step=2.0)
    res = ads_probe.poll_ready(_URL, wait_s=300.0, interval_s=2.0,
                               check_fn=_check(seq), sleep=clock.sleep, now=clock.now)
    eq(res["ready"], True)
    eq(res["reason"], "ok")
    eq(res["polls"], 3)
    eq(clock.t, 4.0, "就绪前只等了两次间隔")


def test_plan_branches():
    eq(ads_probe.plan(False, True), "ready")
    eq(ads_probe.plan(True, True), "ready")   # 已就绪：给不给 --start 都不启动
    eq(ads_probe.plan(False, False), "probe_only")
    eq(ads_probe.plan(True, False), "start")


# ---------------------------------------------------------------------------
# 报告白名单与令牌隔离
# ---------------------------------------------------------------------------

def test_report_json_whitelist_and_no_token():
    rep = ads_probe.build_report(ok=True, status=ads_probe.ST_READY,
                                 url=_URL, ads_dir=_FAKE_ROOT, launcher=_FAKE_EXE,
                                 pid=777, started_at="2026-11-14T21:00:00",
                                 toolserver_pid=4242, elapsed_s=1.5, polls=2,
                                 reason="ok", detail="就绪")
    eq(set(rep.keys()), set(ads_probe.REPORT_KEYS))
    buf: list = []
    ads_probe.emit(rep, as_json=True, out=buf.append)
    parsed = json.loads(buf[0])
    eq(parsed, rep)
    # 令牌隔离：默认令牌值、任何 token 字样都不许出现在输出里
    not_contains(buf[0], "ads-agent-local-token")
    not_contains(buf[0].lower(), "token")
    # 人读模式同样不含
    buf2: list = []
    ads_probe.emit(rep, as_json=False, out=buf2.append)
    not_contains("\n".join(buf2).lower(), "token")


# ---------------------------------------------------------------------------
# run() 编排：--start 各分支（全部注入，绝不真启）
# ---------------------------------------------------------------------------

def _no_launch_popen(calls):
    def popen(cmd, **kw):
        calls.append(cmd)
        raise AssertionError("不应发起启动，却调用了 Popen：" + " ".join(cmd))
    return popen


def test_run_ready_skips_launch_even_with_start_flag():
    popen_calls: list = []
    reports: list = []
    rc = ads_probe.run(start=True, wait_s=5.0, env={"ADS_PROBE_ADS_DIR": _FAKE_ROOT},
                       isdir=lambda p: True,
                       load_cfg=lambda: {"ads_host": "127.0.0.1", "ads_port": 8761},
                       exists=lambda p: p == _FAKE_EXE, listdir=lambda d: ["ads.exe"],
                       probe_fn=_probe_ok, popen=_no_launch_popen(popen_calls),
                       out=lambda s: None, report_sink=reports.append)
    eq(rc, 0)
    eq(popen_calls, [], "已就绪时绝不 Popen")
    eq(reports[-1]["status"], "ready")
    eq(reports[-1]["toolserver_pid"], 4242)
    eq(reports[-1]["pid"], 0)


def test_run_probe_only_never_launches():
    popen_calls: list = []
    reports: list = []
    rc = ads_probe.run(start=False, wait_s=5.0, env={"ADS_PROBE_ADS_DIR": _FAKE_ROOT},
                       isdir=lambda p: True,
                       load_cfg=lambda: {"ads_host": "127.0.0.1", "ads_port": 8761},
                       exists=lambda p: p == _FAKE_EXE, listdir=lambda d: ["ads.exe"],
                       probe_fn=_probe_dead, popen=_no_launch_popen(popen_calls),
                       out=lambda s: None, report_sink=reports.append)
    eq(rc, 1)
    eq(popen_calls, [])
    eq(reports[-1]["status"], "not_ready")
    eq(reports[-1]["reason"], "unreachable")


def test_run_start_skips_when_ads_already_running():
    popen_calls: list = []
    reports: list = []
    clock = _Clock(step=30.0)
    rc = ads_probe.run(start=True, wait_s=60.0, env={"ADS_PROBE_ADS_DIR": _FAKE_ROOT},
                       isdir=lambda p: True,
                       load_cfg=lambda: {"ads_host": "127.0.0.1", "ads_port": 8761},
                       exists=lambda p: p == _FAKE_EXE, listdir=lambda d: ["ads.exe"],
                       probe_fn=_probe_dead, popen=_no_launch_popen(popen_calls),
                       tasklist_run=lambda *a, **k: _R(0, '"ads.exe","1234","Console","1","5,368 K"\r\n'),
                       sleep=clock.sleep, now=clock.now,
                       out=lambda s: None, report_sink=reports.append)
    eq(rc, 1)
    eq(popen_calls, [], "ADS 已在运行时不重复启动")
    eq(reports[-1]["status"], "timeout", "跳过启动后仍轮询到超时（预算用尽）")
    contains(reports[-1]["detail"], "已在运行")


def test_run_start_launch_then_process_dies():
    popen_calls: list = []

    class FakeProc:
        pid = 3210

    def popen(cmd, **kw):
        popen_calls.append(cmd)
        return FakeProc()

    reports: list = []
    clock = _Clock(step=0.5)
    rc = ads_probe.run(start=True, wait_s=120.0, env={"ADS_PROBE_ADS_DIR": _FAKE_ROOT},
                       isdir=lambda p: True,
                       load_cfg=lambda: {"ads_host": "127.0.0.1", "ads_port": 8761},
                       exists=lambda p: p == _FAKE_EXE, listdir=lambda d: ["ads.exe"],
                       probe_fn=_probe_dead, popen=popen,
                       pid_alive=lambda p: False,
                       tasklist_run=lambda *a, **k: _R(1, "INFO: no tasks\r\n"),
                       sleep=clock.sleep, now=clock.now,
                       out=lambda s: None, report_sink=reports.append)
    eq(rc, 1)
    eq(len(popen_calls), 1, "只启动一次")
    eq(popen_calls[0], [_FAKE_EXE], "启动命令只含定位到的 2027 exe")
    not_contains(" ".join(popen_calls[0]).lower(), "ads2022")
    eq(reports[-1]["status"], "process_died")
    eq(reports[-1]["pid"], 3210)
    ok(reports[-1]["started_at"])
    ok(clock.t < 120.0, "进程消失立即上报，不等满预算")
    # 启动器缺位：如实列出 bin 里实际有的 exe，不猜不启
    popen_calls2: list = []
    reports2: list = []
    rc2 = ads_probe.run(start=True, wait_s=120.0, env={"ADS_PROBE_ADS_DIR": _FAKE_ROOT},
                        isdir=lambda p: True,
                        load_cfg=lambda: {"ads_host": "127.0.0.1", "ads_port": 8761},
                        exists=lambda p: False,
                        listdir=lambda d: ["de_sim.exe", "notes.txt"],
                        probe_fn=_probe_dead, popen=_no_launch_popen(popen_calls2),
                        tasklist_run=lambda *a, **k: _R(1, "INFO: no tasks\r\n"),
                        out=lambda s: None, report_sink=reports2.append)
    eq(rc2, 1)
    eq(popen_calls2, [])
    eq(reports2[-1]["status"], "launch_failed")
    contains(reports2[-1]["detail"], "de_sim.exe")
    not_contains(reports2[-1]["detail"], "notes.txt")


def test_run_config_error_on_2022_root():
    popen_calls: list = []
    reports: list = []
    rc = ads_probe.run(start=True, wait_s=5.0,
                       env={"ADS_PROBE_ADS_DIR": _FAKE_2022_ROOT},
                       isdir=lambda p: True,
                       load_cfg=lambda: {"ads_host": "127.0.0.1", "ads_port": 8761},
                       probe_fn=_probe_dead, popen=_no_launch_popen(popen_calls),
                       out=lambda s: None, report_sink=reports.append)
    eq(rc, 2)
    eq(popen_calls, [])
    eq(reports[-1]["status"], "config_error")
    contains(reports[-1]["detail"], "2022")


def test_run_ready_end_to_end_json_shape():
    """离线端到端：假 probe 判定就绪 → JSON 报告可直接解析且字段齐全。"""
    buf: list = []
    rc = ads_probe.run(start=False, wait_s=5.0, as_json=True,
                       env={"ADS_PROBE_ADS_DIR": _FAKE_ROOT}, isdir=lambda p: True,
                       load_cfg=lambda: {"ads_host": "127.0.0.1", "ads_port": 8761},
                       exists=lambda p: p == _FAKE_EXE, listdir=lambda d: ["ads.exe"],
                       probe_fn=_probe_ok, popen=lambda c, **k: (_ for _ in ()).throw(AssertionError()),
                       out=buf.append)
    eq(rc, 0)
    ok(buf, "JSON 模式至少输出一行")
    rep = json.loads(buf[-1])
    eq(rep["status"], "ready")
    eq(rep["url"], _URL)
    eq(rep["ads_dir"], _FAKE_ROOT)
    not_contains(buf[-1].lower(), "token")


def test_force_utf8_streams_fail_soft():
    recorded = []

    class Fake:
        def reconfigure(self, **kw):
            recorded.append(kw)

    class Dumb:
        pass  # 没有 reconfigure 的流：跳过

    class Boom:
        def reconfigure(self, **kw):
            raise OSError("bad")

    ads_probe.force_utf8_streams([Fake(), Dumb(), Boom()])
    eq(recorded, [{"encoding": "utf-8"}], "可重配置的流被强制为 UTF-8，其余静默跳过")


if __name__ == "__main__":
    raise SystemExit(run(globals(), title="ADS 2027 启动+就绪探针（离线）"))
