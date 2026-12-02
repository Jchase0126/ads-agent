"""ADS 2027 启动 + 就绪探针 —— 优化回路实机验收的前置门。

用法::

    python tools/ads_probe.py              # 只探测：[ads] 端口上的工具服务就绪了吗
    python tools/ads_probe.py --start      # 未就绪且 ADS 未运行时启动 ADS 2027，再等它就绪
    python tools/ads_probe.py --wait 300   # 等待预算（秒），默认 300
    python tools/ads_probe.py --json       # 机器可读输出（一行 JSON 报告，绝不包含令牌）

判定就绪的口径与 backend/tools.py 的 ``_verify_toolserver``（L37）完全一致：
    instance.evaluate(instance.probe(url), "toolserver") -> usable
即"端口上是本插件、本次安装的 ads_agent_toolserver"。URL/端口来自
config.ini 的 ``[ads]`` 段（backend/config.py 的 ads_base_url）。

定位顺序：``ADS_PROBE_ADS_DIR``（测试钩子）→ ``HPEESOF_DIR``（注册表同源）
→ 默认根目录 ``E:\\ADS\\Programfile\\ADS2027``。启动器候选名实测自
2026-11-14 对 ``E:\\ADS\\Programfile\\ADS2027\\bin`` 的目录列举（``ads.exe``
确实存在）；候选表没命中时如实列出 bin 下实际的 .exe 供人判断，不猜名字。
**ADS 2022 防呆**：``ADS2022\\bin\\ads.exe`` 与 2027 同名，只有目录年份能
区分 —— 根目录与启动命令的任何部分出现非 2027 的版本年份一律拒绝，
2022 路径在任何情况下都进不了启动命令。

启动是异步的：ADS GUI 完整起来通常要几分钟。``--start`` 发起 Popen 后记录
PID 与启动时刻，轮询期间若该进程在工具服务就绪前消失，按启动失败如实上报
（判定顺序刻意为"先看就绪、再看进程、最后看超时"，避免把启动器转交型退出
误报成失败）。

本工具不需要令牌（/health 无鉴权）：不读取、不打印、不转发令牌；
输出报告只包含 build_report() 的固定白名单字段（config.load() 返回的 cfg
里带 ads_token，报告在结构上不可能整包携带它）。

退出码：0 = 工具服务就绪；1 = 未就绪 / 等待超时 / 启动后进程消失；
2 = 配置错误（找不到 2027 安装、路径防呆命中、配置读不出来）。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.normpath(os.path.join(_HERE, ".."))
_BACKEND = os.path.join(_ROOT, "backend")
if _BACKEND not in sys.path:
    sys.path.insert(0, _BACKEND)

import adslocate  # noqa: E402  —— 目标年份基准与其保持一致（TARGET_YEAR = "2027"）
import config  # noqa: E402  —— [ads] host/port + ads_base_url
import instance  # noqa: E402  —— probe(url) / evaluate(..., "toolserver") / pid_alive

#: 目标 ADS 版本年份（与 backend/adslocate.py 同源）
TARGET_YEAR = adslocate.TARGET_YEAR

#: 实测默认安装根（2026-11-14 确认存在，注册表 eeenv HPEESOF_DIR 同指此目录）
DEFAULT_ADS_ROOT = os.path.normpath(r"E:\ADS\Programfile\ADS2027")

#: 测试/特殊环境覆盖根目录的钩子；正式环境走 HPEESOF_DIR 或默认值
ENV_ADS_ROOT = "ADS_PROBE_ADS_DIR"

#: 启动器候选名 —— 按实测顺序排列；没命中时列目录如实报告，不猜
LAUNCHER_NAMES = ("ads.exe",)

#: 轮询间隔（秒）。ADS GUI 起来要几分钟，2s 的探测开销可以忽略
POLL_INTERVAL_S = 2.0

#: 单次 /health 探测超时（秒），与 instance.probe 默认一致
PROBE_TIMEOUT_S = 2.0

_YEAR_RE = re.compile(r"20\d{2}")

#: 报告字段白名单 —— 多一个字段都不行，这是"令牌绝不进输出"的结构保证
REPORT_KEYS = ("ok", "status", "url", "ads_dir", "launcher", "pid", "started_at",
               "toolserver_pid", "elapsed_s", "polls", "reason", "detail")

# 报告状态（机器可读，JSON 模式原样输出）
ST_READY = "ready"
ST_NOT_READY = "not_ready"
ST_LAUNCH_FAILED = "launch_failed"
ST_TIMEOUT = "timeout"
ST_PROCESS_DIED = "process_died"
ST_CONFIG_ERROR = "config_error"


# ---------------------------------------------------------------------------
# 定位
# ---------------------------------------------------------------------------

def assert_target_year(path: str) -> None:
    """路径里出现任何非目标年份（如 ADS2022）都拒绝。

    为什么按年份而不是按完整路径黑名单：共存的 ADS 2022 与 2027 的启动器
    完全同名（bin\\ads.exe），写死一份路径黑名单不如"只认目标年份"稳。
    """
    years = sorted(set(_YEAR_RE.findall(os.path.normcase(str(path)))) - {TARGET_YEAR})
    if years:
        raise SystemExit(
            f"路径防呆命中：{path} 里出现非 {TARGET_YEAR} 的版本年份"
            f"（{', '.join(years)}，例如 ADS2022）。"
            f"本探针只允许作用于 ADS {TARGET_YEAR}，绝不触碰其它共存版本。")


def pick_ads_root(env=None, isdir=None) -> str:
    """确定 ADS 安装根目录：测试钩子 → HPEESOF_DIR → 默认根。

    每个候选都必须真实存在（isdir），且过年份防呆；都不存在时报人话退出。
    """
    env = os.environ if env is None else env
    isdir = os.path.isdir if isdir is None else isdir
    tried: list = []
    for key in (ENV_ADS_ROOT, adslocate.ADS_DIR_ENV):
        val = (env.get(key) or "").strip().strip('"')
        if not val:
            continue
        tried.append(f"{key}={val}")
        if not isdir(val):
            continue
        assert_target_year(val)
        return os.path.normpath(val)
    root = os.path.normpath(DEFAULT_ADS_ROOT)
    tried.append(f"默认={root}")
    if not isdir(root):
        raise SystemExit(
            "找不到 ADS 2027 安装目录。尝试过：" + "；".join(tried)
            + f"。请确认 ADS {TARGET_YEAR} 已安装（默认 {DEFAULT_ADS_ROOT}），"
              "或设置环境变量 HPEESOF_DIR 指向 2027 安装根目录。")
    assert_target_year(root)
    return root


def locate_launcher(ads_root: str, names=None, exists=None, listdir=None) -> dict:
    """枚举 ``<root>/bin`` 下的候选启动器，返回第一个真实存在的。

    候选表全部落空时**不猜**：如实列出 bin 目录里实际有哪些 .exe
    （dir_exes），由调用方把这份清单报给用户/上话。
    """
    names = tuple(names) if names else LAUNCHER_NAMES
    exists = os.path.isfile if exists is None else exists
    listdir = os.listdir if listdir is None else listdir
    bin_dir = os.path.join(ads_root, "bin")
    exe = ""
    for name in names:
        cand = os.path.join(bin_dir, name)
        if exists(cand):
            exe = cand
            break
    dir_exes: list = []
    if not exe:
        try:
            dir_exes = sorted(n for n in listdir(bin_dir)
                              if str(n).lower().endswith(".exe"))
        except OSError:
            dir_exes = []
    return {"exe": exe, "bin_dir": bin_dir, "dir_exes": dir_exes,
            "names": list(names)}


def assert_clean_command(cmd: list) -> list:
    """启动命令的**每个部分**都不得带非目标年份路径 —— 最后一道闸。

    即使上游定位逻辑出了 bug，2022 也在这里被拦下，进不了 Popen。
    """
    for part in cmd:
        years = set(_YEAR_RE.findall(os.path.normcase(str(part)))) - {TARGET_YEAR}
        if years:
            raise SystemExit(
                "启动命令里出现了非 " + TARGET_YEAR + " 的版本年份（"
                + ", ".join(sorted(years)) + "）：" + " ".join(str(p) for p in cmd)
                + "。拒绝启动 —— 本探针绝不触碰 ADS 2022 等共存版本。")
    return list(cmd)


def ads_running(image: str = "ads.exe", run=None) -> dict:
    """ADS 是否已有进程在跑（tasklist 按映像名查，零第三方依赖）。

    tasklist 本身不可用时**如实**返回 running=False 并把原因放进 note，
    让上层输出里说清"无法确认是否已在运行"，而不是默默装作探测成功。
    """
    run = subprocess.run if run is None else run
    cmd = ["tasklist", "/FI", f"IMAGENAME eq {image}", "/FO", "CSV", "/NH"]
    try:
        # tasklist may emit localized text in the Windows code page even under PYTHONUTF8.
        # Replacement preserves the ASCII image-name field used below.
        proc = run(cmd, capture_output=True, text=True, errors="replace", timeout=15)
    except Exception as e:  # noqa: BLE001 —— tasklist 缺失/被禁不代表 ADS 没跑
        return {"running": False,
                "note": f"无法确认是否已在运行（tasklist 不可用：{type(e).__name__}: {e}）"}
    for line in (proc.stdout or "").splitlines():
        line = line.strip().lower()
        if line.startswith(f'"{image.lower()}"'):
            return {"running": True, "note": f"检测到 {image} 已在运行（tasklist）"}
    return {"running": False, "note": ""}


# ---------------------------------------------------------------------------
# 就绪判定（口径与 backend/tools.py::_verify_toolserver 一致）
# ---------------------------------------------------------------------------

def toolserver_url(cfg: dict) -> str:
    """[ads] host/port → 工具服务根地址（与后端派发工具用的同一个 URL）。"""
    return config.ads_base_url(cfg)


def check_ready(url: str, probe=None, evaluate_fn=None, timeout=None) -> dict:
    """探一次就绪：evaluate(probe(url), "toolserver")。返回判定 dict。"""
    probe = instance.probe if probe is None else probe
    evaluate_fn = instance.evaluate if evaluate_fn is None else evaluate_fn
    timeout = PROBE_TIMEOUT_S if timeout is None else timeout
    return evaluate_fn(probe(url, timeout=timeout), "toolserver")


def poll_ready(url: str, *, wait_s: float, interval_s: float, check_fn,
               pid: int = 0, alive=None, sleep=None, now=None) -> dict:
    """在 wait_s 预算内按固定间隔探测，直到就绪 / 进程消失 / 超时。

    判定顺序刻意为"先就绪、再进程、后超时"：
    * 就绪永远优先 —— 即使 ads.exe 是转交型启动器（拉起真正主程序后自己
      退出），只要工具服务就绪就不算失败；
    * 我们亲自 Popen 的 pid 消失且尚未就绪 = 启动失败，如实报 process_died；
    * 超时是最后判定，附最后一次探测的具体原因。

    sleep/now 可注入：离线测试用假时钟跑，不真等。
    """
    sleep = time.sleep if sleep is None else sleep
    now = time.monotonic if now is None else now
    started = now()
    deadline = started + max(0.0, float(wait_s))
    polls = 0
    last: dict = {"usable": False, "reason": "", "detail": ""}
    while True:
        polls += 1
        last = check_fn(url)
        if last.get("usable"):
            return {"ready": True, "reason": "ok",
                    "detail": str(last.get("detail") or ""),
                    "elapsed_s": now() - started, "polls": polls, "last": last}
        if pid and alive is not None and not alive(pid):
            return {"ready": False, "reason": "process_died",
                    "detail": f"启动的进程 pid={pid} 在工具服务就绪前消失了",
                    "elapsed_s": now() - started, "polls": polls, "last": last}
        if now() >= deadline:
            return {"ready": False, "reason": "timeout",
                    "detail": (f"等待 {now() - started:.0f}s 后仍未就绪"
                               f"（最后一次判定：{last.get('reason')}）"),
                    "elapsed_s": now() - started, "polls": polls, "last": last}
        sleep(min(float(interval_s), max(0.0, deadline - now())))


def plan(start_flag: bool, ready: bool) -> str:
    """启动决策（纯函数）：ready 时无论 --start 与否都不启动。"""
    if ready:
        return "ready"
    return "start" if start_flag else "probe_only"


def launch(exe: str, popen=None) -> dict:
    """异步发起启动（不等待）。命令只含这一个 exe 路径；2022 防呆双保险。"""
    popen = subprocess.Popen if popen is None else popen
    cmd = assert_clean_command([exe])
    proc = popen(cmd, cwd=os.path.dirname(exe))
    return {"proc": proc, "pid": proc.pid, "cmd": cmd,
            "started_at": time.strftime("%Y-%m-%dT%H:%M:%S")}


# ---------------------------------------------------------------------------
# 报告
# ---------------------------------------------------------------------------

def build_report(*, ok: bool, status: str, url: str = "", ads_dir: str = "",
                 launcher: str = "", pid: int = 0, started_at: str = "",
                 toolserver_pid: int = 0, elapsed_s: float = 0.0, polls: int = 0,
                 reason: str = "", detail: str = "") -> dict:
    """机器可读报告 —— 严格按 REPORT_KEYS 白名单。

    cfg 里有 ads_token（config.load 注入），报告**绝不整包携带 cfg**，
    令牌在结构上进不了输出。
    """
    return {
        "ok": bool(ok),
        "status": str(status),
        "url": str(url or ""),
        "ads_dir": str(ads_dir or ""),
        "launcher": str(launcher or ""),
        "pid": int(pid or 0),
        "started_at": str(started_at or ""),
        "toolserver_pid": int(toolserver_pid or 0),
        "elapsed_s": round(float(elapsed_s or 0.0), 3),
        "polls": int(polls or 0),
        "reason": str(reason or ""),
        "detail": str(detail or ""),
    }


_STATUS_CN = {
    ST_READY: "就绪",
    ST_NOT_READY: "未就绪（未要求启动）",
    ST_LAUNCH_FAILED: "启动失败（没找到启动器）",
    ST_TIMEOUT: "等待超时",
    ST_PROCESS_DIED: "启动后进程消失",
    ST_CONFIG_ERROR: "配置错误",
}


def emit(report: dict, as_json: bool = False, out=print) -> None:
    """JSON 模式输出一行机器可读报告；默认人读多行。两种模式都不含令牌。"""
    if as_json:
        out(json.dumps({k: report[k] for k in REPORT_KEYS}, ensure_ascii=False))
        return
    lines = [
        "== ADS 2027 就绪探针 ==",
        f"  ADS 目录 : {report['ads_dir'] or '-'}",
        f"  启动器   : {report['launcher'] or '-'}",
        f"  工具服务 : {report['url'] or '-'}",
        f"  结果     : {_STATUS_CN.get(report['status'], report['status'])}"
        f"（耗时 {report['elapsed_s']:.1f}s，探测 {report['polls']} 次）",
    ]
    if report["pid"]:
        lines.append(f"  启动 PID : {report['pid']}（本工具于 {report['started_at'] or '?'} 发起）")
    if report["toolserver_pid"]:
        lines.append(f"  服务 PID : {report['toolserver_pid']}（toolserver 自报）")
    if report["reason"]:
        lines.append(f"  判定     : {report['reason']}")
    if report["detail"]:
        lines.append(f"  说明     : {report['detail']}")
    for line in lines:
        out(line)


# ---------------------------------------------------------------------------
# 编排（依赖全部可注入 —— 离线测试不触网、不真启 ADS）
# ---------------------------------------------------------------------------

def run(*, start: bool = False, wait_s: float = 300.0, as_json: bool = False,
        env=None, isdir=None, load_cfg=None, exists=None, listdir=None,
        probe_fn=None, evaluate_fn=None, popen=None, pid_alive=None,
        tasklist_run=None, sleep=None, now=None, out=print,
        report_sink=None) -> int:
    """一次完整探针。返回退出码：0=就绪 1=未就绪/超时/进程消失 2=配置错误。"""
    out = out or print
    now = time.monotonic if now is None else now
    load_cfg = config.load if load_cfg is None else load_cfg
    isdir = os.path.isdir if isdir is None else isdir
    exists = os.path.isfile if exists is None else exists
    listdir = os.listdir if listdir is None else listdir
    popen = subprocess.Popen if popen is None else popen
    pid_alive = instance.pid_alive if pid_alive is None else pid_alive
    t0 = now()

    def finish(report: dict) -> int:
        if report_sink is not None:
            report_sink(report)
        emit(report, as_json=as_json, out=out)
        if report["ok"]:
            return 0
        return 2 if report["status"] == ST_CONFIG_ERROR else 1

    # 1) 定位 ADS 2027 根目录（2022 等非目标年份在此被拒）
    try:
        ads_dir = pick_ads_root(env, isdir)
    except SystemExit as e:
        return finish(build_report(ok=False, status=ST_CONFIG_ERROR,
                                   reason="ads_dir", detail=str(e)))
    launcher = locate_launcher(ads_dir, exists=exists, listdir=listdir)

    # 2) URL 来自 [ads] 段 —— 与后端派发工具用同一个口径
    try:
        cfg = load_cfg()
    except Exception as e:  # noqa: BLE001
        return finish(build_report(ok=False, status=ST_CONFIG_ERROR,
                                   ads_dir=ads_dir, launcher=launcher["exe"],
                                   reason="config_load",
                                   detail=f"读取配置失败：{type(e).__name__}: {e}"))
    url = toolserver_url(cfg)

    def check(u: str) -> dict:
        return check_ready(u, probe=probe_fn, evaluate_fn=evaluate_fn)

    # 3) 先探一次：已就绪就完事（--start 也不启动）
    verdict = check(url)
    if verdict.get("usable"):
        ident = verdict.get("identity") or {}
        return finish(build_report(
            ok=True, status=ST_READY, url=url, ads_dir=ads_dir,
            launcher=launcher["exe"],
            toolserver_pid=int(ident.get("pid") or 0),
            elapsed_s=now() - t0, polls=1, reason="ok",
            detail="工具服务已就绪" + ("；--start 未启动（本来就绪）" if start else "")))

    decision = plan(start, False)
    if decision == "probe_only":
        return finish(build_report(
            ok=False, status=ST_NOT_READY, url=url, ads_dir=ads_dir,
            launcher=launcher["exe"], elapsed_s=now() - t0, polls=1,
            reason=str(verdict.get("reason") or ""),
            detail=(f"未就绪且未给 --start（{verdict.get('detail') or verdict.get('reason') or '未知原因'}）。"
                    "需启动 ADS 2027 时加 --start；注意插件需在 ADS 里安装并打开过面板")))

    # 4) --start：已在运行就跳过启动（不重复拉起）；否则 Popen
    state = ads_running(run=tasklist_run)
    pid = 0
    started_at = ""
    launch_note = state["note"]
    if state["running"]:
        launch_note += "；已运行，跳过启动"
    else:
        exe = launcher["exe"]
        if not exe:
            listing = ", ".join(launcher["dir_exes"]) or "（bin 目录不存在或其中没有 .exe）"
            return finish(build_report(
                ok=False, status=ST_LAUNCH_FAILED, url=url, ads_dir=ads_dir,
                reason="no_launcher",
                detail=(f"在 {launcher['bin_dir']} 下没有找到候选启动器"
                        f"（候选：{', '.join(launcher['names'])}）。"
                        f"该目录实际存在的 .exe：{listing}。不猜测、不启动")))
        info = launch(exe, popen=popen)
        pid = info["pid"]
        started_at = info["started_at"]

    # 5) 轮询等就绪；亲自启动的 pid 消失 = 启动失败
    result = poll_ready(url, wait_s=wait_s, interval_s=POLL_INTERVAL_S,
                        check_fn=check, pid=pid,
                        alive=pid_alive if pid else None, sleep=sleep, now=now)
    elapsed = now() - t0
    common = dict(url=url, ads_dir=ads_dir, launcher=launcher["exe"], pid=pid,
                  started_at=started_at, elapsed_s=elapsed, polls=result["polls"])

    if result["ready"]:
        ident = result["last"].get("identity") or {}
        note = launch_note + "；" if launch_note else ""
        return finish(build_report(ok=True, status=ST_READY,
                                   toolserver_pid=int(ident.get("pid") or 0),
                                   reason="ok", detail=note + "工具服务已就绪", **common))
    if result["reason"] == "process_died":
        return finish(build_report(
            ok=False, status=ST_PROCESS_DIED, reason="process_died", **common,
            detail=(f"ADS 进程（pid={pid}，{started_at or '?'} 启动）在工具服务就绪前退出了。"
                    "可能是启动失败，也可能是启动器把工作交给了别的进程；"
                    "请用任务管理器确认 ADS 是否实际在运行。消失前最后一次探测："
                    f"{result['last'].get('reason')} —— {result['last'].get('detail')}")))
    hint = ("ADS GUI 完整启动可能需要几分钟，可加大 --wait 重试；"
            "若端口/配置不对，请核对 config.ini 的 [ads] host/port 与 "
            "ADS 端插件是否一致")
    if launch_note:
        hint = launch_note + "；" + hint
    return finish(build_report(
        ok=False, status=ST_TIMEOUT,
        reason=str(result["last"].get("reason") or ""), **common,
        detail=(f"{wait_s:.0f}s 内未就绪：{result['last'].get('reason')}"
                f"（{result['last'].get('detail')}）。{hint}")))


def force_utf8_streams(streams=None) -> None:
    """把 stdout/stderr 强制为 UTF-8：中文 Windows 控制台默认 cp936，管道下
    JSON/人话里的中文会变乱码；不可重配置的流（IDE 捕获、重定向对象）静默跳过。"""
    for s in (streams if streams is not None else (sys.stdout, sys.stderr)):
        reconf = getattr(s, "reconfigure", None)
        if reconf is None:
            continue
        try:
            reconf(encoding="utf-8")
        except (OSError, ValueError):
            pass  # 已在输出中途等场景下不强制，fail-soft


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="ADS 2027 启动 + 就绪探针（优化回路实机验收前置门）")
    parser.add_argument("--start", action="store_true",
                        help="未就绪且 ADS 未运行时启动 ADS 2027，然后等待就绪")
    parser.add_argument("--wait", type=float, default=300.0, metavar="秒",
                        help="等待就绪的预算（默认 300 秒）")
    parser.add_argument("--json", action="store_true",
                        help="输出机器可读的一行 JSON 报告（绝不包含令牌）")
    args = parser.parse_args(argv)
    force_utf8_streams()
    return run(start=args.start, wait_s=args.wait, as_json=args.json)


if __name__ == "__main__":
    raise SystemExit(main())
