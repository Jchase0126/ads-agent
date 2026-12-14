"""ADS-side tool implementations, executed inside the ADS 2027 process.

All functions return JSON-serializable dicts; on failure they raise —
the toolserver converts exceptions into {"error": ...} for the backend.

**线程约定**：本模块的函数由 toolserver 在 Qt 主线程调用（keysight.ads.de 的
Design/Workspace 对象只能在那里用）。唯一例外是 run_simulation 的仿真阶段：
它被显式交给后台线程，见该函数的说明。每个处理器都接受第二个参数 ctx
（toolserver.JobContext），只有需要异步收尾的处理器会用它。

API surface verified against ADS 2027 (650) bundled docs/examples:
  de.active_workspace() / workspace_is_open() / open_workspace()
  db_uu.open_design("lib:cell:view", mode=DesignMode.APPEND)   # 写用 APPEND！
  DesignMode.WRITE 是空白覆盖，会把原设计清空，见 _design_mode 注释
  design.instances / find_instance / inst.is_var_instance / inst.vars
  design.generate_netlist() -> str
  edatoolbox.ads.CircuitSimulator().run_netlist(netlist, output_dir=...)
  dataset.open(path)["AC1.AC"].to_dataframe()

设计写入安全（2026-09-24 在 AI_lib:Wilkinson_2G4 上实测，见 tests/probes/S*.py）：
  * cell.path —— Cell 对象（lib.cells 迭代和 design.cell 上都有）直接给出
    cell 的物理目录（含 OA 的 % 转义），是写入前备份的定位正路；
  * InstPin.net —— 已连线设计的引脚返回 <ScalarNet "N_A">，design.nets
    可迭代：保存后的连通性核对以此为准；
  * 同一设计的一个句柄 close_design() 会让另一个句柄失效 —— 所以"保存后
    只读复核"必须先关写句柄、再重开只读，绝不能两个句柄并用；
  * **db_uu.Transaction 包裹的 add_instance 在 save_design() 后静默丢失**
    （会话里看得到，落盘重开就没了）—— 放置/赋值一律直接操作，不包
    Transaction。这是历史上"元件放进去又没了"的第二个根因（第一个是
    DesignMode.WRITE 的空白覆盖语义）；
  * **add_wire 端点精确压在引脚上也不会合并电气网络** —— 网表里两个引脚
    仍在各自独立的 N__x 节点上。连接必须再显式赋值 pin.net（_bind_pins）。
    这是历史上"看着连上了、仿真结果却是悬空"的根因。
"""

from __future__ import annotations

import datetime
import hashlib
import importlib
import math
import os
import re
import shutil
import io
import json
import subprocess
import sys
import tempfile
import threading
import time

import rf_audit  # 射频物理审查的纯计算层（同为本地模块，可离线测试）
import model_deps  # 模型依赖指纹：本次仿真到底吃了哪些模型文件（纯计算层）
import model_ops  # 原厂模型包的挂接/只读浏览/可用性验证（转发到 model_ops 的实现）
import netlist_check  # 网表引脚划分核对（build_schematic 的网表门禁）
import dds_open  # 在真 DDS 窗口打开 .dds（P3，契约 §14.1；顶层仅标准库，可离线）
import geometry_policy  # 几何判定原语：规划/写入/复核三处共用的唯一实现
import schematic_rules  # 建图规则登记表：规则号、阶段、严重级、关联关系

# toolserver 热重载 ads_ops 时，依赖模块会命中 sys.modules 缓存拿旧代码；
# 这里在每次 ads_ops（重）加载时强制刷新，保证审查逻辑与磁盘一致。
importlib.reload(rf_audit)
importlib.reload(model_deps)
# netlist_check 也被 build_schematic 的网表门禁使用：不刷新会让新参数
# （如 ignore_names）在运行中的 toolserver 里变成 TypeError。
importlib.reload(netlist_check)
# 几何规则是"规划合法 ⇒ 保存后合法"的唯一依据，跨阶段必须同一份代码；
# 不刷新会变成"规划用新规则、复核用旧规则"，正是要消除的那类不一致。
importlib.reload(geometry_policy)
importlib.reload(schematic_rules)

# 几何判定的阶段容差：三处历史取值不同，用显式常量标注而不是抹平。
# 规划/写入用 1e-8（设计刻意"贴边即算命中"，避免规划期放过的贴边线在
# 在线 add_wire 后被复核判违规）；复核用 1e-6（读回坐标只有约 6 位有效）。
_GEOM_EPS_WRITE = 1e-8
_GEOM_EPS_VERIFY = 1e-6


def _de():
    import keysight.ads.de as de

    return de


def _db_uu():
    import keysight.ads.de.db_uu as db_uu

    return db_uu


def _last_workspace_file() -> str:
    """``<数据根>/last_workspace.txt`` —— ADS 重启后恢复最近工作区的依据。"""
    try:
        import pathbridge

        paths = pathbridge.load_backend_module("paths.py", "paths")
        return os.path.join(paths.data_root(), "last_workspace.txt")
    except Exception:  # noqa: BLE001 — 拿不到 paths 就降级，恢复入口不能因此不可用
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        return os.path.join(base, "ADSAgent", "last_workspace.txt")


def _last_workspace_path() -> str:
    """最近一次成功使用、且当前仍在磁盘上的工作区路径；没有则空串。"""
    try:
        with open(_last_workspace_file(), encoding="utf-8") as f:
            p = f.read().strip()
        return p if p and os.path.isdir(p) else ""
    except Exception:  # noqa: BLE001
        return ""


# ---------------------------------------------------------------------------
# 最近工作区记录（契约 1.4：last_workspace.txt 继续写，另加 recent_workspaces.json）
# ---------------------------------------------------------------------------
_WS_RECENT_MAX = 20                # recent_workspaces.json 最多保留的条数
_WS_LIST_DEFAULT_MAX = 20          # list_workspaces 默认返回条数
_WS_LIST_MAX = 100                 # list_workspaces 返回条数上限
_WS_SCAN_MAX_ROOTS = 10            # 一轮发现最多扫描的根目录数
_WS_SCAN_MAX_DIR_ENTRIES = 2000    # 单目录条目超过这个数直接跳过（不列完）
_WS_SCAN_MAX_DIRS = 5000           # 一轮发现最多检查的目录数
_WS_SCAN_BUDGET_S = 3.0            # 一轮发现的总耗时预算（秒）
_WS_NAME_BAD_CHARS = '\\/:*?"<>|'  # Windows 目录名非法字符


def _data_root_dir() -> str:
    """数据根目录（与 last_workspace.txt 同目录，沿用其解析方式）。"""
    return os.path.dirname(_last_workspace_file())


def _recent_workspaces_file() -> str:
    """``<数据根>/recent_workspaces.json`` —— 多个最近工作区的唯一记录。"""
    return os.path.join(_data_root_dir(), "recent_workspaces.json")


def _now_iso() -> str:
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def _ws_norm(path) -> str:
    """规范工作区路径：去引号/空白、expanduser、normpath（不做 realpath）。"""
    raw = str(path or "").strip().strip('"')
    if not raw:
        return ""
    return os.path.normpath(os.path.expanduser(raw))


def _ws_same_path(a, b) -> bool:
    """Windows 大小写不敏感地比较两个工作区路径。"""
    if not a or not b:
        return False
    return os.path.normcase(_ws_norm(a)) == os.path.normcase(_ws_norm(b))


def _read_recent_workspaces() -> list:
    """读最近工作区记录。

    文件缺失/损坏都当空表；同时兼容只写过 last_workspace.txt 的旧数据根
    （升级后不能让历史记录凭空消失）。返回按最近使用排序的
    ``[{"path","name","last_used"}]``，最多 20 条。
    """
    items = []
    try:
        with open(_recent_workspaces_file(), encoding="utf-8") as f:
            raw = json.load(f)
        seq = raw.get("items") if isinstance(raw, dict) else raw
        for it in (seq or []):
            if not isinstance(it, dict):
                continue
            p = _ws_norm(it.get("path"))
            if not p:
                continue
            items.append({
                "path": p,
                "name": str(it.get("name") or os.path.basename(p)),
                "last_used": str(it.get("last_used") or ""),
            })
    except (OSError, ValueError):
        items = []
    if not items:
        old = _last_workspace_path()
        if old:
            old = _ws_norm(old)
            items = [{"path": old, "name": os.path.basename(old), "last_used": ""}]
    out, seen = [], set()
    for it in items:
        key = os.path.normcase(it["path"])
        if key in seen:
            continue
        seen.add(key)
        out.append(it)
        if len(out) >= _WS_RECENT_MAX:
            break
    return out


def _write_recent_workspaces(items) -> None:
    """原子写：临时文件 + os.replace，中途崩溃也不会留下半截 JSON。"""
    fp = _recent_workspaces_file()
    os.makedirs(os.path.dirname(fp), exist_ok=True)
    payload = {"version": 1, "items": list(items)[:_WS_RECENT_MAX]}
    fd, tmp = tempfile.mkstemp(prefix=".recent_workspaces.", suffix=".tmp",
                               dir=os.path.dirname(fp))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, fp)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _remember_workspace(path) -> None:
    """记下最近工作区：last_workspace.txt（旧入口）+ recent_workspaces.json。

    失败静默 —— 记不住只是退化成手动打开，不该报错。
    """
    p = _ws_norm(path)
    if not p:
        return
    try:  # 旧口径：值没变就不写；_require_workspace 每次工具调用都会经过这里
        fp = _last_workspace_file()
        same = False
        try:
            with open(fp, encoding="utf-8") as f:
                same = f.read().strip() == p
        except OSError:
            same = False
        if not same:
            os.makedirs(os.path.dirname(fp), exist_ok=True)
            with open(fp, "w", encoding="utf-8") as f:
                f.write(p)
    except Exception:  # noqa: BLE001
        pass
    try:  # 新口径：最近在前、去重、上限 20；已在最前且文件存在就不重写
        recent_fp = _recent_workspaces_file()
        items = _read_recent_workspaces()
        if os.path.isfile(recent_fp) and items and _ws_same_path(items[0]["path"], p):
            return
        fresh = [{"path": p, "name": os.path.basename(p), "last_used": _now_iso()}]
        fresh += [it for it in items if not _ws_same_path(it["path"], p)]
        _write_recent_workspaces(fresh)
    except Exception:  # noqa: BLE001
        pass


class PreconditionError(RuntimeError):
    """前置条件不满足（如没有打开工作区、最近工作区记录失效）。

    与真正的服务端崩溃区分开：这类错误是调用方可直接改正的状态问题，
    工具服务应以 4xx 返回，而不是 500 —— 500 会把"请先打开工作区"误报
    成后端故障，模型也会据此判断服务不可用而放弃恢复。
    """


def _no_workspace_hint() -> str:
    """统一的“无工作区”错误文案：先给恢复路径，再给发现/新建与手动兜底。"""
    last = _last_workspace_path()
    if last:
        return (f"当前没有打开的工作区。调用 open_workspace()（或 open_workspace 工具）"
                f"可重新打开最近的工作区: {last}；也可用 list_workspaces() 查找其它工作区，"
                f"或用 create_workspace(name=...) 新建")
    return ("当前没有打开的工作区。可用 open_workspace(路径) 打开已有工作区目录"
            "（含 lib.defs），或用 list_workspaces() 查找已有工作区、"
            "create_workspace(name=...) 新建；也可在 ADS 中手动打开 Workspace")


def _require_workspace():
    de = _de()
    if not de.workspace_is_open():
        raise PreconditionError(_no_workspace_hint())
    ws = de.active_workspace()
    _remember_workspace(getattr(ws, "path", ""))
    return ws


# ---------------------------------------------------------------------------
# workspace / designs
# ---------------------------------------------------------------------------

def get_workspace_info(args: dict, ctx=None) -> dict:
    de = _de()
    info = {"workspace_open": False, "ads_api": "keysight.ads.de"}
    try:
        info["ads_version"] = os.environ.get("HPEESOF_DIR", "")  # install root as hint
    except Exception:
        pass
    if de.workspace_is_open():
        ws = de.active_workspace()
        _remember_workspace(getattr(ws, "path", ""))
        info.update(
            {
                "workspace_open": True,
                "path": str(ws.path),
                "libraries": list(ws.library_names or []),
                "writable_libraries": list(ws.writable_library_names or []),
            }
        )
    return info


# ---------------------------------------------------------------------------
# 工作区发现（契约 1.1）：只扫已知根目录 1–2 层，禁止 os.walk 全盘/盘符根
# ---------------------------------------------------------------------------

def _is_workspace_dir(path) -> bool:
    """目录是否工作区：优先 SDK 的 directory_is_workspace，缺失时回退 lib.defs。"""
    p = _ws_norm(path)
    if not p or not os.path.isdir(p):
        return False
    try:
        de = _de()
        probe = getattr(de, "directory_is_workspace", None)
        if callable(probe):
            try:
                return bool(probe(p))
            except Exception:  # noqa: BLE001 — SDK 判定出错按“非工作区”处理
                return False
    except Exception:  # noqa: BLE001 — 没有 ADS 绑定：用磁盘事实判断
        pass
    try:
        return os.path.isfile(os.path.join(p, "lib.defs"))
    except OSError:
        return False


def _workspace_roots(explicit=None) -> list:
    """发现根目录（契约 1.4）。

    顺序：roots 参数 → env ADS_AGENT_WORKSPACE_ROOT → 最近工作区父目录 →
    最近工作区自身 → 家目录下的默认候选（只取存在的，不递归）。去重且 ≤10 个。
    """
    roots = []
    raw = explicit or []
    if isinstance(raw, str):
        raw = [raw]
    for r in raw:
        p = _ws_norm(r)
        if p:
            roots.append(p)
    if not roots:
        env_root = _ws_norm(os.environ.get("ADS_AGENT_WORKSPACE_ROOT") or "")
        if env_root:
            roots.append(env_root)
    if not roots:
        for it in _read_recent_workspaces():
            if os.path.isdir(it["path"]):
                roots.extend([_ws_norm(os.path.dirname(it["path"])), it["path"]])
                break
    if not roots:
        for cand in ("~/ads_workspaces", "~/ADS_Workspaces", "~/Documents"):
            p = _ws_norm(cand)
            if os.path.isdir(p):
                roots.append(p)
    out, seen = [], set()
    for r in roots:
        key = os.path.normcase(r)
        if not r or key in seen:
            continue
        seen.add(key)
        out.append(r)
        if len(out) >= _WS_SCAN_MAX_ROOTS:
            break
    return out


def _create_workspace_root(explicit=None) -> str:
    """新建工作区的父目录（契约 1.4）。

    顺序：root 参数 → env ADS_AGENT_WORKSPACE_ROOT → 最近工作区的父目录 →
    ``<数据根>/workspaces``。
    """
    raw = _ws_norm(explicit)
    if raw:
        return raw
    env_root = _ws_norm(os.environ.get("ADS_AGENT_WORKSPACE_ROOT") or "")
    if env_root:
        return env_root
    for it in _read_recent_workspaces():
        if os.path.isdir(it["path"]):
            return _ws_norm(os.path.dirname(it["path"]))
    old = _last_workspace_path()
    if old:
        return _ws_norm(os.path.dirname(old))
    return os.path.join(_data_root_dir(), "workspaces")


def _list_child_dirs(path: str, deadline: float, notes: list):
    """有界列出直接子目录；条目超限/超时返回 None 并写 note（不列完超大盘）。"""
    dirs = []
    try:
        with os.scandir(path) as it:
            n = 0
            for entry in it:
                n += 1
                if n > _WS_SCAN_MAX_DIR_ENTRIES:
                    notes.append(f"{path}: 条目超过 {_WS_SCAN_MAX_DIR_ENTRIES}，"
                                 f"跳过该目录（避免全盘拖慢）")
                    return None
                if time.monotonic() > deadline:
                    notes.append(f"扫描超出 {_WS_SCAN_BUDGET_S:g} 秒预算，已提前停止")
                    return None
                try:
                    if entry.is_dir(follow_symlinks=False):
                        dirs.append(os.path.join(path, entry.name))
                except OSError:
                    continue
    except OSError as e:
        notes.append(f"{path}: 无法读取（{type(e).__name__}），已跳过")
        return None
    return dirs


def _scan_workspace_dirs(roots, deadline: float, notes: list) -> dict:
    """扫已知根目录的 1–2 层子目录，返回 {found, scanned, truncated}。

    只用 os.scandir 逐层列目录，不 os.walk、不递归、不碰盘符根。
    """
    found, seen = [], set()
    scanned = 0
    truncated = False

    def _remember(p):
        p = _ws_norm(p)
        key = os.path.normcase(p)
        if not p or key in seen:
            return
        seen.add(key)
        found.append(p)

    for root in roots:
        if time.monotonic() > deadline:
            truncated = True
            notes.append(f"扫描超出 {_WS_SCAN_BUDGET_S:g} 秒预算，已提前停止")
            break
        if not os.path.isdir(root):
            notes.append(f"根目录不存在: {root}")
            continue
        if _is_workspace_dir(root):
            _remember(root)
        level1 = _list_child_dirs(root, deadline, notes)
        if level1 is None:
            truncated = True
            if time.monotonic() > deadline:
                break
            continue
        for child in level1:
            if time.monotonic() > deadline:
                truncated = True
                notes.append(f"扫描超出 {_WS_SCAN_BUDGET_S:g} 秒预算，已提前停止")
                break
            scanned += 1
            if scanned > _WS_SCAN_MAX_DIRS:
                truncated = True
                notes.append(f"已检查 {_WS_SCAN_MAX_DIRS} 个目录，停止继续扫描")
                break
            if _is_workspace_dir(child):
                _remember(child)
                continue
            # 第 2 层：第 1 层不是工作区时才下钻（例如 <根>/分类/<工作区>）
            level2 = _list_child_dirs(child, deadline, notes)
            if level2 is None:
                truncated = True
                continue
            for grand in level2:
                if time.monotonic() > deadline:
                    truncated = True
                    notes.append(f"扫描超出 {_WS_SCAN_BUDGET_S:g} 秒预算，已提前停止")
                    break
                scanned += 1
                if scanned > _WS_SCAN_MAX_DIRS:
                    truncated = True
                    notes.append(f"已检查 {_WS_SCAN_MAX_DIRS} 个目录，停止继续扫描")
                    break
                if _is_workspace_dir(grand):
                    _remember(grand)
        if truncated and (time.monotonic() > deadline or scanned > _WS_SCAN_MAX_DIRS):
            break
    return {"found": found, "scanned": scanned, "truncated": truncated}


def list_workspaces(args: dict, ctx=None) -> dict:
    """有界发现已有工作区：只扫已知根目录 1–2 层，绝不 os.walk 全盘/盘符根。

    模型拿不准工作区在哪时先调本工具，再把候选列给用户选；不要自己扫描磁盘。
    返回 workspaces/recent/roots/scanned/truncated/notes（契约 1.1）。
    """
    query = str(args.get("query") or "").strip()
    try:
        max_n = int(args.get("max") or _WS_LIST_DEFAULT_MAX)
    except (TypeError, ValueError):
        max_n = _WS_LIST_DEFAULT_MAX
    max_n = max(1, min(max_n, _WS_LIST_MAX))
    notes = []
    raw_roots = args.get("roots") or []
    if isinstance(raw_roots, str):
        raw_roots = [raw_roots]
    if len(raw_roots) > _WS_SCAN_MAX_ROOTS:
        notes.append(f"roots 最多扫描 {_WS_SCAN_MAX_ROOTS} 个，其余已忽略")
    recent = _read_recent_workspaces()
    roots = _workspace_roots(raw_roots)
    if not roots:
        notes.append("没有可扫描的工作区根目录"
                     "（可用 roots 参数或 ADS_AGENT_WORKSPACE_ROOT 指定）")
    scan = _scan_workspace_dirs(roots, time.monotonic() + _WS_SCAN_BUDGET_S, notes)
    q = query.casefold()
    workspaces, seen = [], set()

    def _hit(name, path):
        return not q or q in name.casefold() or q in path.casefold()

    def _append(name, path, valid, last_used, source):
        p = _ws_norm(path)
        key = os.path.normcase(p)
        if not p or key in seen:
            return
        seen.add(key)
        workspaces.append({"name": name or os.path.basename(p), "path": p,
                           "valid": bool(valid), "last_used": last_used or "",
                           "source": source})

    for it in recent:
        if _hit(it["name"], it["path"]):
            _append(it["name"], it["path"], _is_workspace_dir(it["path"]),
                    it["last_used"], "recent")
    for p in scan["found"]:
        if _hit(os.path.basename(p), p):
            _append(os.path.basename(p), p, True, "", "scan")
    total = len(workspaces)
    truncated = bool(scan["truncated"])
    if total > max_n:
        workspaces = workspaces[:max_n]
        truncated = True
        notes.append(f"命中 {total} 个工作区，已按 max={max_n} 截断")
    return {"workspaces": workspaces, "recent": recent, "roots": roots,
            "scanned": scan["scanned"], "truncated": truncated, "notes": notes}


def _as_bool(value, default=False) -> bool:
    """宽松布尔解析：兼容模型传 "true"/"1"/"false" 等字符串。"""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    s = str(value).strip().lower()
    if s in ("1", "true", "yes", "y", "on"):
        return True
    if s in ("0", "false", "no", "n", "off"):
        return False
    return default


def _looks_like_path(raw: str) -> bool:
    """是否“看起来是路径”（绝对路径或含分隔符）——这种输入走异常通道。"""
    return bool(os.path.isabs(raw) or os.sep in raw or (os.altsep and os.altsep in raw))


def _candidate(path, last_used="") -> dict:
    p = _ws_norm(path)
    return {"name": os.path.basename(p) or p, "path": p, "last_used": last_used or ""}


def _sort_candidates(candidates) -> list:
    """候选排序：last_used 倒序，其次 name 升序（契约 6.1，最多 10 条由决策态裁剪）。"""
    uniq, seen = [], set()
    for c in candidates or []:
        key = os.path.normcase(c.get("path") or "")
        if not key or key in seen:
            continue
        seen.add(key)
        uniq.append(c)
    uniq.sort(key=lambda c: (c.get("name") or "").casefold())
    uniq.sort(key=lambda c: c.get("last_used") or "", reverse=True)
    return uniq


def _open_decision(reason: str, candidates=None, current: str = "",
                   message: str = "") -> dict:
    """需要用户决策时返回的结构化结果（不抛异常，契约 1.3）。"""
    return {
        "opened": False,
        "reason": reason,
        "candidates": _sort_candidates(candidates)[:10],
        "current_workspace": current or "",
        "message": message,
    }


def _recent_hint(limit: int = 3) -> str:
    """not_found 文案里附最近使用过的路径，帮用户给出完整路径。"""
    paths = [_ws_norm(it["path"]) for it in _read_recent_workspaces()[:limit]]
    paths = [p for p in paths if p]
    if not paths:
        return ""
    return "最近的记录: " + "；".join(paths)


def _current_workspace_path(de) -> str:
    """当前打开的工作区路径（没打开返回 ""）；只读，不产生副作用。"""
    try:
        if not de.workspace_is_open():
            return ""
        ws = de.active_workspace()
        return _ws_norm(getattr(ws, "path", "") or "")
    except Exception:  # noqa: BLE001 — 查询失败按“没有打开”处理
        return ""


def _workspace_is_open(de) -> bool:
    try:
        return bool(de.workspace_is_open())
    except Exception:  # noqa: BLE001
        return bool(_current_workspace_path(de))


def _call_de_open(de, path: str, force: bool = False):
    """调 SDK 打开工作区。

    force 必须是关键字（真 SDK 是 ``open_workspace(wrk_path, *, force=False)``）。
    """
    return de.open_workspace(path, force=bool(force))


def _child_workspaces(parent: str, deadline: float, notes: list) -> list:
    """父目录 1 层子目录中的工作区（用于“以分隔符结尾的父目录”模式）。"""
    found = []
    if _is_workspace_dir(parent):
        found.append(_ws_norm(parent))
    for child in (_list_child_dirs(parent, deadline, notes) or []):
        if _is_workspace_dir(child):
            found.append(_ws_norm(child))
    out, seen = [], set()
    for p in found:
        key = os.path.normcase(p)
        if key not in seen:
            seen.add(key)
            out.append(p)
    return out


def _fragment_candidates(fragment: str, deadline: float, notes: list) -> list:
    """名称片段解析：recent 记录 + 已知根目录有界扫描，返回候选（含无效目录）。"""
    q = fragment.casefold()
    out, seen = [], set()

    def _add(path, last_used=""):
        p = _ws_norm(path)
        key = os.path.normcase(p)
        if not p or key in seen or not os.path.isdir(p):
            return
        seen.add(key)
        out.append(_candidate(p, last_used))

    for it in _read_recent_workspaces():
        name = it.get("name") or os.path.basename(it["path"])
        if q in name.casefold() or q in it["path"].casefold():
            _add(it["path"], it.get("last_used") or "")
    # 已有 ≥2 个候选就够判 ambiguous 了，省掉一次磁盘扫描
    if len(out) < 2:
        roots = _workspace_roots()
        if roots:
            scan = _scan_workspace_dirs(roots, deadline, notes)
            for p in scan["found"]:
                if q in os.path.basename(p).casefold() or q in p.casefold():
                    _add(p)
    return _sort_candidates(out)


def _fragment_not_found(fragment: str, current: str) -> dict:
    tail = _recent_hint()
    msg = (f"没有找到与 {fragment!r} 匹配的工作区。"
           f"可先用 list_workspaces(query=...) 查找，或提供完整工作区路径（含 lib.defs）重试。")
    if tail:
        msg += tail
    return _open_decision("not_found", [], current, msg)


def _open_workspace(args: dict, ctx=None) -> dict:
    """open_workspace 的实现体（决策态/异常通道的分流都集中在这里）。"""
    de = _de()
    if not callable(getattr(de, "open_workspace", None)):
        raise RuntimeError(
            "当前 ADS 的 keysight.ads.de 没有 open_workspace 接口，请在 ADS 中手动打开工作区"
        )
    force = _as_bool(args.get("force"), False)
    raw_arg = str(args.get("path") or "").strip().strip('"')
    notes = []
    deadline = time.monotonic() + _WS_SCAN_BUDGET_S
    raw = raw_arg

    if not raw:
        # 省略 path：最近记录（txt 优先，旧入口只有它）；都没有才报前置条件
        raw = _last_workspace_path()
        if not raw:
            recent = _read_recent_workspaces()
            raw = recent[0]["path"] if recent else ""
        if not raw:
            raise PreconditionError(
                "没有可用的最近工作区记录。请显式传 path（含 lib.defs 的工作区目录），"
                "或在 ADS 中手动打开 Workspace"
            )
        p = _ws_norm(raw)
        cur = _current_workspace_path(de)
        if not os.path.isdir(p):
            return _open_decision(
                "not_found", [], cur,
                f"最近记录的工作区已不存在: {p}。可用 list_workspaces 重新查找，"
                f"或提供完整工作区路径（含 lib.defs）。")
        if not _is_workspace_dir(p):
            return _open_decision(
                "invalid_path", [{**_candidate(p), "valid": False}], cur,
                f"{p} 不是工作区目录（缺少 lib.defs）。工作区是包含 lib.defs 的目录。")
        target = p
    else:
        p = _ws_norm(raw)
        trailing = raw.endswith(("/", "\\"))
        if os.path.isdir(p):
            if _is_workspace_dir(p):
                target = p
            elif trailing:
                # ② 尾分隔符父目录：在 1 层子目录里找
                cur = _current_workspace_path(de)
                hits = _child_workspaces(p, deadline, notes)
                if not hits:
                    return _open_decision(
                        "not_found", [], cur,
                        f"父目录 {p} 下没有找到工作区目录（含 lib.defs）。"
                        f"可用 list_workspaces 查找，或提供工作区完整路径。")
                if len(hits) > 1:
                    return _open_decision(
                        "ambiguous", [_candidate(h) for h in hits], cur,
                        f"{p} 下有 {len(hits)} 个工作区，请让用户选择后再用完整路径重试。")
                target = hits[0]
            else:
                # 显式路径：保留异常通道（既有测试依赖原文）
                raise PreconditionError(
                    f"{p} 不是工作区目录（缺少 lib.defs）。工作区是包含 lib.defs 的目录"
                )
        elif _looks_like_path(raw):
            if trailing:
                cur = _current_workspace_path(de)
                return _open_decision(
                    "not_found", [], cur,
                    f"父目录不存在: {p}。可用 list_workspaces 查找已有工作区，"
                    f"或提供工作区完整路径。")
            last = _last_workspace_path()
            note = f"（最近一次使用的记录是 {last}，也已失效）" if last else ""
            raise PreconditionError(f"工作区目录不存在: {raw}{note}")
        else:
            # ③ 名称/名称片段
            cur = _current_workspace_path(de)
            hits = _fragment_candidates(raw, deadline, notes)
            if not hits:
                return _fragment_not_found(raw, cur)
            if len(hits) > 1:
                return _open_decision(
                    "ambiguous", hits, cur,
                    f"名称片段 {raw!r} 命中 {len(hits)} 个工作区，"
                    f"请让用户选择后再用完整路径重试（不会替你选）。")
            only = hits[0]
            if not _is_workspace_dir(only["path"]):
                return _open_decision(
                    "invalid_path", [{**only, "valid": False}], cur,
                    f"{only['path']} 不是工作区目录（缺少 lib.defs）。"
                    f"工作区是包含 lib.defs 的目录。")
            target = only["path"]

    cur = _current_workspace_path(de)
    is_open = _workspace_is_open(de)
    if is_open and cur and _ws_same_path(cur, target):
        info = get_workspace_info({}, ctx)
        return {**info, "already_open": True, "opened": True,
                "switched": False, "notes": notes}
    if is_open and cur and not _ws_same_path(cur, target) and not force:
        return _open_decision(
            "needs_force", [], cur,
            f"当前已打开工作区 {cur}；打开 {target} 会切换工作区并可能丢弃未保存修改。"
            f"请先向用户确认，确认后再传 force=true 重试。")
    force_closed = bool(is_open and cur and not _ws_same_path(cur, target) and force)
    opened = _call_de_open(de, target, force)
    new_path = _ws_norm(getattr(opened, "path", "") or target)
    _remember_workspace(new_path)
    info = get_workspace_info({}, ctx)
    return {**info, "already_open": False, "opened": True,
            "switched": bool(cur) and not _ws_same_path(cur, new_path),
            "force_closed": force_closed, "notes": notes}


def open_workspace(args: dict, ctx=None) -> dict:
    """把一个工作区挂回当前 ADS 会话（ADS 重启后恢复现场 / 切换工作区）。

    path 支持三种形态：完整工作区目录；以路径分隔符结尾的父目录；
    名称或名称片段（在最近记录 + 已知根目录里解析）。
    显式路径无效时保留 PreconditionError；名称/父目录/最近记录解析出的
    歧义或无效返回结构化决策态，交给模型问用户，而不是抛异常。
    """
    return _open_workspace(args, ctx)


def _invalid_workspace_name_reason(name: str) -> str:
    """工作区名是否非法；合法返回 ""，非法返回中文原因（契约 1.2）。"""
    if not name:
        return "工作区名称不能为空"
    if name in (".", ".."):
        return f"工作区名称不能是 {name!r}"
    for ch in _WS_NAME_BAD_CHARS:
        if ch in name:
            return f"工作区名称不能包含字符 {ch!r}"
    if len(name) > 120:
        return f"工作区名称过长（{len(name)} 字符，上限 120）"
    return ""


def _create_refusal(reason: str, path: str = "", current: str = "",
                    message: str = "", candidates=None) -> dict:
    out = {
        "created": False,
        "reason": reason,
        "path": _ws_norm(path),
        "current_workspace": current or "",
        "message": message,
    }
    if candidates:
        out["candidates"] = _sort_candidates(candidates)[:10]
    return out


def _ws_library_dir(target: str, library: str) -> str:
    """工作区 target 下待创建库目录的路径（de.create_new_library 的 library_path）。

    SDK 语义（实机 T2 验证）：library_path 是**待创建库目录**的路径，必须不存在，
    SDK 会在其下建库。绝不能把工作区路径本身传进去——必炸
    "Library path ... already exists"，且该失败只附加 note 不阻塞，
    下游 build_schematic 再以误导性的 "The library is not open" 失败。
    """
    return os.path.join(target, library)


def _lib_defs_has_library(text: str, library: str) -> bool:
    """lib.defs 文本里是否已登记同名库（DEFINE <名> <路径> 行）。"""
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0].upper() == "DEFINE" and parts[1] == library:
            return True
    return False


def _register_library_in_lib_defs(target: str, library: str) -> str:
    """把 `DEFINE <library> <library>` 追加进 <target>/lib.defs（R7）。

    实机 T6a 证据：de.create_new_library 只在会话内建+开库，从不写 lib.defs
    ——工作区不自描述，跨会话即丢库（重启+open_workspace 后 acc_lib 不在
    libraries，design_fingerprint 报误导性的 "The library is not open"）。
    lib.defs 追加 DEFINE 行后重启可挂载（lead 已在隔离工程实证）。

    返回：""=本次新追加；"exists"=已有同名 DEFINE（幂等跳过）；
    "failed: <原因>"=读写失败（调用方只附 note 不阻塞）。只追加不改写，
    保护既有内容；旧文件末行无换行时先补一个换行再追加。
    """
    path = os.path.join(target, "lib.defs")
    try:
        text = ""
        if os.path.isfile(path):
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                text = fh.read()
        if _lib_defs_has_library(text, library):
            return "exists"
        with open(path, "a", encoding="utf-8") as fh:
            if text and not text.endswith("\n"):
                fh.write("\n")
            fh.write(f"DEFINE {library} {library}\n")
        return ""
    except OSError as e:
        return f"failed: {type(e).__name__}: {e}"


def create_workspace(args: dict, ctx=None) -> dict:
    """新建一个 ADS 工作区并按需立即打开（契约 1.2）。

    纪律：目标已存在绝不覆盖/删除；已有其它工作区且未传 force 时返回
    needs_force 让用户确认；SDK 缺 create_workspace 时返回 sdk_unsupported。
    """
    de = _de()
    notes = []
    raw_name = str(args.get("name") or "").strip()
    raw_path = str(args.get("path") or "").strip().strip('"')
    library = str(args.get("library") or "").strip()
    open_flag = _as_bool(args.get("open"), True)
    force = _as_bool(args.get("force"), False)

    if not raw_name and not raw_path:
        return _create_refusal(
            "invalid_name", "", "",
            "请提供 name（新工作区名称）或 path（完整目标路径），两者至少给一个。")

    if raw_path:
        target = _ws_norm(raw_path)
        if not target:
            return _create_refusal("invalid_path", raw_path, "", f"目标路径无效: {raw_path!r}")
        base_name = os.path.basename(target)
    else:
        name_reason = _invalid_workspace_name_reason(raw_name)
        if name_reason:
            return _create_refusal("invalid_name", "", "", name_reason)
        root = _create_workspace_root(args.get("root"))
        if not root:
            return _create_refusal("invalid_path", "", "",
                                   "无法解析新建工作区的父目录，请显式传 root 或 path。")
        target = os.path.join(root, raw_name)
        base_name = raw_name

    name_reason = _invalid_workspace_name_reason(base_name)
    if name_reason:
        return _create_refusal("invalid_name", target, "", name_reason)
    if library:
        lib_reason = _invalid_workspace_name_reason(library)
        if lib_reason:
            return _create_refusal("invalid_name", target, "", f"库名非法：{lib_reason}")
    if os.path.exists(target):
        return _create_refusal(
            "exists", target, "",
            f"目标已存在，不会覆盖或删除: {target}。可换一个名称/路径，"
            f"或直接用 open_workspace 打开它。")
    if not callable(getattr(de, "create_workspace", None)):
        return _create_refusal(
            "sdk_unsupported", target, "",
            "当前 ADS 版本没有 de.create_workspace 接口，无法由会话新建工作区；"
            "请改用 open_workspace 打开已有工作区，或在 ADS 中手动新建。")

    # 拒绝路径必须先于任何磁盘写：exists / sdk_unsupported / needs_force
    # 全部判完，确定要建之后才 makedirs，保证“拒绝 = 零磁盘副作用”。
    previous = _current_workspace_path(de)
    if _workspace_is_open(de) and previous and not _ws_same_path(previous, target) and not force:
        return _create_refusal(
            "needs_force", target, previous,
            f"当前已打开工作区 {previous}；新建并切换到 {target} 可能丢弃未保存修改。"
            f"请先向用户确认，确认后再传 force=true 重试。")

    parent = os.path.dirname(target)
    if parent and not os.path.isdir(parent):
        try:
            os.makedirs(parent, exist_ok=True)
        except OSError as e:
            return _create_refusal(
                "invalid_path", target, previous,
                f"父目录无法创建: {parent}（{type(e).__name__}: {e}）")

    try:
        de.create_workspace(target)
    except Exception as e:  # noqa: BLE001 — SDK 的失败类型不稳定，统一转结构化拒绝
        if os.path.exists(target):
            return _create_refusal(
                "exists", target, previous,
                f"目标已存在，不会覆盖或删除: {target}。")
        return _create_refusal(
            "invalid_path", target, previous,
            f"创建失败: {target}（{type(e).__name__}: {e}）")
    if not os.path.isdir(target):
        return _create_refusal(
            "invalid_path", target, previous,
            f"SDK 返回成功但目标目录不存在: {target}")

    library_created = ""
    if library:
        lib_path = _ws_library_dir(target, library)
        maker = getattr(de, "create_new_library", None)
        if not callable(maker):
            notes.append(f"当前 ADS 没有 de.create_new_library，库未创建；尝试路径: {lib_path}")
        else:
            try:
                # SDK 的 library_path 是待创建库目录（必须不存在），不是工作区路径；
                # 传工作区路径会 already exists，见 _ws_library_dir 的说明。
                maker(library, lib_path)
                library_created = library
                # R7（实机 T6a）：SDK 只在会话内建+开库，不写 lib.defs，跨会话
                # 即丢库。往 <工作区>/lib.defs 追加 DEFINE 行让工作区自描述
                # （幂等，已有同名 DEFINE 跳过）；失败只附 note 不阻塞。
                reg = _register_library_in_lib_defs(target, library)
                if reg == "":
                    notes.append(f"已登记 lib.defs（DEFINE {library} {library}，"
                                 "跨会话可挂载）")
                elif reg == "exists":
                    notes.append(f"lib.defs 已有 {library} 的 DEFINE，跳过登记（幂等）")
                else:
                    notes.append(f"lib.defs 登记失败（不阻塞；库仅本会话有效）: {reg}")
            except Exception as e:  # noqa: BLE001
                notes.append(f"库 {library} 创建失败: {type(e).__name__}: {e}；尝试路径: {lib_path}")

    workspace_open = False
    if open_flag:
        try:
            opened = _call_de_open(de, target, force)
            got = _ws_norm(getattr(opened, "path", "") or target)
            _remember_workspace(got)
            workspace_open = True
        except Exception as e:  # noqa: BLE001 — 建成功但没打开，必须如实报告
            notes.append(f"工作区已创建，但自动打开失败: {type(e).__name__}: {e}；"
                         f"可稍后调用 open_workspace({target!r}) 重试")
    if not open_flag and previous:
        # workspace_open 只描述“目标工作区是否被打开”，别让模型误判成
        # “当前没有工作区”—— 旧工作区还在，切不切换由调用方决定。
        notes.append(f"目标工作区已创建但未打开；当前仍打开 {previous}。"
                     f"workspace_open 只描述目标工作区，如需切换请先确认再调 open_workspace。")
    info = get_workspace_info({}, ctx) if workspace_open else {"workspace_open": False}
    force_closed = bool(previous and force and workspace_open
                        and not _ws_same_path(previous, target))
    return {
        "created": True,
        "name": base_name,
        "path": target,
        "workspace_open": bool(info.get("workspace_open")),
        "libraries": list(info.get("libraries") or []),
        "writable_libraries": list(info.get("writable_libraries") or []),
        "library_created": library_created,
        "previous_workspace": previous,
        "force_closed": force_closed,
        "notes": notes,
    }


# run_python 环境里有个同名助手（见 install_env_helpers）；它通过这个别名
# 调到模块级工具，免得读者把「助手自身」与「工具实现」混为一谈。
_module_open_workspace = open_workspace


def list_designs(args: dict, ctx=None) -> dict:
    max_cells = int(args.get("max_cells") or 50)
    ws = _require_workspace()
    designs = []
    for lib in list(ws.libraries or []):
        try:
            lib_name = lib.name
        except Exception:
            continue
        if lib_name not in list(ws.writable_library_names or []):
            continue
        entry = {"library": lib_name, "cells": []}
        try:
            for cell in list(lib.cells or [])[:max_cells]:
                views = []
                try:
                    views = [str(getattr(v, "view_name", getattr(v, "name", ""))) for v in (cell.views or [])]
                except Exception:
                    pass
                entry["cells"].append({"cell": cell.name, "views": views})
        except Exception as e:
            entry["error"] = f"{type(e).__name__}: {e}"
        designs.append(entry)
    return {"designs": designs}


# ---------------------------------------------------------------------------
# VAR variables
# ---------------------------------------------------------------------------

def _design_mode(write: bool):
    """拿到 DesignMode 枚举成员。

    实测（ADS 2027，见 tests/probes/N_write_semantics.py 与 O_append.py）：

      * 传字符串 "READ_ONLY" / 整数 0 都会报错，必须给**枚举成员**
      * READ_ONLY(0) = 只读，拿到磁盘上的内容
      * WRITE(1)     = 打开一个**空白**的可写设计！save_design() 会把磁盘上
                       的原设计整个覆盖成空 —— 之前「元件放进去又没了 /
                       has no instances」就是这个造成的
      * APPEND(2)    = 打开磁盘上的现有设计并**追加**修改，save_design() 正确
                       落盘 —— 写操作一律用这个

    所以 write=True 取 APPEND，绝不能用 WRITE。
    """
    want = "APPEND" if write else "READ_ONLY"
    for mod_path in ("keysight.ads.de.db_uu", "keysight.ads.de._pde.db"):
        try:
            mod = importlib.import_module(mod_path)
            dm = getattr(mod, "DesignMode", None)
            if dm is None:
                continue
            member = getattr(dm, want, None)
            if member is not None:
                return member
        except Exception:  # noqa: BLE001
            continue
    # 兜底：枚举的 .str 取值（'ReadOnly' / 'Append'）也是被接受的
    return "Append" if write else "ReadOnly"


def _open_design(library: str, cell: str, view: str, write: bool):
    db_uu = _db_uu()
    name = f"{library}:{cell}:{view}"
    try:
        return db_uu.open_design(name, mode=_design_mode(write))
    except Exception as e:
        raise RuntimeError(f"无法打开设计 {name}: {e}")


def _close_design(design) -> None:
    for attr in ("close", "close_design"):
        closer = getattr(design, attr, None)
        if callable(closer):
            try:
                closer()
            except Exception:
                pass
            return


def _inst_name(inst) -> str:
    """实例名。实测只有 .name / .inst_name 有值，.instance_name 恒为 None。"""
    for attr in ("inst_name", "name", "instance_name"):
        v = getattr(inst, attr, None)
        if v:
            return str(v)
    return ""


def _inst_master(inst) -> str:
    """实例的主控 cell 名（如 MLIN / S_Param / Term）。"""
    for attr in ("master_name", "cell_name", "master_cell_name"):
        v = getattr(inst, attr, None)
        if v:
            return str(v)
    return ""


def _var_instances(design) -> list:
    out = []
    try:
        instances = list(design.instances or [])
    except Exception as e:
        raise RuntimeError(f"无法遍历设计实例: {e}")
    for inst in instances:
        try:
            if getattr(inst, "is_var_instance", False):
                out.append(inst)
        except Exception:
            continue
    return out


# ADS 仿真控制器的主控 cell 名（ads_simulation 库里实测存在）
_SIM_CONTROLLERS = {
    "S_Param", "AC", "DC", "HarmonicBalance", "LSSP", "Tran", "Transient",
    "ParamSweep", "Envelope", "X_Param", "SP_NWA", "SP", "HB", "ACsim",
    "DCsim", "TRAN", "LSSPsim", "X_ParamSim",
}
# 端口 / 终端。TermG 是单脚自带地参考的端口（实测网表 Port:x N 0，第二节点
# 是全局地 0），2026-09-28 起作为接地参考端口的默认推荐；Term 保留给需要
# 独立参考端的场合。
_PORT_CELLS = {"Term", "TermG", "Port", "PORT", "TERM"}
# 接地符号主控名
_GND_MASTERS = {"GROUND", "GND"}


def _unquote(value: str) -> str:
    """ADS 字符串参数的值带一层双引号（如 Subst='"MSUB1"'），剥掉再比。"""
    v = str(value or "").strip()
    if len(v) >= 2 and v.startswith('"') and v.endswith('"'):
        v = v[1:-1]
    return v.strip()


def _pin_label(pin):
    """引脚的可用标签：编号（编号引脚）或名字（具名引脚）。取不到返回 None。"""
    term = getattr(pin, "inst_term", None)
    if term is None:
        return None
    try:
        return term.term_number if getattr(term, "is_numbered", True) else term.term_name
    except Exception:  # noqa: BLE001
        return None


def _net_label(net) -> str:
    """网络对象 -> 名字。优先属性，其次从 str 形如 <ScalarNet "N_A"> 里抠。"""
    if net is None:
        return ""
    for attr in ("name", "net_name"):
        try:
            v = getattr(net, attr, None)
        except Exception:  # noqa: BLE001
            v = None
        if v:
            return str(v)
    m = re.search(r'"([^"]+)"', str(net))
    return m.group(1) if m else str(net)


# 这些控制器没有端口就无法构建激励（DC 单独跑不需要端口，不在此列）
_NEEDS_PORT_MASTERS = {"S_Param", "SP", "AC", "HarmonicBalance", "HB", "LSSP",
                       "Envelope", "X_Param", "Tran", "Transient", "ACsim"}


def _needs_port(master: str) -> bool:
    m = str(master or "")
    return m in _NEEDS_PORT_MASTERS or m.startswith("SP_NWA")


def _design_audit(design) -> dict:
    """仿真前的体检：实例数、控制器、端口、基板引用、网络连通。

    之前模型建完图直接 run_simulation，得到的只有
    "has no instances" / "No Simulation Component specified" /
    "Expected a substrate model" 三句底层报错，它根本不知道自己漏了什么。
    这里把缺的东西点名说出来，并给出门禁判定用的全部事实。
    """
    try:
        insts = list(design.instances or [])
    except Exception as e:  # noqa: BLE001
        return {"n_instances": 0, "error": f"{type(e).__name__}: {e}"}

    controllers, ports, others = [], [], []
    entries = []
    subst_refs = []
    for inst in insts:
        entry = {"name": _inst_name(inst), "master": _inst_master(inst)}
        name, master = entry["name"], entry["master"]
        entries.append(entry)
        if master in _SIM_CONTROLLERS:
            controllers.append(entry)
        elif master in _PORT_CELLS:
            ports.append(entry)
        else:
            others.append(entry)
        # 基板引用：微带/共面等传输线的 Subst 参数指向一个基板实例名
        try:
            for p in list(inst.parameters):
                if str(getattr(p, "name", "")).lower() == "subst":
                    subst_refs.append((name, master, str(getattr(p, "value", ""))))
        except Exception:  # noqa: BLE001
            continue

    name_set = {entry["name"] for entry in entries}
    broken_subst = []
    for iname, master, raw in subst_refs:
        ref = _unquote(raw)
        if not ref or "(" in ref:      # 表达式不是实例引用，不核对
            continue
        if ref not in name_set:
            broken_subst.append({"instance": iname, "master": master, "ref": ref})

    # 网络连通：引脚 -> 网络；没有网络的引脚是悬空引脚
    pin_nets = {}
    grounded_nets = set()
    floating = []
    shorted_ports = []
    term_pin_nets = {}    # Term 实例名 -> {引脚号: 网络名}（地脚参考检查用）
    for inst, entry in zip(insts, entries):
        name, master = entry["name"], entry["master"]
        if master in _SIM_CONTROLLERS:
            continue                   # 控制器没有需要连接的引脚
        try:
            plist = list(inst.inst_pins)
        except Exception:  # noqa: BLE001
            continue
        if not plist:
            continue                   # 基板 / VAR 这类本来就没有引脚
        is_term = master == "Term"
        is_ground = master in _GND_MASTERS
        numbered_nets = {}
        for p in plist:
            try:
                net = _net_label(getattr(p, "net", None))
            except Exception:  # noqa: BLE001
                net = ""
            if net:
                pin_nets[net] = pin_nets.get(net, 0) + 1
                if is_ground:
                    grounded_nets.add(net)
                if is_term:
                    label = _pin_label(p)
                    if label is not None:
                        numbered_nets[str(label)] = net
            elif len(floating) < 40:
                floating.append({"instance": name, "master": master,
                                 "pin": _pin_label(p)})
        if is_term:
            term_pin_nets[name] = numbered_nets
            if numbered_nets.get("1") and numbered_nets["1"] == numbered_nets.get("2"):
                shorted_ports.append({"instance": name, "net": numbered_nets["1"]})

    # 端口地参考：Term 的地脚（1 脚）网络里必须真的有接地符号。
    # 实测（Wilkinson_1G7_ML，2026-09-28）：地脚悬空时网表里
    # Port:Term1 N__0 N__2 的 N__0 是个只挂在端口上的孤立网络 —— 仿真
    # "成功"但端口参考开路，结果不可信。TermG 自带地参考，不在检查范围。
    port_ground_issues = []
    for iname, nn in term_pin_nets.items():
        gnet = nn.get("1")
        if not gnet:
            continue                   # 地脚完全没连，floating_pins 已报
        if gnet != "0" and gnet not in grounded_nets:
            port_ground_issues.append({"instance": iname, "net": gnet})

    nets = []
    try:
        for i, n in enumerate(design.nets or []):
            if i >= 400:               # 大设计只统计个概数，够诊断用
                break
            nets.append(_net_label(n) or str(n))
    except Exception:  # noqa: BLE001
        pass

    return {
        "n_instances": len(insts),
        "controllers": controllers,
        "ports": ports,
        "others": others,
        "instances": [entry.copy() for entry in entries],
        "n_nets": len(nets),
        "nets": nets,
        "pin_nets": pin_nets,
        "floating_pins": floating,
        "shorted_ports": shorted_ports,
        "port_ground_issues": port_ground_issues,
        "broken_substrate_refs": broken_subst,
    }


def _gate_problems(audit: dict, name: str) -> list:
    """仿真门禁：返回**阻断性**问题列表（空列表 = 允许仿真）。"""
    problems = []
    if audit.get("error"):
        return [f"无法读取设计 {name} 的实例: {audit['error']}"]

    if audit.get("n_instances", 0) == 0:
        lib, cell = library_cell(name)
        problems.append(
            f"设计 {name} 是空的（0 个实例），无法仿真。\n"
            f"最常见原因：之前是在只读设计上放元件 —— "
            f"add_instance 之后 save_design() 会抛 "
            f"\"Attempt to save a read-only design\"，元件全部丢失。\n"
            f"正确做法：d = odesign('{lib}', '{cell}', write=True)，"
            f"放完元件后 save(d)，再重开只读 print(len(list(d.instances))) 确认落盘。"
        )

    if not audit.get("controllers"):
        lib, cell = library_cell(name)
        problems.append(schematic_rules.format_violation(
            "R-25",
            f"设计 {name} 里没有仿真控制器，hpeesofsim 会报 "
            f"\"No Simulation Component specified\"。\n"
            f"请先在写模式下放一个控制器，例如：\n"
            f"    d = odesign('{lib}', '{cell}', write=True)\n"
            f"    sp = put(d, 'ads_simulation:S_Param', 0, -10, name='SP1')\n"
            f"    setp(sp, 'Start', '2 GHz'); setp(sp, 'Stop', '3 GHz')\n"
            f"    setp(sp, 'Step', '0.01 GHz')   # parameters 是 list，用 setp\n"
            f"    save(d)\n"
            f"可用的控制器主控名（ads_simulation 库）："
            f"S_Param / AC / DC / HarmonicBalance / LSSP / Tran / ParamSweep。\n"
            f"{_audit_hint(audit, name)}"
        ))

    broken = audit.get("broken_substrate_refs") or []
    if broken:
        lines = [f"  - {b['instance']}({b['master']}) 的 Subst 指向不存在的实例 "
                 f"{b['ref']!r}" for b in broken]
        problems.append(schematic_rules.format_violation(
            "R-26",
            "基板引用缺失，hpeesofsim 会报 \"Expected a substrate model for "
            "parameter `Subst'\"：\n" + "\n".join(lines) +
            "\n请放置基板（ads_tlines:MSUB，如 MSUB1）并把传输线的 Subst 参数指到它：\n"
            "    msub = put(d, 'ads_tlines:MSUB', 0, 10, name='MSUB1')\n"
            "    setp(mlin, 'Subst', 'MSUB1')"
        ))

    shorted = audit.get("shorted_ports") or []
    if shorted:
        ports = ", ".join(f"{p['instance']}({p['net']})" for p in shorted)
        problems.append(schematic_rules.format_violation(
            "R-27",
            f"Term 信号脚与地脚接在同一网络：{ports}。"
            "默认朝向下 2 号脚是信号、1 号脚是地；请用 pins() 核对并修正。"
        ))

    no_ground = audit.get("port_ground_issues") or []
    if no_ground:
        rows = ", ".join(f"{p['instance']}(地脚网络 {p['net']})" for p in no_ground)
        problems.append(schematic_rules.format_violation(
            "R-28",
            f"端口地脚没有接地参考：{rows}。\n"
            "网表里这些端口的第二个节点是只挂在端口上的孤立网络 —— 仿真虽能跑完，"
            "但端口参考开路，S 参数结果不可信。\n"
            "二选一：给每个 Term 的 1 号脚接 ads_rflib:GROUND；"
            "或直接用单脚自带地参考的 ads_simulation:TermG（推荐，无需接 GND）。"
        ))

    needs = [c for c in (audit.get("controllers") or []) if _needs_port(c["master"])]
    if needs and not audit.get("ports"):
        problems.append(
            f"设计 {name} 里有 {[c['name'] for c in needs]}，但没有任何端口/终端。"
            f"没有端口 hpeesofsim 无法构建激励。\n"
            f"请放端口并把端口引脚接入电路。接地参考端口首选 TermG（单脚自带地，"
            f"无需接 GND）：\n"
            f"    t1 = put(d, 'ads_simulation:TermG', -5, 0, name='P1')\n"
            f"    setp(t1, 'Num', '1'); setp(t1, 'Z', '50 Ohm')\n"
            f"    connect(d, t1, 1, 输入元件, 对应引脚)\n"
            f"确需独立参考端时用 ads_simulation:Term（双脚：默认朝向下 2=信号、"
            f"1=地，地脚必须接 GROUND）：\n"
            f"    t1 = put(d, 'ads_simulation:Term', -5, 0, name='Term1')\n"
            f"    connect(d, t1, 2, 输入元件, 对应引脚)  # 先用 pins(t1) 核对朝向"
        )
    return problems


def _gate_warnings(audit: dict) -> list:
    """非阻断的疑点（模型应该看到，但不阻止仿真）。"""
    warnings = []
    floating = audit.get("floating_pins") or []
    if floating:
        rows = [f"  - {f['instance']}({f['master']}) 引脚 {f['pin']}"
                for f in floating[:12]]
        more = f"\n  …共 {len(floating)} 个" if len(floating) > 12 else ""
        warnings.append(schematic_rules.format_violation(
            "R-29",
            "以下引脚没有连接任何网络（悬空）。若是疏漏请补线；确认是故意悬空可忽略：\n"
            + "\n".join(rows) + more
        ))
    return warnings


def library_cell(name: str):
    """'lib:cell:view' -> ('lib', 'cell')；解析不出就整体当 cell。"""
    parts = str(name or "").split(":")
    if len(parts) >= 2:
        return parts[0], parts[1]
    return "", parts[0] if parts else ""


def _dump_vars(inst) -> dict:
    vars_map = inst.vars
    out = {}
    for key in list(vars_map):
        try:
            out[str(key)] = str(vars_map[key])
        except Exception:
            out[str(key)] = "<unreadable>"
    return out


def get_design_variables(args: dict, ctx=None) -> dict:
    library = args["library"]
    cell = args["cell"]
    view = args.get("view") or "schematic"
    design = _open_design(library, cell, view, write=False)
    try:
        insts = _var_instances(design)
        if not insts:
            return {
                "design": f"{library}:{cell}:{view}",
                "var_instances": {},
                "note": "设计中没有 VAR 变量方程实例",
            }
        result = {}
        for inst in insts:
            result[_inst_name(inst) or "VAR"] = _dump_vars(inst)
        return {"design": f"{library}:{cell}:{view}", "var_instances": result}
    finally:
        _close_design(design)


def _check_expected_workspace(workspace, expected) -> None:
    if expected and not _ws_same_path(getattr(workspace, "path", ""), expected):
        raise RuntimeError(f"当前 ADS 工作区与请求不符：{expected!r}")


def _netlist_version(text: str) -> dict:
    return {"netlist_sha": hashlib.sha256(text.encode("utf-8")).hexdigest()[:16],
            "netlist_chars": len(text)}


def set_design_variables(args: dict, ctx=None) -> dict:
    library = args["library"]
    cell = args["cell"]
    view = args.get("view") or "schematic"
    values = args.get("values") or {}
    target = args.get("instance")
    expected_structure = args.get("expected_structure_sha")
    if not values:
        raise RuntimeError("values 为空，没有可修改的变量")

    ws = _require_workspace()
    _check_expected_workspace(ws, args.get("expected_workspace"))
    # 写入前自动留存副本：改坏了至少有退路
    backup = _backup_design(ws, library, cell)

    design = _open_design(library, cell, view, write=True)
    inst_name = ""
    try:
        if expected_structure:
            structure = _structure_netlist_text(str(design.generate_netlist()))
            if _netlist_version(structure)["netlist_sha"] != expected_structure:
                raise RuntimeError("写入前的设计结构与优化作业指纹不符")
        insts = _var_instances(design)
        if not insts:
            raise RuntimeError(f"设计 {library}:{cell} 中没有 VAR 实例，无法修改变量")
        inst = None
        if target:
            for candidate in insts:
                if _inst_name(candidate) == target:
                    inst = candidate
                    break
            if inst is None:
                raise RuntimeError(f"找不到 VAR 实例 {target}；现有: {[_inst_name(i) for i in insts]}")
        else:
            inst = insts[0]
        inst_name = _inst_name(inst)

        changed = {}
        if expected_structure:
            missing = sorted(set(values) - _dump_vars(inst).keys())
            if missing:
                raise RuntimeError(f"优化变量需预先定义于 VAR {inst_name}：{missing}")
        # 注意：直接赋值即可，实测能正确落盘；不要包 db_uu.Transaction ——
        # 它包裹 add_instance 时 save 后会静默丢内容（见 build_schematic 注释）
        for key, value in values.items():
            old = None
            try:
                old = str(inst.vars[key])
            except Exception:
                pass
            inst.vars[str(key)] = str(value)
            changed[str(key)] = {"old": old, "new": str(value)}

        design.save_design()
    finally:
        # 先关写句柄再重开只读 —— 同一设计的两个句柄不能并用（实测会失效）
        _close_design(design)

    # 保存后只读复核：请求的每个值都必须真的落盘，否则视为本次修改失败
    mismatch = []
    version = None
    d2 = _open_design(library, cell, view, write=False)
    try:
        on_disk = None
        for cand in _var_instances(d2):
            if _inst_name(cand) == inst_name:
                on_disk = _dump_vars(cand)
                break
        if on_disk is None:
            mismatch.append(f"保存后找不到 VAR 实例 {inst_name}，修改可能没有落盘")
        else:
            for key, value in values.items():
                got = on_disk.get(str(key))
                if got != str(value):
                    mismatch.append(
                        f"变量 {key}: 请求写入 {value!r}，但磁盘上是 {got!r}"
                    )
        if expected_structure and not mismatch:
            netlist = str(d2.generate_netlist())
            structure = _structure_netlist_text(netlist)
            if _netlist_version(structure)["netlist_sha"] != expected_structure:
                mismatch.append("写入后的设计结构与优化作业指纹不符")
            else:
                version = _netlist_version(netlist)
    finally:
        _close_design(d2)

    if mismatch:
        hint = f"（写入前副本: {backup['path']}）" if backup.get("backed_up") else ""
        raise RuntimeError(
            "保存后只读复核未通过，本次变量修改判定为失败：\n- "
            + "\n- ".join(mismatch)
            + f"\n设计 {library}:{cell}:{view} {hint}"
        )

    result = {
        "design": f"{library}:{cell}:{view}",
        "instance": inst_name,
        "changed": changed,
        "verify": {"on_disk_ok": True},
        "backup": backup,
    }
    if version is not None:
        result["design_version"] = version
    return result


# ---------------------------------------------------------------------------
# 设计写入安全：写入前自动留存副本
# ---------------------------------------------------------------------------

BACKUP_ROOT = "ads_agent_backups"      # <workspace>/ads_agent_backups/<lib>__<cell>__<时间戳>/
KEEP_BACKUPS = 8                       # 每个 cell 保留的最近备份数，超出自动清理
_BACKUP_SIZE_CAP = 200 * 1024 * 1024   # cell 目录超过这个大小就跳过备份（只提示，不硬来）


def _esc_oa(name: str) -> str:
    """OA 的 cell 物理目录名转义：大写字母前加 '%'（AI_lib 实测）。

    Wilkinson_2G4 -> %Wilkinson_2%G4；AI_probe_k -> %A%I_probe_k。
    只在 cell.path 拿不到时用来**猜**路径，且猜到后必须 isdir 验证。
    """
    return "".join(f"%{ch}" if ("A" <= ch <= "Z") else ch for ch in str(name))


def _unescape_oa(name: str) -> str:
    return str(name).replace("%", "")


def _cell_path(ws, library: str, cell: str) -> str:
    """cell 的物理目录。正路是 Cell.path（实测可用），失败再按转义规则猜。"""
    try:
        for lib in (ws.libraries or []):
            if str(lib.name) != str(library):
                continue
            for c in (lib.cells or []):
                if str(c.name) == str(cell):
                    p = getattr(c, "path", None)
                    if p:
                        return str(p)
    except Exception:  # noqa: BLE001
        pass
    try:
        ws_path = str(getattr(ws, "path", "") or "")
    except Exception:  # noqa: BLE001
        ws_path = ""
    if ws_path:
        lib_dir = os.path.join(ws_path, str(library))
        if os.path.isdir(lib_dir):
            direct = os.path.join(lib_dir, _esc_oa(str(cell)))
            if os.path.isdir(direct):
                return direct
            try:                       # 转义规则对不上就反解目录名扫一遍
                for d in os.listdir(lib_dir):
                    full = os.path.join(lib_dir, d)
                    if os.path.isdir(full) and _unescape_oa(d) == str(cell):
                        return full
            except OSError:
                pass
    return ""


def _backup_from_path(cell_path: str, library: str, cell: str, ws_path: str) -> dict:
    """把 cell 目录整体复制到 <ws>/ads_agent_backups/ 下，返回备份报告。

    这是"写入前自动留存副本"的落地：任何一次写打开（含 run_python 里的
    odesign(write=True)、recreate）都会先走这里。备份失败**不阻断普通写入**
    （VAR 改错可以手工改回），但会让 recreate 拒绝执行 —— 推倒重来不能没有
    退路。
    """
    if not cell_path or not os.path.isdir(cell_path):
        return {"backed_up": False, "path": "",
                "note": "找不到该 cell 的磁盘目录（新 cell 或尚未保存过），没有可备份的内容"}

    total = 0
    for root, _dirs, files in os.walk(cell_path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
        if total > _BACKUP_SIZE_CAP:
            break
    if total > _BACKUP_SIZE_CAP:
        return {"backed_up": False, "path": "",
                "note": (f"cell 目录超过 {_BACKUP_SIZE_CAP // (1024 * 1024)}MB，"
                         f"已跳过自动备份（不阻断写入）")}

    parent = os.path.join(str(ws_path), BACKUP_ROOT)
    os.makedirs(parent, exist_ok=True)
    base = f"{_safe_name(library)}__{_safe_name(cell)}__"
    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    dest = ""
    for i in range(1, 200):
        cand = os.path.join(parent, base + stamp + ("" if i == 1 else f"_{i}"))
        try:
            os.makedirs(cand, exist_ok=False)      # 原子占位，绝不覆盖已有备份
            dest = cand
            break
        except FileExistsError:
            continue
    if not dest:
        return {"backed_up": False, "path": "", "note": "备份目录名连续占用，跳过本次备份"}

    copied = 0
    try:
        for root, _dirs, files in os.walk(cell_path):
            rel = os.path.relpath(root, cell_path)
            target = dest if rel == "." else os.path.join(dest, rel)
            os.makedirs(target, exist_ok=True)
            for f in files:
                shutil.copy2(os.path.join(root, f), os.path.join(target, f))
                copied += 1
    except OSError as e:
        shutil.rmtree(dest, ignore_errors=True)    # 半份备份比没有更误导
        return {"backed_up": False, "path": "", "note": f"备份复制失败: {e}"}

    _prune_backups(parent, base)
    return {"backed_up": True, "path": dest, "files": copied, "note": ""}


def _prune_backups(parent: str, base_prefix: str) -> None:
    """只保留最近 KEEP_BACKUPS 份（目录名带时间戳，可直接排序）。"""
    try:
        entries = sorted(d for d in os.listdir(parent) if d.startswith(base_prefix))
        for d in entries[:-KEEP_BACKUPS]:
            shutil.rmtree(os.path.join(parent, d), ignore_errors=True)
    except OSError:
        pass


def _backup_design(ws, library: str, cell: str) -> dict:
    """备份一个 cell（任何异常都折算成 backed_up=False + note，绝不打断写入）。"""
    try:
        return _backup_from_path(_cell_path(ws, library, cell),
                                 library, cell, str(getattr(ws, "path", "")))
    except Exception as e:  # noqa: BLE001
        return {"backed_up": False, "path": "",
                "note": f"备份阶段异常: {type(e).__name__}: {e}"}


# ---------------------------------------------------------------------------
# 固定操作：建图 + 连线检查 + 只读复核（替代逐条 run_python 探索式建图）
# ---------------------------------------------------------------------------

def _xy_point(point):
    """点 -> (x, y)。PointF 的暴露方式在不同构建里不统一，这里都试一遍。"""
    if hasattr(point, "x") and hasattr(point, "y"):
        return (float(point.x), float(point.y))
    try:
        return (float(point[0]), float(point[1]))
    except Exception:  # noqa: BLE001
        pass
    for attr in ("get_x", "X"):
        if hasattr(point, attr):
            return (float(getattr(point, attr)), float(point.y))
    raise TypeError(f"无法从 {type(point).__name__} 取坐标（请用元组 (x, y)）")


def _set_param(inst, name, value):
    """设置实例参数。inst.parameters 是 **list[Param]**（不是 dict！）。

    字符串型参数（Subst、SweepVar…）的值**必须带双引号**，否则网表里出现
    Subst=MSUB1，hpeesofsim 会报
    "Expected a substrate model for parameter `Subst'"。
    按"原值是引号包着的"自动补引号。

    **离散选项表参数**（原厂料号等）：只能选 form，不能自填数值。
    此前实现里，值不是任何 form 名时会静默走 ``p.value = value`` ——
    写错的料号被吞掉、到仿真才炸（或干脆变成一个合法但错误的自由文本）。
    现在先按 form 名 / 料号 / 网表序号解析；解析不到且该参数**不允许自由
    文本**就当场报错，并给出最接近的料号（问题在放置时就暴露）。
    """
    raw_value = str(value)
    plain = (raw_value[1:-1] if raw_value.startswith('"') and raw_value.endswith('"')
             else raw_value)
    for p in list(inst.parameters):
        if str(getattr(p, "name", "")) == str(name):
            try:
                old = str(getattr(p, "value", "") or "")
            except Exception:  # noqa: BLE001
                old = ""
            definition = getattr(p, "definition", None)
            # 常量 form 用 *form 名* 选择，不是网表值
            # （料号的网表值是序号，如 PartNumber=2）。
            # 1) 先按 form 名精确选 —— 这是最可靠、也是原来就有的路径；
            forms = getattr(definition, "formset", None)
            lookup = getattr(forms, "find_form_by_name", None)
            selected = lookup(plain) if callable(lookup) else None
            is_constant = getattr(selected, "is_constant_form", None)
            selected_form = (plain if (selected is not None
                                       and callable(is_constant)
                                       and is_constant(selected)) else "")
            problems: list = []
            match: dict = {}
            if not selected_form:
                # 2) 再按「料号 / 显示值 / 网表序号」解析到 form，
                #    解析不到且该参数不允许自由文本 -> 当场报错（不用 p.value 兜底）
                try:
                    choices = model_ops._enumerate_choices(p)
                except Exception:  # noqa: BLE001 — 判不了选项表就退回旧行为
                    choices = {}
                if choices.get("available"):
                    try:
                        match = model_ops._match_choice(str(name), plain, choices)
                    except Exception:  # noqa: BLE001
                        match = {}
                    if match.get("is_selection"):
                        selected_form = str(match.get("selected_form") or "")
                        problems = list(match.get("problems") or [])
            if selected_form:
                p.form_name = selected_form
                value = selected_form
            elif problems:
                # problems 里已经写清选项表名、示例 form、最接近的料号与
                # search_model_parts 提示，不要再拼一遍。
                raise ValueError(" ".join(problems))
            elif old.startswith('"') and old.endswith('"') and len(old) >= 2:
                if not (raw_value.startswith('"') and raw_value.endswith('"')):
                    raw_value = f'"{raw_value}"'
                p.value = raw_value
                value = raw_value
            else:
                # 与旧行为一致：调用方给什么写什么（引号也照原样保留），
                # 只有「常量 form 选择」那条路径才用剥了引号的名字。
                p.value = raw_value
                value = raw_value
            callback = getattr(inst, "invoke_item_parameter_changed_callback", None)
            if callable(callback):
                callback([str(name)])
            elif getattr(definition, "callbacks", None):
                raise RuntimeError(f"参数 {name} 已改变，但当前 ADS API 无法执行模型参数回调")
            return f"{getattr(inst, 'inst_name', '')}.{name} = {value}"
    raise KeyError(
        f"{getattr(inst, 'inst_name', inst)!r} 上没有参数 {name!r}；可用: "
        f"{[str(getattr(p, 'name', '')) for p in list(inst.parameters)][:30]}"
    )


def _find_pin_on(inst, label):
    """按编号（1、2）或名字（'P1'）找实例上的引脚。"""
    for p in list(inst.inst_pins):
        lbl = _pin_label(p)
        if str(lbl) == str(label) or str(getattr(p, "master_pin", "")) == str(label):
            return p
    avail = [_pin_label(p) for p in list(inst.inst_pins)]
    raise KeyError(f"实例 {_inst_name(inst)!r} 上找不到引脚 {label!r}；可用: {avail}")


def _bind_pins(design, pa, pb):
    """把两个引脚显式绑到同一网络。

    **几何重合不等于电气连通**（2026-09-24 实测）：add_wire 端点精确落在
    引脚上，网表里两个引脚仍在各自独立的 N__x 节点上 —— ADS 不会为 API
    画的线自动做连通提取。pin.net 可赋值，显式绑定后网表才真正共享节点。
    """
    old_net = getattr(pa, "net", None)
    other_net = getattr(pb, "net", None)
    # Ground must survive either endpoint order; choosing pb unconditionally
    # disconnects a ground symbol when it is supplied as endpoint a.
    if old_net is not None and getattr(old_net, "is_global_ground", False):
        net = old_net
    else:
        net = other_net or old_net
    if net is None:
        try:
            net = design.add_scalar_net()
        except Exception as e:  # noqa: BLE001
            raise RuntimeError(f"创建网络失败: {type(e).__name__}: {e}")
    try:
        # 两端已有各自的网络时，要把旧网络上的全部引脚一起迁移。
        # 只修改 pa/pb 会拆断旧网络中先前连好的其它元件。
        displaced = other_net if net is old_net else old_net
        if displaced is not None and _net_label(displaced) != _net_label(net):
            old_name = _net_label(displaced)
            for inst in list(design.instances):
                for pin in list(inst.inst_pins):
                    current = getattr(pin, "net", None)
                    if current is displaced or (old_name and _net_label(current) == old_name):
                        pin.net = net
        pa.net = net
        pb.net = net
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"绑定引脚网络失败: {type(e).__name__}: {e}")


def _ortho_points(x1, y1, x2, y2):
    """两点间曼哈顿走线：共轴走直线，否则按主导方向加一个 90° 拐弯。

    ADS 的 add_wire 端点不对齐就画大斜线（Wilkinson_5G9 上 R1 的连线
    斜穿全图，2026-09-24 用户截图点名）；显式给拐点保证横平竖直。
    横向为主时先竖直离开源引脚、再水平进入目标引脚（目标引脚几乎都是
    水平朝向，这样最后一助手直进引脚）；纵向为主反之。
    """
    if abs(x2 - x1) < 1e-9 or abs(y2 - y1) < 1e-9:
        return [(x1, y1), (x2, y2)]
    if abs(x2 - x1) >= abs(y2 - y1):
        return [(x1, y1), (x1, y2), (x2, y2)]
    return [(x1, y1), (x2, y1), (x2, y2)]


def _symbol_boxes(design):
    """符号外框 + 该实例的**真实引脚坐标**；缺少 bbox 的离线替身不参与避障。

    带引脚坐标是必须的（2026-10-14）：端点符号豁免只能按"段端点落在真实
    引脚上"判定，靠 bbox 猜会把"穿过自己符号体"的线放行 —— J310 那根
    (6.25,-0.3)->(6.25,0.5) 就是这样溜过几何门禁的。
    """
    boxes = []
    for inst in list(design.instances):
        try:
            box = inst.bbox
            lo, hi = box.lower_left, box.upper_right
            rect = (float(lo.x), float(lo.y), float(hi.x), float(hi.y))
            if rect[2] > rect[0] and rect[3] > rect[1]:
                boxes.append((_inst_name(inst), rect, _inst_pin_points(inst)))
        except Exception:  # noqa: BLE001
            continue
    return boxes


def _inst_pin_points(inst):
    """实例全部引脚的绝对坐标（在线版，读真实 snap_point）。"""
    out = []
    for pin in list(getattr(inst, "inst_pins", []) or []):
        snap = getattr(pin, "snap_point", None)
        if snap is None:
            continue
        try:
            x, y = _xy_point(snap)
        except Exception:  # noqa: BLE001
            continue
        out.append((round(float(x), 6), round(float(y), 6)))
    return tuple(out)


def _escape_allowance(a, b, lower: float, upper: float, along: bool) -> float:
    """端点符号豁免：允许段**从引脚进入并贴着符号体走到另一侧**，
    但不允许它停在符号体深处。

    实测两类都必须放行（否则任何 R/L/FET 接线都布不出来）：
      * 引脚在符号体**边界**上：MLIN (1,0)、R 的引脚落在 ±0.06875 体内；
      * 段沿符号轴从一侧引脚走到另一侧引脚：R 的 1→2、FET 的 gate→drain。

    必须拒绝的是"停在体���"：J310 实测 FET 那根 (6.25,-0.3)->(6.25,0.5)，
    从封装 L 的引脚进来就停在器件核心中间，没有接到任何引脚。

    判据：段在符号纵向（沿轴）上的覆盖必须**贯穿或贴到某个引脚**，
    即段的另一端落在符号体内/边界上时才算引脚连线；否则只是插入。
    """
    lo, hi = sorted((a[1], b[1])) if not along else sorted((a[0], b[0]))
    # 段的两端沿轴向分别在哪
    e0, e1 = (a[1], b[1]) if not along else (a[0], b[0])
    # "引脚带" = 符号外框沿轴向再放宽 PIN_ESCAPE_LEN（引脚点画在边界上，
    # 或像 R/FET 那样落在体内一点，都在这个带里）。
    band_lo, band_hi = lower - PIN_ESCAPE_LEN, upper + PIN_ESCAPE_LEN
    inside_endpoints = [e for e in (e0, e1)
                        if band_lo - 1e-9 <= e <= band_hi + 1e-9]
    if not inside_endpoints:
        # 两端都在引脚带外 = 段只是插进符号体深处，不该豁免。
        # 额度退化成"最浅的那点插入深度"，插入越深越拒。
        return -1.0 if lo > upper + PIN_ESCAPE_LEN or hi < lower - PIN_ESCAPE_LEN \
            else 0.0
    # 两端都在引脚带内 = 沿轴从一侧引脚接到另一侧引脚（合法），
    # 额度给满整个符号跨度。
    if len(inside_endpoints) == 2:
        return (upper - lower) + 2 * PIN_ESCAPE_LEN
    # 只有一端在带内：从该引脚出发，允许走出符号体外一小段。
    anchor = inside_endpoints[0]
    return abs(anchor - (lower if abs(anchor - lower) < abs(anchor - upper)
                         else upper)) + PIN_ESCAPE_LEN


def _nearest_edge_dist(lo: float, hi: float, lower: float, upper: float) -> float:
    """区间 [lo,hi] 落在 [lower,upper] 内时，最近那条边到区间的距离。

    用于把"引脚逃逸豁免"限定在引脚附近：贴着符号边界的那一小段合法，
    越往符号深处走越不合法。
    """
    return min(abs(lo - lower), abs(lo - upper),
               abs(hi - lower), abs(hi - upper))


def _escape_from_pin(a, b, lower: float, upper: float, along: bool) -> float:
    """端点符号里、从**引脚**出发合法的那一段有多长。

    段的两端里有一端是这个符号的引脚（`_segment_hits_box` 已用引脚带确认过）。
    从那个引脚沿段方向走到符号外框的距离，就是合法逃逸长度；再多就是穿体。

    这样三种真实形态都判对（2026-10-14 ADS 实测）：
      * R/L 沿轴 1→2、FET gate→drain：引脚在外框上，逃逸长 0 → 整段都在
        框内，但另一端也是引脚，由调用方整段放行；
      * MLIN 边界引脚的 T 结、BFR106 c 脚向外出线：引脚在框上或体内一点，
        逃逸长 = 引脚到框边 + PIN_ESCAPE_LEN；
      * J310 那根 (6.25,-0.3)->(6.25,0.5)：从封装 L 引脚进来，穿过 FET
        框内 0.55 格仍没接到 FET 任何引脚 → 0.55 > 逃逸长 → 判穿体。
    """
    e0, e1 = (a[1], b[1]) if along else (a[0], b[0])
    # 候选引脚端：落在框外或框边上的那一端
    best = 0.0
    for e, other in ((e0, e1), (e1, e0)):
        if e < lower - PIN_ESCAPE_LEN or e > upper + PIN_ESCAPE_LEN:
            # 明显在框外 → 引脚就在框外，逃逸长度为 0（整段都要在框外）
            return 0.0
        depth = min(abs(e - lower), abs(e - upper))
        # 引脚到框边的距离 + 允许再走一小段离开框
        best = max(best, depth + PIN_ESCAPE_LEN)
    return best


def _segment_hits_box(a, b, box, strict=False, pins=None, eps=_GEOM_EPS_WRITE):
    """线段是否撞到符号占位盒 —— 转发到 ``geometry_policy.segment_hits_box``。

    **规划 / 写入 / 保存后复核三处共用同一份实现**（R-02 穿符号体、
    R-04 贴边骑行）。这个薄封装保留下来只为两件事：一是数十个历史调用点
    与测试用的是这个私有名，二是把本阶段的容差写死在默认参数里 ——
    规划/写入用 1e-8（贴边即算命中，宁可规划期就拒，避免在线 add_wire
    之后被复核判违规）。

    豁免语义见 ``geometry_policy.segment_hits_box`` 的 docstring（端点
    必须落在该符号**真实引脚**上才整段豁免；J310 那根从封装 L 引脚进来
    停在 FET 核心中间的线因此判穿体）。
    """
    return geometry_policy.segment_hits_box(a, b, box, strict=strict,
                                            pins=pins, eps=eps)


def _segment_hits_route(a, b, old_a, old_b, endpoints, old_endpoints,
                        eps=_GEOM_EPS_WRITE):
    """线段与已有导线的交叉/重叠/搭接 —— 转发到 ``geometry_policy``。

    R-05/R-06/R-07（异网）与 R-08/R-09/R-10（同网）都建立在这个原语
    之上；分级由 ``schematic_rules.classify_wire_relation`` 统一决定。
    """
    return geometry_policy.segment_hits_route(a, b, old_a, old_b,
                                              endpoints, old_endpoints, eps=eps)


def _box_owning_pins(pt, boxes):
    """引脚点压在哪些符号的**边界**上 → 归属符号名列表。

    多个符号共享同一引脚点时（对称一分三的直通臂引脚与分叉引脚同点），
    必须返回**全部** —— 只回第一个会把其余符号留在非豁免表里，出线擦边
    被误拒，直通臂的任何走线都找不到路。实现转发到
    ``geometry_policy.boxes_owning_pin``（R-02 豁免判据的边界定义只此一份）。
    """
    return geometry_policy.boxes_owning_pin(pt, boxes)


def _box_owning_pin(pt, boxes):
    """同上，只回第一个（历史调用点的口径：单符号豁免）。"""
    owners = _box_owning_pins(pt, boxes)
    return owners[0] if owners else None


def _shallow_pin_tap(a, b, box, pins, tap_pins=None):
    """R20：仅允许浅穿本实例引脚，写入时还须命中同网引脚集合。"""
    if not pins:
        return False
    eps = 1e-6
    axis = 1 if abs(a[0] - b[0]) < eps else 0
    cross = 1 - axis
    low = max(box[axis], min(a[axis], b[axis]))
    high = min(box[axis + 2], max(a[axis], b[axis]))
    if high - low > 0.5 + eps:
        return False
    for pin in pins:
        if abs(pin[cross] - a[cross]) >= eps or not low - eps <= pin[axis] <= high + eps:
            continue
        if tap_pins is None or any(abs(px - pin[0]) < eps and abs(py - pin[1]) < eps
                                   for px, py in tap_pins):
            return True
    return False


def _route_clear(points, boxes, routes, endpoints=None, pin_boxes=(), net=None,
                 tap_pins=()):
    """正交走线清空检查。routes 元素是 (折线, net 标签) 或裸折线(视作
    无 net);net 相同的两条线表达同一电气节点 —— 重叠是共享走廊段、
    交叠是 T 形分支,全部豁免(2026-09-29 用户规则 2:先按网络规划共享
    线段,不再各拉平行线)。

    tap_pins（2026-09-30 R20）：与本连线同电气节点的全部引脚点 ——
    线段在符号内相交不超过 0.5 格且命中该符号的同网引脚才是合法 T 搭，
    不算穿体。真实电容/电阻符号的顶板常高出引脚行 ~0.06 格，同网
    直连被误判穿体后 _route_around 各自绕行，画出重复竖线与平行
    车道（CE_FM_Amp_AGENT 输出行实测）。"""
    ends = endpoints if endpoints is not None else {points[0], points[-1]}
    exempt = set(pin_boxes)

    for a, b in zip(points, points[1:]):
        if a == b:
            continue
        if abs(a[0] - b[0]) > 1e-8 and abs(a[1] - b[1]) > 1e-8:
            return False
        for entry in boxes:
            name, box = entry[0], entry[1]
            # boxes 元素可为 (name, box) 或 (name, box, pins)；带 pins 时
            # 端点豁免按**真实引脚**判定（2026-10-14，见 _segment_hits_box）
            pins = entry[2] if len(entry) > 2 else None
            if _segment_hits_box(a, b, box, strict=name in exempt, pins=pins):
                if tap_pins and _shallow_pin_tap(a, b, box, pins, tap_pins):
                    continue
                return False
        for old_route in routes:
            if isinstance(old_route, tuple):
                old_points, old_net = old_route
            else:
                old_points, old_net = old_route, None
            if net is not None and old_net == net:
                continue
            old_ends = {old_points[0], old_points[-1]}
            if any(_segment_hits_route(a, b, c, d, ends, old_ends)
                   for c, d in zip(old_points, old_points[1:])):
                return False
    return True


def _route_around(start, end, boxes, routes, pin_boxes=(), net=None,
                  tap_pins=()):
    """在符号外侧的正交网格上找最短清晰路径，优先少拐弯。

    pin_boxes：连线两端引脚所属的符号名 —— 这些符号对该连线的导线用
    "只判内部"的宽松规则（引脚压在符号边界上，出线擦边不可避免）。
    """
    import heapq

    direct = _ortho_points(*start, *end)
    if _route_clear(direct, boxes, routes, pin_boxes=pin_boxes, net=net,
                    tap_pins=tap_pins):
        return direct
    other = [start, (end[0], start[1]), end] if direct[1][0] == start[0] else \
        [start, (start[0], end[1]), end]
    if _route_clear(other, boxes, routes, pin_boxes=pin_boxes, net=net,
                    tap_pins=tap_pins):
        return other

    margin = 0.25
    xs = {start[0], end[0]}
    ys = {start[1], end[1]}
    for _be in boxes:
        left, bottom, right, top = _be[1]
        xs.update((left - margin, right + margin))
        ys.update((bottom - margin, top + margin))
    for old_route in routes:
        points = old_route[0] if isinstance(old_route, tuple) else old_route
        for x, y in points:
            xs.update((x - margin, x, x + margin))
            ys.update((y - margin, y, y + margin))

    def _search(grid_xs, grid_ys):
        grid_xs, grid_ys = sorted(grid_xs), sorted(grid_ys)
        grid = {(x, y) for x in grid_xs for y in grid_ys
                if not any(left < x < right and bottom < y < top
                           for _be in boxes
                           for left, bottom, right, top in (_be[1],))}
        # A*：剩余曼哈顿距离是正交路径代价的下界。缓存仅限本次网格。
        xpos = {v: i for i, v in enumerate(grid_xs)}
        ypos = {v: i for i, v in enumerate(grid_ys)}
        clear = {}
        queue = [(0.0, 0.0, 0, start, None, (start,))]
        best = {}
        while queue:
            _, cost, bends, point, direction, path = heapq.heappop(queue)
            state = (point, direction)
            if cost > best.get(state, float("inf")) + 1e-8:
                continue
            if point == end:
                turns = [path[0]]
                for a, b, c in zip(path, path[1:], path[2:]):
                    if (a[0] == b[0]) != (b[0] == c[0]):
                        turns.append(b)
                return turns + [end]
            x, y = point
            neighbors = []
            ix, iy = xpos[x], ypos[y]
            for nx in (ix - 1, ix + 1):
                if 0 <= nx < len(grid_xs):
                    neighbors.append(((grid_xs[nx], y), "h"))
            for ny in (iy - 1, iy + 1):
                if 0 <= ny < len(grid_ys):
                    neighbors.append(((x, grid_ys[ny]), "v"))
            for neighbor, new_dir in neighbors:
                if neighbor not in grid:
                    continue
                turn = direction is not None and direction != new_dir
                next_cost = cost + abs(neighbor[0] - x) + abs(neighbor[1] - y) + (0.2 if turn else 0)
                next_state = (neighbor, new_dir)
                if next_cost + 1e-8 < best.get(next_state, float("inf")):
                    edge = (point, neighbor)
                    if edge not in clear:
                        clear[edge] = _route_clear(edge, boxes, routes, {start, end},
                                                   pin_boxes=pin_boxes, net=net)
                    if not clear[edge]:
                        continue
                    best[next_state] = next_cost
                    estimate = next_cost + abs(neighbor[0] - end[0]) + abs(neighbor[1] - end[1])
                    heapq.heappush(queue, (estimate, next_cost, bends + int(turn), neighbor,
                                           new_dir, path + (neighbor,)))
        return None

    path = _search(xs, ys)
    if path is None:
        # 细化重试（2026-10-12 FM_MURATA 实测）：网格列只有 障碍±margin
        # 与已有线±margin 两族。两条相邻平行线相距恰好 0.25（如发射极
        # 竖线 x=12.4 与绕行竖线 x=12.65）时，缝隙里没有任何可达列 ——
        # 而它正是唯一出口，粗网格整片搜死。补插相邻网格线的中点再搜。
        fine_xs, fine_ys = set(xs), set(ys)
        ordered_xs, ordered_ys = sorted(xs), sorted(ys)
        for a, b in zip(ordered_xs, ordered_xs[1:]):
            fine_xs.add((a + b) / 2.0)
        for a, b in zip(ordered_ys, ordered_ys[1:]):
            fine_ys.add((a + b) / 2.0)
        path = _search(fine_xs, fine_ys)
    if path is not None:
        return path
    raise RuntimeError(schematic_rules.format_stage_violation(
        schematic_rules.STAGE_WRITE,
        f"无法找到不穿元件、不交叉的正交走线：{start} -> {end}"))


def _wire_gaps(a, b, segments, eps=_GEOM_EPS_WRITE):
    """从正交段中扣除已画的共线区间，返回按原方向排列的缺口。"""
    axis = 0 if abs(a[0] - b[0]) > eps else 1
    other = 1 - axis
    lo, hi = sorted((a[axis], b[axis]))
    if hi - lo <= eps:
        return []
    intervals = []
    for c, d in segments:
        if abs(c[other] - a[other]) > eps or abs(d[other] - a[other]) > eps:
            continue
        left, right = sorted((c[axis], d[axis]))
        if right > lo and left < hi:
            intervals.append((max(lo, left), min(hi, right)))

    def point(value):
        return (value, a[1]) if axis == 0 else (a[0], value)

    gaps = []
    cursor = lo
    for left, right in sorted(intervals):
        if left > cursor + eps:
            gaps.append((point(cursor), point(left)))
        cursor = max(cursor, right)
    if hi > cursor + eps:
        gaps.append((point(cursor), point(hi)))
    if a[axis] > b[axis]:
        return [(end, start) for start, end in reversed(gaps)]
    return gaps


def _same_net_segments(routes, net):
    if net is None:
        return []
    return [(a, b) for route in routes if isinstance(route, tuple) and route[1] == net
            for a, b in zip(route[0], route[0][1:])]


def _wire_path_exists(start, end, segments):
    """同网线段经端点或 T 接可达时，才能省去整条连接。"""
    if geometry_policy.points_equal(start, end, _GEOM_EPS_WRITE):
        return True
    def on(seg, pt):
        return geometry_policy.segment_through_point(*seg, pt, eps=_GEOM_EPS_WRITE)
    todo = [seg for seg in segments if on(seg, start)]
    unseen = set(segments).difference(todo)
    while todo:
        seg = todo.pop()
        if on(seg, end):
            return True
        adjacent = {s for s in unseen if any(on(seg, p) for p in s)
                    or any(on(s, p) for p in seg)}
        unseen.difference_update(adjacent)
        todo.extend(adjacent)
    return False


def _wire_connection(design, conn, routes=None) -> None:
    """按 {"a": [实例名, 引脚], "b": [实例名, 引脚]} 连接两个引脚。

    画线（给人看、给 GUI 看）+ 显式网络绑定（给网表用），缺一不可。
    端点不共轴时自动加 90° 拐点走曼哈顿线；conn 给 waypoints 时按给定
    折点走（自动布局之外的手工微调用）；conn["_net"] 是走线计划标注的
    电气网络 —— 同 net 的线段重叠=共享走廊段，避障时豁免。
    """
    if not isinstance(conn, dict) or not conn.get("a") or not conn.get("b"):
        raise RuntimeError(
            f"connections 每项需要 {{\"a\": [实例, 引脚], \"b\": [实例, 引脚]}}: {conn!r}")

    def inst(name):
        for i in list(design.instances):
            if _inst_name(i) == str(name):
                return i
        raise KeyError(f"找不到实例 {name!r}（它必须在本次 instances 里，或已存在于设计中）")

    pa = _find_pin_on(inst(conn["a"][0]), conn["a"][1])
    pb = _find_pin_on(inst(conn["b"][0]), conn["b"][1])
    x1, y1 = _xy_point(pa.snap_point)
    x2, y2 = _xy_point(pb.snap_point)
    # 规划时的主线可能尚未写入或已绕行。只复用能证明覆盖的同网几何。
    existing = routes if routes is not None else []
    net = conn.get("_net")
    covered = _same_net_segments(existing, net)
    if conn.get("_bind_only") and _wire_path_exists((x1, y1), (x2, y2), covered):
        _bind_pins(design, pa, pb)
        return
    # 同网引脚点（R20）：T 搭合法性判定用 —— 本连线的电气节点上
    # 全部引脚（含自身两端）都是已验证节点；真实电容/电阻顶板高出
    # 引脚行 ~0.06 格，同网直连无此豁免会被误判穿体后各自绕行
    _my_net = _net_label(getattr(pa, "net", None))
    tap_pins = []
    if _my_net:
        for _i2 in list(design.instances):
            for _p2 in list(getattr(_i2, "inst_pins", []) or []):
                if _net_label(getattr(_p2, "net", None)) == _my_net:
                    _s2 = getattr(_p2, "snap_point", None)
                    if _s2 is not None:
                        _xy2 = _xy_point(_s2)
                        tap_pins.append((_xy2[0], _xy2[1]))
    boxes = _symbol_boxes(design)
    pin_boxes = []
    for pt in ((x1, y1), (x2, y2)):
        pin_boxes.extend(_box_owning_pins(pt, boxes))
    pin_boxes = list(dict.fromkeys(pin_boxes))
    if conn.get("waypoints"):
        pts = [(x1, y1)] + [(float(w[0]), float(w[1]))
                            for w in conn["waypoints"]] + [(x2, y2)]
        if not _route_clear(pts, boxes, existing, pin_boxes=pin_boxes,
                            net=net, tap_pins=tap_pins):
            raise RuntimeError(schematic_rules.format_stage_violation(
                schematic_rules.STAGE_WRITE,
                f"指定折点使导线穿过元件或与已有导线交叉/重叠：{conn}"))
    else:
        pts = _route_around((x1, y1), (x2, y2), boxes, existing,
                            pin_boxes=pin_boxes, net=net, tap_pins=tap_pins)
    # ADS 对多折点 wire 的显示并不稳定；逐段建立水平/垂直线，避免 GUI
    # 把首尾引脚直接画成一条跨图斜线。网络仍由下面的显式绑定保证。
    # 规划器的布尔掩码不是段号。写入阶段按实际覆盖重新消重，
    # 也适用于规划路径失效、部分重合和长线晚于短线写入的情形。
    for a, b in zip(pts, pts[1:]):
        if abs(a[0] - b[0]) > _GEOM_EPS_WRITE and abs(a[1] - b[1]) > _GEOM_EPS_WRITE:
            raise RuntimeError(schematic_rules.format_violation(
                "R-01", f"走线包含斜段: {a} -> {b}"))
        for left, right in _wire_gaps(a, b, covered):
            design.add_wire([left, right])
            covered.append((left, right))
    _bind_pins(design, pa, pb)
    if routes is not None:
        routes.append((pts, net))


def _wire_all_connections(design, connections, routed) -> None:
    """按给定顺序走完全部连接；折点被拒的连接延后到其余连接画完再重寻。

    为什么延后（2026-10-12 FM_MURATA 实测）：走线计划的折点是用保守
    估算的符号盒算出来的，真实 bbox 更大时会被在线复核拒绝；如果被拒
    连接**立即**改走在线寻路，兜底绕行线可能横封关键走廊，让后面本可
    直连的连接彻底无路（R1->CB 折点被拒 → 立即兜底绕行 → Q1->LC 随后
    找不到任何正交路径，整图构建失败）。延后后其余连接先占位，被拒
    连接在剩余空位上重寻，实测全图可通。
    """
    deferred, shared = [], []
    for conn in connections:
        if conn.get("_bind_only"):
            shared.append(conn)
            continue
        try:
            _wire_connection(design, conn, routed)
        except RuntimeError as wire_err:
            if "指定折点" not in str(wire_err):
                raise
            import sys as _sys2, os as _os2
            if _os2.environ.get("WIRE_FALLBACK_DEBUG"):
                print(f"[wire-fallback] {conn.get('a')}->{conn.get('b')} "
                      f"折点被拒，延后重寻: {wire_err}", file=_sys2.stderr)
            # 折点与 _skip_segs 都按计划路径的段下标计算，对重寻出的新路径
            # 不成立 —— 一并剥掉，避免跳过错误的段
            deferred.append({k: v for k, v in conn.items()
                             if k not in ("waypoints", "_skip_segs")})
    # 主线重寻完成后才判断依赖它的分支是否仍有覆盖。
    for conn in deferred + shared:
        try:
            _wire_connection(design, conn, routed)
        except RuntimeError as retry_err:
            raise RuntimeError(schematic_rules.format_stage_violation(
                schematic_rules.STAGE_WRITE,
                f"连接 {conn.get('a')} -> {conn.get('b')} 的走线失败"
                f"（延后重寻或补画分支未通过）：{retry_err}")) from retry_err


# ---------------------------------------------------------------------------
# 导线几何硬门禁：读取设计里的真实导线，逐段复核（build_schematic 保存后
# 复核与 run_python 手工路径 save() 前置检查共用）。
#
# 背景证据（Wilkinson_1G7_ML，2026-09-28 用户截图点名 R1 上下斜线）：
# build_schematic 的连线全部经 _wire_connection 正交门禁，但 run_python 的
# 手工 connect()/add_wire 直接把两个不共轴的引脚连成一条斜线，保存后的
# 设计里躺着 (7,-6)->(8.5,-2) 和 (7,-1)->(8.5,0) 两段斜线。门禁必须覆盖
# "保存前后都能读到的真实几何"，而不是只信建图前的规划坐标。
# ---------------------------------------------------------------------------

_GEOM_EPS = 1e-6


def _shape_polyline(shape):
    """shape 的折线顶点。返回 (顶点列表, 是否精确)。

    Outline.points 给真实顶点（含多折点）；拿不到时退化 bbox 只能表达
    "直线段"（共线 bbox），非退化 bbox 的形状几何未知（可能是正交折线、
    矩形或斜线），按精确=False 交给调用方如实标注，绝不臆测顶点。
    """
    try:
        ol = shape.get_outline()
        raw = getattr(ol, "points", None)
        if raw is None:
            raw = ol
        pts = [_xy_point(p) for p in list(raw)]
        if len(pts) >= 2:
            return pts, True
    except Exception:  # noqa: BLE001 — outline 读不出就退 bbox
        pass
    try:
        b = shape.bbox
        x1, y1 = float(b.lower_left.x), float(b.lower_left.y)
        x2, y2 = float(b.upper_right.x), float(b.upper_right.y)
    except Exception:  # noqa: BLE001
        return [], False
    if abs(x1 - x2) < _GEOM_EPS or abs(y1 - y2) < _GEOM_EPS:
        return [(x1, y1), (x2, y2)], True
    return [(x1, y1), (x2, y2)], False


def _design_wire_routes(design):
    """设计里已有导线的折线列表（避障用：追加布线不得压过旧线）。"""
    routes = []
    try:
        shapes = list(design.shapes)
    except Exception:  # noqa: BLE001
        return routes
    for s in shapes:
        pts, exact = _shape_polyline(s)
        if exact and len(pts) >= 2:
            routes.append((pts, None))
    return routes


def _verify_drawn_routes(actual, routes, geo):
    """落盘几何覆盖与引脚网络检查互补。允许 ADS 合并或拆分线段。"""
    missing = []
    for pts, net in routes:
        for a, b in zip(pts, pts[1:]):
            for left, right in _wire_gaps(a, b, actual, eps=_GEOM_EPS):
                missing.append(f"{net or '未标记网络'} {left} → {right}")
    if missing:
        if geo["unverified"]:
            geo["unverified"].append(
                f"部分图形不可读，无法确认 {len(missing)} 处导线覆盖：" + "；".join(missing[:6]))
        else:
            geo["problems"].append(
                f"保存后发现 {len(missing)} 处导线缺段：" + "；".join(missing[:6]))


def _seg_violation(a, b, c, d):
    """两段的关系 —— 转发到 ``geometry_policy.segment_relation``。

    返回 None（无接触/仅端点相接）或 (kind, point)：kind 为 "overlap"
    共线重叠 / "t" 一段端点搭在另一段中部 / "cross" 内部交叉。端点对
    端点相接（拐弯、链式相接）不算违规。**分级**（按网络归属判成
    R-05/R-06/R-07 阻断还是 R-08/R-09/R-10 警告）不在这里，由
    ``schematic_rules.classify_wire_relation`` 统一决定。

    复核期容差 ``_GEOM_EPS``=1e-6：坐标从磁盘读回只有约 6 位有效，
    用规划期的 1e-8 会把"本该相接的两段"判成不相接。
    """
    return geometry_policy.segment_relation(a, b, c, d, eps=_GEOM_EPS)


def _annotation_issues(design, by_name: dict) -> list:
    """保存后标注归属复核（bbox_annotation_only 实测框，2026-09-30）。

    与 7.5 的规划期避让不同，这里以**磁盘上真实标注框**为准：
    * 文字框到所属符号盒的间隙 >1.2 格 → 归属不可判读（悬空）；
    * 两个实例的文字框互压（pad 0.02）→ 读图歧义。
    返回人类可读 issue 列表；空 = 全部文字贴符号且互不重叠。
    只报告不拦截 —— 电气与几何门禁另有 problems；文字质量由
    auto_layout 的归属规则在规划期保证，这里是渲染级兜底。
    """
    boxes, syms = {}, {}
    for inst in list(design.instances):
        name = _inst_name(inst)
        try:
            bb = inst.bbox
            syms[name] = (float(bb.lower_left.x), float(bb.lower_left.y),
                          float(bb.upper_right.x), float(bb.upper_right.y))
        except Exception:  # noqa: BLE001
            continue
        try:
            if not getattr(inst, "has_ads_annotation", False):
                continue
            ab = inst.bbox_annotation_only
            boxes[name] = (float(ab.lower_left.x), float(ab.lower_left.y),
                           float(ab.upper_right.x), float(ab.upper_right.y))
        except Exception:  # noqa: BLE001
            continue

    def _gap(a, b):
        dx = max(b[0] - a[2], a[0] - b[2], 0.0)
        dy = max(b[1] - a[3], a[1] - b[3], 0.0)
        return (dx * dx + dy * dy) ** 0.5

    issues = []
    for name, ab in sorted(boxes.items()):
        if name not in syms:
            continue
        g = _gap(ab, syms[name])
        if g > 1.2:
            issues.append(schematic_rules.format_violation(
                "R-17",
                f"{name} 的标注文字距符号 {g:.2f} 格（>1.2），"
                "读图无法判定归属"))
    names = sorted(boxes)
    for i, na in enumerate(names):
        for nb in names[i + 1:]:
            a, b = boxes[na], boxes[nb]
            if not (a[2] < b[0] - 0.02 or b[2] < a[0] - 0.02
                    or a[3] < b[1] - 0.02 or b[3] < a[1] - 0.02):
                issues.append(schematic_rules.format_violation(
                    "R-18", f"{na} 与 {nb} 的标注文字互压"))
    return issues


def _geometry_report(design, expected_routes=()) -> dict:
    """读取设计里的真实导线几何并逐段复核，返回可序列化报告。

    检查项（全部基于读取到的几何，不是建图前的规划坐标）：
      problems  —— 斜段；穿越符号内部；无引脚的 T 形搭接；异网交叉/共线重叠
      warnings  —— 同网交叉/重叠（电学无害、图面可疑）；无引脚的端点链
      unverified—— 顶点读不出的 shape（如实标注，不臆测）

    网络归属：导线端点压在引脚上取引脚网络；端点互相重合的导线经并查集
    共享网络。归属不明的交叉记入 warnings（"未验证电学影响"）。
    """
    report = {"problems": [], "warnings": [], "unverified": [], "n_segments": 0}
    try:
        shapes = list(design.shapes)
    except Exception as e:  # noqa: BLE001
        report["unverified"].append(f"无法枚举导线图形（{type(e).__name__}: {e}）——"
                                    "斜线/交叉未验证")
        return report

    segments = []
    for s in shapes:
        pts, exact = _shape_polyline(s)
        if not pts:
            continue
        if not exact:
            try:
                b = s.bbox
                report["unverified"].append(
                    f"一个图形 (bbox {b.lower_left.x:.3g},{b.lower_left.y:.3g} ~ "
                    f"{b.upper_right.x:.3g},{b.upper_right.y:.3g}) 读不出折线顶点，"
                    "其是否含斜段/交叉未验证")
            except Exception:  # noqa: BLE001
                report["unverified"].append("一个图形读不出几何，未验证")
            continue
        for a, b in zip(pts, pts[1:]):
            if abs(a[0] - b[0]) < _GEOM_EPS and abs(a[1] - b[1]) < _GEOM_EPS:
                continue
            segments.append((a, b))
    report["n_segments"] = len(segments)
    if expected_routes:
        _verify_drawn_routes(segments, expected_routes, report)

    # 1) 斜段：硬错误（用户要求：每一段导线严格沿 X 或 Y）→ R-01
    for i, (a, b) in enumerate(segments):
        if abs(a[0] - b[0]) > _GEOM_EPS and abs(a[1] - b[1]) > _GEOM_EPS:
            report["problems"].append(schematic_rules.format_violation(
                "R-01",
                f"第 {i + 1} 段导线是斜线: ({a[0]:.4g},{a[1]:.4g}) -> "
                f"({b[0]:.4g},{b[1]:.4g})"))

    # 2) 引脚点表（网络归属 + 结点判定）
    pin_pts = {}
    for inst in list(design.instances):
        try:
            plist = list(inst.inst_pins)
        except Exception:  # noqa: BLE001
            continue
        for p in plist:
            sp = getattr(p, "snap_point", None)
            if sp is None:
                continue
            try:
                xy = _xy_point(sp)
            except Exception:  # noqa: BLE001
                continue
            key = (round(xy[0], 6), round(xy[1], 6))
            pin_pts.setdefault(key, []).append(
                (_inst_name(inst), _inst_master(inst), _pin_label(p),
                 _net_label(getattr(p, "net", None))))

    # 3) 并查集：端点重合的导线同分量；分量网络 = 分量内任一引脚的网络
    n = len(segments)
    parent = list(range(n))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(x, y):
        rx, ry = find(x), find(y)
        if rx != ry:
            parent[ry] = rx

    by_pt = {}
    for i, (a, b) in enumerate(segments):
        for pt in (a, b):
            by_pt.setdefault((round(pt[0], 6), round(pt[1], 6)), []).append(i)
    for idxs in by_pt.values():
        for j in idxs[1:]:
            union(idxs[0], j)
    comp_net = {}
    for pt, idxs in by_pt.items():
        for entry in pin_pts.get(pt, ()):
            if entry[3]:
                for i in idxs:
                    comp_net.setdefault(find(i), entry[3])

    # 4) 穿符号：段落在某实例符号 bbox 内部（边界可触及 = 引脚在边上）。
    #    引脚所属的符号用"只判内部"的宽松规则 —— 从引脚出线擦自己的
    #    符号边缘不可避免（实测 MLIN bbox 宽 1.0，引脚就在 bbox 边缘上）。
    boxes = _symbol_boxes(design)

    def _seg_exempt(a, b):
        """两端点若是某实例的引脚且压在该实例符号边界上 → 该符号宽松判定。"""
        exempt = set()
        for pt in (a, b):
            key = (round(pt[0], 6), round(pt[1], 6))
            for entry in pin_pts.get(key, ()):
                for _be in boxes:
                    nm, bx = _be[0], _be[1]
                    if nm == entry[0] and _box_owning_pin(pt, [(nm, bx)]) == nm:
                        exempt.add(nm)
        return exempt

    for i, (a, b) in enumerate(segments):
        if abs(a[0] - b[0]) > _GEOM_EPS and abs(a[1] - b[1]) > _GEOM_EPS:
            continue                       # 斜段已在上面单独报过
        exempt = _seg_exempt(a, b)
        for entry in boxes:
            name, box = entry[0], entry[1]
            pins = entry[2] if len(entry) > 2 else None
            if _segment_hits_box(a, b, box, strict=name in exempt, pins=pins):
                if _shallow_pin_tap(a, b, box, pins):
                    continue
                report["problems"].append(schematic_rules.format_violation(
                    "R-02",
                    f"导线 ({a[0]:.4g},{a[1]:.4g})->({b[0]:.4g},{b[1]:.4g}) "
                    f"穿过元件 {name} 的符号内部"))

    # 4.5) 导线穿文字：读真实标注 bbox（bbox_annotation_only，设计坐标）。
    #      文字避让由 auto_layout 的 7.5 步在规划级完成；这里是保存后
    #      用**真实标注位置**兜底复核——手工 move_annotation 挪到线上、
    #      或规划与实际路由分歧的绕行穿字，都逃不过这一层。警告级：
    #      不阻断保存，但在每次 build 结果里可见。
    for inst in list(design.instances):
        try:
            if not getattr(inst, "has_ads_annotation", False):
                continue
            ab = getattr(inst, "bbox_annotation_only", None)
            if ab is None:
                continue
            ax1, ay1 = float(ab.lower_left.x), float(ab.lower_left.y)
            ax2, ay2 = float(ab.upper_right.x), float(ab.upper_right.y)
            if ax2 - ax1 <= 1e-6 or ay2 - ay1 <= 1e-6:
                continue
            pad = 0.02
            box = (ax1 + pad, ay1 + pad, ax2 - pad, ay2 - pad)
            name = _inst_name(inst)
            for i, (a, b) in enumerate(segments):
                if _segment_hits_box(a, b, box, strict=False):
                    report["warnings"].append(schematic_rules.format_violation(
                        "R-16",
                        f"导线 ({a[0]:.4g},{a[1]:.4g})->"
                        f"({b[0]:.4g},{b[1]:.4g}) "
                        f"穿过 {name} 的文字区（bbox {box[0]:.3g},"
                        f"{box[1]:.3g}~{box[2]:.3g},{box[3]:.3g}）"))
        except Exception:  # noqa: BLE001 — 标注读不出就不查，不臆测
            continue

    # 5) 导线两两关系：T 形搭接 / 内部交叉 / 共线重叠，按网络归属分级
    #    分级本身**不在本函数里** —— 交给
    #    ``schematic_rules.classify_wire_relation``，它把
    #    (关系类型, 网络归属, 是否落在引脚上) 映射成唯一规则号 R-05..R-12；
    #    本函数只负责把规则号渲染成文案、按规则表的严重级投入
    #    problems/warnings。规划期、写入期查的是同一张表，三处不会再出现
    #    「规划放过、复核拦下」的口径漂移。
    for i in range(n):
        for j in range(i + 1, n):
            v = _seg_violation(segments[i][0], segments[i][1],
                               segments[j][0], segments[j][1])
            if v is None:
                continue
            kind, pt = v
            ni, nj = comp_net.get(find(i)), comp_net.get(find(j))
            at_pin = pt is not None and (round(pt[0], 6), round(pt[1], 6)) in pin_pts
            rid = schematic_rules.classify_wire_relation(kind, ni, nj, at_pin)
            if rid is None:
                # 端点搭在引脚上 = 明确结点（引脚网络由 _bind_pins 保证）
                continue
            where = (f"于 ({pt[0]:.4g},{pt[1]:.4g})" if pt is not None else "")
            if rid == "R-07":
                detail = (f"网络 {ni} 与 {nj} 的导线 T 形搭接{where}"
                          "（短路风险）")
            elif rid == "R-10":
                detail = (f"同一网络的导线 T 形分支{where}"
                          "（电气已显式绑定,图面正常）")
            elif rid == "R-12":
                detail = (f"导线端点搭在另一根导线中部{where}，且该点没有元件"
                          "引脚 —— 网络归属不明；请改为引脚到引脚连线")
            elif rid == "R-05":
                detail = f"网络 {ni} 与 {nj} 的导线交叉{where}（短路）"
            elif rid == "R-08":
                detail = (f"同一网络的两根导线交叉{where}"
                          "（电学无影响，图面可疑）")
            elif rid == "R-06":
                detail = f"网络 {ni} 与 {nj} 的导线共线重叠{where}"
            elif rid == "R-09":
                detail = f"同一网络的两根导线共线重叠{where}"
            elif rid == "R-11":
                # 交叉与共线重叠共用 R-11（网络归属不明），措辞按关系分
                if kind == "cross":
                    detail = (f"两根导线交叉{where}且网络归属不明 —— "
                              "电学影响未验证")
                else:
                    detail = (f"两根导线共线重叠{where}且网络归属不明 —— "
                              "未验证")
            else:                       # pragma: no cover - 规则表新增时的兜底
                detail = f"{kind} 关系{where}"
            msg = schematic_rules.format_violation(rid, detail)
            if schematic_rules.severity_of(rid) == schematic_rules.BLOCK:
                report["problems"].append(msg)
            else:
                report["warnings"].append(msg)

    # 6) 图面质量指标（2026-09-29 用户验收清单）：
    #    重复重合线段 / 拐弯数（按连通折线合并）/ 平行出线 / 同轴折返 /
    #    绕行系数。拐弯与绕行基于"端点重合并查集分量"拼回完整折线再
    #    统计 —— ADS 把一条折线存成多根直段，逐段数会误报为零。
    dup = 0
    seen_seg = {}
    for i, (a, b) in enumerate(segments):
        key = tuple(sorted([(round(a[0], 6), round(a[1], 6)),
                            (round(b[0], 6), round(b[1], 6))]))
        if key in seen_seg:
            dup += 1
            report["problems"].append(schematic_rules.format_violation(
                "R-13",
                f"重复重合线段：第 {seen_seg[key] + 1} 段与第 {i + 1} 段 "
                f"({a[0]:.4g},{a[1]:.4g})->({b[0]:.4g},{b[1]:.4g}) 完全重合"
                " —— 同一段走廊被画了两次"))
        else:
            seen_seg[key] = i
    # 折线合并：分量内按端点接成链，数拐弯
    import collections as _cl
    comp_adj = _cl.defaultdict(list)
    for i, (a, b) in enumerate(segments):
        r = find(i)
        ka = (round(a[0], 6), round(a[1], 6))
        kb = (round(b[0], 6), round(b[1], 6))
        comp_adj[r].append((ka, kb))
    bends_total = 0
    for r, segs_c in comp_adj.items():
        deg = _cl.Counter()
        for ka, kb in segs_c:
            deg[ka] += 1
            deg[kb] += 1
        ends_pts = [p for p, dg in deg.items() if dg == 1]
        start = ends_pts[0] if ends_pts else segs_c[0][0]
        nxt = dict(segs_c)
        for ka, kb in segs_c:
            nxt.setdefault(ka, kb)
        chain = [start]
        cur = start
        prev = None
        while True:
            cands = [q for ka, kb in segs_c for q in (ka, kb)
                     if q == cur and q != prev]
            step = next((q for q in cands if q not in chain
                         or (q == start and len(chain) > 2)), None)
            if step is None:
                break
            chain.append(step)
            prev, cur = cur, step
            if len(chain) > len(segs_c) + 1:
                break
        dirs = []
        for p1, p2 in zip(chain, chain[1:]):
            dirs.append((p2[0] - p1[0], p2[1] - p1[1]))
        dirs = [(1 if d[0] > 0 else -1 if d[0] < 0 else 0,
                 1 if d[1] > 0 else -1 if d[1] < 0 else 0) for d in dirs]
        bcnt = sum(1 for d1, d2 in zip(dirs, dirs[1:])
                   if d1[0] * d2[1] + d1[1] * d2[0] != 0
                   and (d1[0] != d2[0] or d1[1] != d2[1]))
        bends_total += bcnt
        # 同轴折返：折线里出现方向完全相反的连续段（S 形首段）
        for d1, d2 in zip(dirs, dirs[1:]):
            if d1[0] == -d2[0] and d1[1] == -d2[1]:
                report["warnings"].append(schematic_rules.format_violation(
                    "R-15",
                    f"导线折线存在同轴折返（方向反转）——可能是不必要的 "
                    f"S 形绕行，共 {len(chain) - 1} 段、{bcnt} 个拐弯"))
                break
    # 平行出线：同一引脚点出发的两条同网水平/竖直段方向相同
    par_cnt = 0
    for pt, idxs in by_pt.items():
        if len(idxs) < 2:
            continue
        for x in range(len(idxs)):
            for y in range(x + 1, len(idxs)):
                i2, j2 = idxs[x], idxs[y]
                if find(i2) != find(j2):
                    continue
                a1, b1 = segments[i2]
                a2, b2 = segments[j2]
                # 两个段都从 pt 出发、方向向量同向（含 0 长度跳过）
                for (p1, q1), (p2, q2) in (((a1, b1), (a2, b2)),):
                    d1 = (1 if q1[0] > p1[0] else -1 if q1[0] < p1[0] else 0,
                          1 if q1[1] > p1[1] else -1 if q1[1] < p1[1] else 0)
                    d2 = (1 if q2[0] > p2[0] else -1 if q2[0] < p2[0] else 0,
                          1 if q2[1] > p2[1] else -1 if q2[1] < p2[1] else 0)
                    if d1 == d2 and (d1[0] or d1[1])                             and min(abs(q1[0] - p1[0]) + abs(q1[1] - p1[1]),
                                    abs(q2[0] - p2[0]) + abs(q2[1] - p2[1])) > _GEOM_EPS:
                        # 段不能是首尾相接的同一条折线（端点互为对方终点）
                        if q1 == p2 or q2 == p1:
                            continue
                        # 共线重叠（一条包含另一条）= 同网共享走廊 ——
                        # 最长路径先画 + 短连接 bind_only 后仍会以
                        # "长段包含短段"的形态出现（R20 输出行实测），
                        # 不是两条平行车道
                        collinear = (abs(p1[1] - q1[1]) < 1e-9
                                     and abs(p2[1] - q2[1]) < 1e-9)                             or (abs(p1[0] - q1[0]) < 1e-9
                                and abs(p2[0] - q2[0]) < 1e-9)
                        if collinear:
                            continue
                        par_cnt += 1
                        report["problems"].append(
                            schematic_rules.format_violation(
                                "R-14",
                                f"同一节点 ({pt[0]:.4g},{pt[1]:.4g}) 引出两条"
                                f"平行同向线段：({p1[0]:.4g},{p1[1]:.4g})->"
                                f"({q1[0]:.4g},{q1[1]:.4g}) 与 "
                                f"({p2[0]:.4g},{p2[1]:.4g})->"
                                f"({q2[0]:.4g},{q2[1]:.4g})"
                                " —— 同一分流关系不应画两条平行线"))
    # 绕行系数：曼哈顿下界 = Σ 每分量端点对的最短曼哈顿距离（近似取
    # 分量引脚点的最小生成树长度下界）；分量实际长度 = Σ 段长
    total_len = sum(abs(a[0] - b[0]) + abs(a[1] - b[1]) for a, b in segments)
    lb_len = 0.0
    for r, segs_c in comp_adj.items():
        pts_c = sorted({p for ka, kb in segs_c for p in (ka, kb)})
        if len(pts_c) < 2:
            continue
        # Prim 最小生成树（曼哈顿），O(k^2) —— 分量都很小
        rest = pts_c[1:]
        cur_set = [pts_c[0]]
        while rest:
            best = min(((abs(p[0] - q[0]) + abs(p[1] - q[1]), q)
                        for p in cur_set for q in rest))
            lb_len += best[0]
            cur_set.append(best[1])
            rest.remove(best[1])
    report["metrics"] = {
        "total_wire_length": round(total_len, 4),
        "detour_ratio": round(total_len / lb_len, 4) if lb_len > 1e-9 else 1.0,
        "bends": bends_total,
        "duplicate_segments": dup,
        "parallel_exits": par_cnt,
    }

    # 7) 紧凑度指标（2026-09-30）：元件分散程度 —— 与"零几何问题"互补，
    #    验收必须同时回答元件是否更靠近、主电路是否减少不必要空白。
    #    主电路 = 非 annot 实例（VAR/MSUB/模型包含/仿真控制器/注释件除外，
    #    含 GND：接地支路是主电路的一部分）；全图 = 全部实例。
    #    bbox 按实例 origin 统计（前后对比同口径）。
    _c_annot = set(_AUTO_ANNOT_MASTERS) | {"INCLUDE"}
    main_xy, full_xy = [], []
    for inst in list(design.instances):
        try:
            o = inst.origin
            x, y = float(o.x), float(o.y)
        except Exception:  # noqa: BLE001 — 读不到 origin 的实例跳过
            continue
        full_xy.append((x, y))
        m = _master_short(_inst_master(inst)).upper()
        if m in _c_annot or "INCLUDE" in m:
            continue
        main_xy.append((x, y))

    def _bbox_of(pts):
        if not pts:
            return None
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        w, h = max(xs) - min(xs), max(ys) - min(ys)
        return {"w": round(w, 4), "h": round(h, 4),
                "area": round(w * h, 4),
                "x": [round(min(xs), 4), round(max(xs), 4)],
                "y": [round(min(ys), 4), round(max(ys), 4)]}

    seg_lens = [abs(a[0] - b[0]) + abs(a[1] - b[1]) for a, b in segments]
    # 接地支路连接长度：每个 GND 引脚上直连段的曼哈顿长度之和
    #（GND 引脚通常是一根短线；共享地的汇入水平段计入该段自身）
    gnd_branch_len = 0.0
    for pt, idxs in pin_pts.items():
        if not any(e[1].upper().endswith(("GROUND", "GND")) for e in idxs):
            continue
        for i in range(len(segments)):
            a, b = segments[i]
            if (round(a[0], 6), round(a[1], 6)) == pt or \
                    (round(b[0], 6), round(b[1], 6)) == pt:
                gnd_branch_len += abs(a[0] - b[0]) + abs(a[1] - b[1])
    report["metrics"].update({
        "main_bbox": _bbox_of(main_xy),
        "full_bbox": _bbox_of(full_xy),
        "longest_segment": round(max(seg_lens), 4) if seg_lens else 0.0,
        "long_segment_count": sum(1 for L in seg_lens if L > 8.0),
        "gnd_branch_length": round(gnd_branch_len, 4),
    })
    return report


def connect_impl(design, inst_a, pin_a, inst_b, pin_b):
    """手工路径的引脚连线：正交寻径 + 逐段画线 + 显式绑定网络。

    与 build_schematic 的 _wire_connection 同一套规则：端点不共轴自动加
    90° 拐点；找不到不穿元件、不与已有导线交叉/重叠的正交路径就报错，
    绝不退化为斜线。已有导线从设计里现读（追加布线也避让）。
    """
    pa = _find_pin_on(inst_a, pin_a)
    pb = _find_pin_on(inst_b, pin_b)
    x1, y1 = _xy_point(pa.snap_point)
    x2, y2 = _xy_point(pb.snap_point)
    boxes = _symbol_boxes(design)
    pin_boxes = []
    for pt in ((x1, y1), (x2, y2)):
        pin_boxes.extend(_box_owning_pins(pt, boxes))
    pin_boxes = list(dict.fromkeys(pin_boxes))
    _net_ab = _net_label(getattr(pa, "net", None))
    _tap = []
    if _net_ab:
        for _i3 in list(design.instances):
            for _p3 in list(getattr(_i3, "inst_pins", []) or []):
                if _net_label(getattr(_p3, "net", None)) == _net_ab:
                    _s3 = getattr(_p3, "snap_point", None)
                    if _s3 is not None:
                        _xy3 = _xy_point(_s3)
                        _tap.append((_xy3[0], _xy3[1]))
    pts = _route_around((x1, y1), (x2, y2), boxes,
                        _design_wire_routes(design), pin_boxes=pin_boxes,
                        tap_pins=_tap)
    for a, b in zip(pts, pts[1:]):
        if abs(a[0] - b[0]) > 1e-8 and abs(a[1] - b[1]) > 1e-8:
            raise RuntimeError(schematic_rules.format_violation(
                "R-01", f"走线包含斜段: {a} -> {b}"))
        if a != b:
            design.add_wire([a, b])
    _bind_pins(design, pa, pb)
    return pts


def wire_impl(design, points):
    """手工路径的画线：逐段验证正交 + 避障，不合格直接报错。

    手工折点是明确意图，不做静默改道：出现斜段、穿符号或与已有导线
    交叉/重叠时抛错（原设计未动），要自动寻径请用 connect()。
    """
    pts = [(float(p[0]), float(p[1])) for p in points]
    if len(pts) < 2:
        raise RuntimeError("wire 至少需要两个点")
    boxes = _symbol_boxes(design)
    routes = _design_wire_routes(design)
    ends = {pts[0], pts[-1]}
    for a, b in zip(pts, pts[1:]):
        if abs(a[0] - b[0]) > 1e-8 and abs(a[1] - b[1]) > 1e-8:
            raise RuntimeError(schematic_rules.format_violation(
                "R-01",
                f"wire 折点含斜段: ({a[0]:.4g},{a[1]:.4g})->({b[0]:.4g},{b[1]:.4g})。"
                "导线必须严格沿 X 或 Y；要自动正交连线请用 connect()"))
    for a, b in zip(pts, pts[1:]):
        if a == b:
            continue
        if any(_segment_hits_box(a, b, _e[1]) for _e in boxes):
            raise RuntimeError(schematic_rules.format_violation(
                "R-02",
                f"wire 段 ({a[0]:.4g},{a[1]:.4g})->({b[0]:.4g},{b[1]:.4g}) "
                "穿过元件符号内部"))
        for old_route in routes:
            old = old_route[0] if isinstance(old_route, tuple) else old_route
            old_ends = {old[0], old[-1]}
            if any(_segment_hits_route(a, b, c, d, ends, old_ends)
                   for c, d in zip(old, old[1:])):
                raise RuntimeError(schematic_rules.format_stage_violation(
                    schematic_rules.STAGE_WRITE,
                    f"wire 段 ({a[0]:.4g},{a[1]:.4g})->"
                    f"({b[0]:.4g},{b[1]:.4g}) 与已有导线交叉或重叠"))
    for a, b in zip(pts, pts[1:]):
        if a != b:
            design.add_wire([a, b])
    return pts


def save_impl(design):
    """保存前先跑导线几何硬门禁，再 save_design()。

    斜线、穿符号、异网交叉在落盘**前**拦截 —— 磁盘上的原设计不受影响；
    失败时改用 connect()（自动正交寻径）或 build_schematic 重建。
    """
    geo = _geometry_report(design)
    if geo["problems"]:
        raise RuntimeError(schematic_rules.format_stage_violation(
            schematic_rules.STAGE_VERIFY,
            "保存前导线几何检查未通过（未保存，原设计不受影响）：\n- "
            + "\n- ".join(geo["problems"])
            + "\n修复方式：删掉违规导线（shape.delete_object()），"
              "引脚连线改用 connect() —— 它自动走正交并避障。"))
    for w in geo["warnings"]:
        print("[geometry] 疑点:", w)
    for u in geo["unverified"]:
        print("[geometry] 未验证:", u)
    try:
        design.save_design()
    except Exception as e:  # noqa: BLE001
        msg = str(e)
        if "read-only" in msg.lower() or "read only" in msg.lower():
            raise RuntimeError(
                "保存失败：这个设计是只读打开的，本次所有改动都不会写入磁盘。\n"
                "请用 d = odesign(lib, cell, write=True) 重新打开后再改并 save(d)。"
            ) from e
        raise
    return "saved"


def _layout_scale_issue(design, connections, limit: float = 200.0) -> str:
    """检查导线跨度是否远大于元件符号，避免全图缩放后符号不可见。"""
    by_name = {_inst_name(inst): inst for inst in list(design.instances)}
    sizes = []
    for inst in by_name.values():
        try:
            box = inst.bbox
            sizes.append(max(float(box.upper_right.x - box.lower_left.x),
                             float(box.upper_right.y - box.lower_left.y)))
        except Exception:  # noqa: BLE001
            continue
    sizes = sorted(s for s in sizes if s > 0)
    if not sizes:
        return ""
    symbol_size = sizes[len(sizes) // 2]
    for conn in connections:
        try:
            a, b = conn["a"], conn["b"]
            pa = _find_pin_on(by_name[str(a[0])], a[1])
            pb = _find_pin_on(by_name[str(b[0])], b[1])
            x1, y1 = _xy_point(pa.snap_point)
            x2, y2 = _xy_point(pb.snap_point)
            distance = math.hypot(x2 - x1, y2 - y1)
        except Exception:  # noqa: BLE001
            continue  # 无效连接由 _wire_connection 给出更准确的错误
        if distance > limit * symbol_size:
            return (f"{a} 到 {b} 的导线长 {distance:.3g}，而元件符号典型尺寸仅 "
                    f"{symbol_size:.3g}（比例 {distance / symbol_size:.0f}:1）。"
                    "整图缩放后元件会不可见；请把元件坐标间距缩小，"
                    "例如 ADS 标准符号宽约 1 时用 3~8 的间距。")
    return ""


def _constant_form_name(param):
    name = str(getattr(param, "form_name", "") or "")
    forms = getattr(getattr(param, "definition", None), "formset", None)
    lookup = getattr(forms, "find_form_by_name", None)
    form = lookup(name) if callable(lookup) else None
    check = getattr(form, "is_constant_form", None)
    return name if callable(check) and check(form) else ""


def _netlist_parameter_specs(by_name: dict, instances: list) -> list:
    """Translate verified enum forms to their real netlist values for the gate."""
    result = []
    for spec in instances:
        copy = dict(spec, params=dict(spec.get("params") or {}))
        inst = by_name.get(str(spec.get("name")))
        for param in list(getattr(inst, "parameters", []) or []):
            name = str(getattr(param, "name", ""))
            if name not in copy["params"]:
                continue
            definition = getattr(param, "definition", None)
            if getattr(definition, "is_netlistable", True) is False:
                copy["params"].pop(name)
            elif _constant_form_name(param):
                copy["params"][name] = str(param.netlist_value)
        result.append(copy)
    return result


def _verify_params(by_name: dict, instances: list) -> list:
    """对照构建清单核对落盘后的实例参数，返回不一致列表。"""
    bad = []
    for spec in instances:
        inst = by_name.get(str(spec.get("name")))
        if inst is None:
            continue
        have = {}
        try:
            for p in list(inst.parameters):
                have[str(getattr(p, "name", ""))] = _constant_form_name(p) or str(getattr(p, "value", ""))
        except Exception:  # noqa: BLE001
            continue
        for k, v in (spec.get("params") or {}).items():
            got = have.get(str(k))
            if got is None or _unquote(got) != _unquote(str(v)):
                bad.append({"instance": spec.get("name"), "param": str(k),
                            "requested": str(v), "on_disk": got})
    return bad


def _verify_var_values(by_name: dict, var_spec: dict | None) -> list:
    """核对 build_schematic 新增的 VAR 方程确实保存到磁盘。"""
    if not var_spec:
        return []
    name = str(var_spec.get("name") or "VAR1")
    inst = by_name.get(name)
    if inst is None:
        return []  # 实例缺失由 build_schematic 的 missing 检查报告
    try:
        have = _dump_vars(inst)
    except Exception as e:  # noqa: BLE001
        return [{"instance": name, "param": "<VAR>", "requested": "可读取",
                 "on_disk": f"{type(e).__name__}: {e}"}]
    bad = []
    for key, value in (var_spec.get("values") or {}).items():
        got = have.get(str(key))
        if got != str(value):
            bad.append({"instance": name, "param": str(key),
                        "requested": str(value), "on_disk": got})
    return bad


def _check_connection_list(by_name: dict, connections) -> list:
    """核对落盘后的连通性：同一连接的两个引脚必须在同一个网络上。"""
    results = []
    for conn in (connections or []):
        a = conn.get("a") if isinstance(conn, dict) else None
        b = conn.get("b") if isinstance(conn, dict) else None
        entry = {"a": a, "b": b}
        try:
            ia = by_name.get(str(a[0])) if isinstance(a, (list, tuple)) else None
            ib = by_name.get(str(b[0])) if isinstance(b, (list, tuple)) else None
            if ia is None or ib is None:
                missing = a[0] if ia is None else b[0]
                raise KeyError(f"设计里找不到实例 {missing!r}")
            na = _net_label(getattr(_find_pin_on(ia, a[1]), "net", None))
            nb = _net_label(getattr(_find_pin_on(ib, b[1]), "net", None))
            if na and nb and na == nb:
                entry.update({"status": "ok", "net": na})
            elif not na and not nb:
                entry.update({"status": "failed",
                              "reason": "两个引脚都没有网络（连线没有生效）"})
            else:
                entry.update({"status": "failed",
                              "reason": f"引脚不在同一网络（{na or '无'} vs {nb or '无'}）"})
        except KeyError as e:
            entry.update({"status": "failed", "reason": str(e)})
        except Exception as e:  # noqa: BLE001
            entry.update({"status": "failed", "reason": f"{type(e).__name__}: {e}"})
        results.append(entry)
    return results


# ---------------------------------------------------------------------------
# 信号流自动布局（build_schematic layout="auto"）
# ---------------------------------------------------------------------------

_AUTO_GND_MASTERS = {"GROUND", "GND"}
_AUTO_PORT_MASTERS = {"TERM", "TERMG"}
_AUTO_ANNOT_MASTERS = {
    "VAR", "MSUB", "S_PARAM", "SWEEP_PLAN", "SWEEPPLAN", "OUTPUT_PLAN",
    "OPTIM", "GOAL", "PARAMETER_SWEEP", "EQN", "MEAS_EQN", "NOTE", "TEXT",
    "NODESET", "DA_", "STIM",
}
# 无引脚、不参与信号连接的模型包含/选项件（如 Infineon_Include_RF，
# CB_FM_Amp 实测 2026-09-29）——按 master 名包含 INCLUDE 识别为注释件
_AUTO_INCLUDE_RE = re.compile(r"INCLUDE", re.IGNORECASE)
#: ADS 技术名称（库/cell/view）：字母开头，字母数字下划线，≤64 字符
_TECH_NAME_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}\Z")
# angle=0 时标准符号的引脚偏移（实测：MLIN/R/Term 两端引脚在 origin 和
# origin+(1,0)；MTEE 第 3 脚（分支）在 origin+(0.5,-0.5)；TermG 单脚在
# origin 上、符号体在 origin 右侧（bbox 0~0.875），所以输入口要放 180°）
_AUTO_PIN_OFFS = {
    "MTEE": {"1": (0.0, 0.0), "2": (1.0, 0.0), "3": (0.5, -0.5)},
    "MCROS": {"1": (0.0, 0.0), "2": (1.0, 0.0), "3": (0.5, -0.5), "4": (0.5, 0.5)},
    "TERMG": {"1": (0.0, 0.0)},
    # 耦合线（实测 2026-09-29）：直通边 1→4 在 y=0，耦合边 2→3 在 y=-0.5；
    # 2/3 为离轴引脚，自动按分支脚处理
    "CLIN": {"1": (0.0, 0.0), "2": (0.0, -0.5),
             "3": (1.0, -0.5), "4": (1.0, 0.0)},
    # BFR106（Infineon RF BJT，CB_FM_Amp 实测 2026-09-29）：1=c(0.5,0.5)
    # 2=b(0,0) 3=e(0.5,-0.5)，三脚全在符号 bbox 边缘(体 0.5x1.0)，网表
    # 顺序 c b e 与实测一致。注意:ads_rflib 的 C/R/L/V_DC 在 angle=0 时
    # 全部 pin2=(1,0) 水平(实机 bbox 复核,CB_FM_Amp_AGENT 建档) ——
    # 不要从已有设计反推偏移:原设计的 angle 属性若读不到会显示成 0,
    # 旋转过的实例会被误认成 angle=0 几何(2026-09-29 实测踩过)。
    "BFR106": {"1": (0.5, 0.5), "2": (0.0, 0.0), "3": (0.5, -0.5)},
    # ADS 2027 native linear FET, measured in automation on 2026-10-13:
    # pin1=gate at origin, pin2=drain above, pin3=source below.
    "FET": {"1": (0.0, 0.0), "2": (0.5, 0.5), "3": (0.5, -0.5)},
}

#: 符号体真实外框（相对 origin，angle=0）。2026-10-14 实测（tools/probe_symbol_bbox.py
#: 在 ADS 2027 上逐个 add_instance 读 inst.bbox，见 output/symbol_bbox.json）。
#:
#: 为什么必须与 `_AUTO_PIN_OFFS` **分开**：引脚位置只说明"导线端点在哪"，
#: 符号体说明"哪里不能穿"。此前只有引脚档案，避障盒由引脚包围盒推算
#: （`_rough_box_public`），于是 FET 的避障盒只到 x=0.5，而**真实符号体到
#: x=0.575** —— 规划在 x=6.25 画了一根竖线（在 0.5..0.575 这条差里），
#: 规划自认为合法，保存后用真实 bbox 复核却判"穿过 DEVICE_CORE"
#: （J310_verify_20261014_wrk 实测失败）。差 0.075 就足以让"规划合法 ⇒
#: 保存后合法"这个等式不成立。
#:
#: 值格式：(left, bottom, right, top)，None 表示该侧由引脚档案推导（未实测）。
_SYMBOL_BBOX = {
    "FET": (0.0, -0.5, 0.575, 0.5),
    "R": (0.0, -0.06875, 1.0, 0.06875),
    "L": (0.0, -0.0375, 1.0, 0.0875),
    "GROUND": (0.0, -0.125, 0.25, 0.125),
    "TERMG": (0.0, -0.1875, 0.875, 0.1875),
    "S_PARAM": (0.0, -0.46875, 2.575, 0.0),
}

#: 实测符号盒之外的安全余量（单位：格）。规划期避障盒 = 实测 bbox + 该余量，
#: 保证它是真实符号体的超集。
_SYMBOL_KEEPOUT_PAD = 0.05

#: 引脚逃逸段长度：端点符号豁免**只**允许引脚处这一小段（2026-10-14）。
#: 取值依据：ADS 实测符号最小半宽（GROUND 0.125、R 半高 0.06875），
#: 0.12 足以让引脚出线离开符号体，又远小于最短符号的宽度（0.25），
#: 不会让"整段穿体"蒙混过关。
PIN_ESCAPE_LEN = 0.12

# 直流源 master（电源母线网络的判据之一；短名，大小写不敏感由 _master_short 保证）
_AUTO_DC_SRC_MASTERS = {"V_DC", "I_DC"}
# 母线距最高锚点行的距离 / 锚点引脚到首列的偏移 / 并联支路列距
#（2026-09-29 CE_FM_Amp 手工参考图实测：bus=锚点行+2.125，首列 +0.55，
#  输出并联件列距 1.0，接地支路元件上端骑在行线上、下端地符号压脚）
_RAIL_BUS_DY = 2.125
_RAIL_COL_DX = 0.55
_SHUNT_COL_STEP = 1.0

# 元件信号轴用哪两个引脚标签定义（默认 1→2）。CLIN 的 1→2 是耦合边，
# 直通边是 1→4 —— 轴认错边会把直通链判成分支，滤波器排不成一行。
_AUTO_AXIS_LABELS = {"CLIN": ("1", "4")}
_AUTO_PIN_OFFS_DEFAULT = {"1": (0.0, 0.0), "2": (1.0, 0.0)}

# 对称一分二（威尔金森 ML 类）专用排版常数 —— 只作用于对称分支，不影响
# 通用分支布局。row_h=4 的依据：上臂元件文字（上移后）/端口文字/电阻
# 文字（右下伸约 2.5 格）互不侵入，电阻文字底距下臂线仍有 >1 格；
# gap=1.4 的依据：端口文字左缘（origin-0.66）距臂元件文字 >0.6。
_SYM_ROW_H = 3.0
_SYM_GAP = 1.4

# 通用链路紧凑常数（2026-09-30 紧凑化轮）：
# * 链内相邻元件的引脚间距不再统一用 1.9 —— 基线 1.4（与对称分支
#   _SYM_GAP 同源，十轮压缩实测的文字不互压下限），再按"前件文字越过
#   出脚的伸出量 + 后件文字逆着链方向的伸出量"逐对加大；
# * 通用分支行距不再固定 5.0 —— 按上一行实际内容（符号盒/文字区/
#   骑线支路的地脚延伸）的向下深度逐行计算，MTEE 行自动保持 ~5 格，
#   纯 R/L/C 行收到 ~2.6 格。
_CHAIN_GAP_MIN = 1.4
_GAP_TEXT_MARGIN = 0.5
# 高文字块器件（MTEE/CLIN 类）邻接时的间距下限：两侧文字区之间要留出
# 标注避让通道（2026-09-30 MTEE 威尔金森案例实测，1.4 会让避让无解）
_CHAIN_GAP_TALL = 1.9
_ROW_GAP_MIN = 2.6
_ROW_GAP_MARGIN = 0.25


def _pin_text_overhang(master, angle, lbl, side):
    """元件文字区沿链方向（side=+1）或逆链方向（side=-1）越过指定引脚的
    伸出量（≥0）。用于相邻串联元件的逐对间距：间距下限 = 前件右伸出 +
    后件左伸出 + _GAP_TEXT_MARGIN。文字区模型与避让同源（_annot_text_zone）。
    """
    key = _master_short(str(master))
    zone = _annot_text_zone(key, 0.0, 0.0, 0.0, 0.0, angle)
    if zone is None:
        return 0.0
    o = _AUTO_PIN_OFFS.get(key, _AUTO_PIN_OFFS_DEFAULT)
    rx, _ry = _rot_off(*o.get(str(lbl), (0.0, 0.0)), int(angle or 0))
    return max(0.0, zone[2] - rx) if side > 0 else max(0.0, rx - zone[0])


def _master_short(master) -> str:
    """master 名归一化（`lib:MLIN` → `MLIN`）。

    2026-10-30 试过在这里加 dict 记忆化（cProfile 显示大图上被调 71 万次），
    实测是负优化：A/B 交替测量（chain13/19/31）加缓存后反而慢 1.4~1.9 倍 ——
    每次调用的实际成本低于"字典查找 + 缓存未命中时的 key 构造"。保持无状态。
    """
    return str(master).replace("/", ":").split(":")[-1].upper()


def text_wire_conflict_level(elem_angle, pt_a, pt_b):
    """文字区-导线冲突分级（单一事实来源，2026-09-30 收敛）。

    返回:
      "hard" —— 必须处理:竖直段穿任何文字、水平段穿**横放**文字
      "soft" —— 手工图常态可接受:水平段穿**竖放**元件文字
                （行线从参数文字间穿行不可避免，CE_FM_Amp R1/R2
                手工参考图即此形态）
      "none" —— 段不与文字走向相容（调用方仍需自己做 bbox 命中判断）

    本函数只做"段方向 × 元件朝向"的分级；是否命中 zone 由调用方
    先用 _segment_hits_box 判断。fuzz/harness/测试统一引用本函数，
    避免四处各写一套口径漂移。
    """
    horizontal_seg = abs(pt_a[1] - pt_b[1]) < 1e-9
    vertical_elem = (int(elem_angle or 0) % 180) == 90
    if horizontal_seg and vertical_elem:
        return "soft"
    return "hard"


def _rot_off(dx, dy, angle):
    """angle=0 的引脚偏移按实例角度旋转（ADS 逆时针，90°: (x,y)->(-y,x)）。"""
    a = int(angle or 0) % 360
    if a == 90:
        return (-dy, dx)
    if a == 180:
        return (-dx, -dy)
    if a == 270:
        return (dy, -dx)
    return (dx, dy)


def _annot_text_zone(key, x, y, ax=0.0, ay=0.0, angle=0):
    """实例文字块区域（相对 origin 的渲染实测常数，含 annot 偏移）。

    用于通用布局的标注避让：规划导线穿过谁的文字区，就把谁挪开。
    key 是 master 短名（MLIN/MTEE/TERM/TERMG/R/MSUB/VAR/S_PARAM/GROUND）。
    """
    x += ax
    y += ay
    a = int(angle or 0) % 360
    if key == "MLIN":
        if a % 180 == 90:
            # 竖放：名字行左缘 x+0.35（与横向模型 x+0.20 同源——名字
            # 行不随旋转移到更左），参数行右伸 x+2.3；旧值左缘 x+0.10
            # 把名字行也框进保守区，导致与端口文字的 0.13 格假互压
            # （P1 右缘 x+0.78 vs 区左缘 x+0.75，2026-09-29 渲染复核）
            return (x + 0.35, y - 2.30, x + 2.30, y + 0.40)
        return (x + 0.20, y - 1.25, x + 1.45, y - 0.15)
    if key == "CLIN":          # 名字 + 4 行参数全在 origin 正下方（实测 2026-09-29）
        return (x + 0.20, y - 2.30, x + 1.65, y - 0.15)
    if key == "MTEE":          # 名字 + 5 行参数全在 origin 正下方（硬坑 4）
        return (x + 0.20, y - 5.05, x + 1.45, y - 0.35)
    if key == "R":
        # 2026-09-30 scratch 实测（AI_annot_probe，bbox_annotation_only）:
        # angle 90（体向上,origin=下引脚）文字在体右侧上半 [0.15,0.42,0.93,1.0];
        # angle 270（体向下,origin=上引脚）文字贴 origin 右下 [0.15,-0.58,0.93,0]。
        # 旧模型不分支（y-2.6..+0.4）把 270 的文字区向下虚扩 2 格——RD 文字
        # 被幻影命中赶出支路 2.8 格的根因之一;90 的真实文字反而漏检。
        if a % 360 == 90:
            return (x + 0.10, y + 0.32, x + 1.02, y + 1.08)
        if a % 360 == 270:
            return (x + 0.10, y - 0.68, x + 1.02, y + 0.08)
        return (x + 0.10, y - 0.80, x + 1.20, y - 0.05)
    if key == "C":              # ads_rflib:C（横放实测 2026-09-29;竖放实测 09-30）
        if a % 360 == 90:
            return (x + 0.15, y + 0.32, x + 0.82, y + 1.08)
        if a % 360 == 270:
            return (x + 0.15, y - 0.68, x + 0.82, y + 0.08)
        return (x + 0.15, y - 0.85, x + 0.90, y - 0.15)
    if key == "L":              # ads_rflib:L（2026-09-30 scratch 实测;旧模型缺失
        # —— LOUT/LC 文字从不参与避让与互斥检查,输出支路 RD×LOUT 互压漏检）
        if a % 360 == 90:
            return (x + 0.07, y + 0.13, x + 0.73, y + 1.08)
        if a % 360 == 270:
            return (x + 0.07, y - 0.87, x + 0.73, y + 0.08)
        return (x + 0.15, y - 0.95, x + 0.90, y - 0.05)
    if key == "TERMG":
        # 实测（TG180/TG0 scratch）:angle 180 体在引脚左侧,文字默认引脚左下
        # [-0.67,-1.06,+0.11,-0.27];angle 0 体在右,文字右下 [0.21,-1.06,0.99,-0.27]。
        # 旧模型 180 框在引脚右侧 —— CE_FM_Amp_AGENT PORT1 文字被幻影命中
        # 连推两次 -1.2、悬到符号左 2.4 格的根因。
        if a == 180:
            return (x - 0.75, y - 1.12, x + 0.20, y - 0.20)
        return (x + 0.15, y - 1.12, x + 1.05, y - 0.20)
    if key == "TERM":
        if a == 180:   # 射频脚在 origin、地脚在 +x：文字偏右下（实测）
            return (x + 0.15, y - 1.10, x + 0.80, y - 0.20)
        return (x + 0.15, y - 1.12, x + 1.05, y - 0.20)   # 实测 T0 [0.21,-1.06,0.99,-0.27]
    if key == "BFR106":         # 晶体管名字+型号在 origin 下方（实测 CE_FM_Amp Q1
        # [0.21,-0.96,0.79,-0.58];仅横放建档,旋转件保守沿用,渲染复核兜底）
        return (x + 0.16, y - 1.00, x + 0.84, y - 0.58)
    if key == "V_DC":           # 实测 VCC [0.21,-0.84,0.83,-0.26]
        return (x + 0.15, y - 0.90, x + 0.90, y - 0.20)
    if key == "MSUB":
        return (x + 0.20, y - 2.65, x + 1.80, y + 0.55)
    if key == "VAR":
        # 渲染实测（2026-09-29，met harness 旧模型同源）：变量名文字
        # 在 [x+0.60, x+1.65]，值行向下生长；旧值左伸 x-0.05 会与
        # 输入行元件的竖放文字假互压（ML1 vs VAR1 0.5 格假重叠）。
        # 区高按行数收：1~8 行约 0.62 格/行 + 0.6 余量（8 行 5.6 封顶
        # 3.6 与旧模型一致），避免 1 变量的 VAR 定格在高位时深伸进
        # 信号区（ML1 vs VAR1 y 向 0.2 假重叠实测）
        return (x + 0.60, y - min(3.60, 0.62 * 8 + 0.60), x + 1.65, y + 0.10)
    if key == "S_PARAM":
        return (x - 0.05, y - 1.00, x + 2.70, y + 0.50)
    # GROUND 无标注文字（CE_FM_Amp 手工设计实机 dump：G1..G8 的
    # bbox_annotation_only 全为空）—— 旧模型 [x-0.15,y-0.4,..] 覆盖了
    # 引脚进入带，每根地线的进脚段都被判"穿字"、避让器乱挪不存在的
    # 文字（fuzz 种子1 实测 G1 文字被挪到主线上）。返回 None。
    return None


def _fallback_chain(rf, adj):
    """没有端口或端口间不通时：取全图最长简单链当主干，保证布局总能给出。"""
    best = []
    for start in rf:
        stack = [(start, (start,))]
        while stack:
            cur, path = stack.pop()
            if len(path) > len(best):
                best = list(path)
            for nxt in sorted(adj[cur], reverse=True):
                if nxt not in path:
                    stack.append((nxt, path + (nxt,)))
    return best


def _localize_shared_grounds(instances, connections):
    """Give each grounded pin a local symbol; ADS GROUND is global net 0.

    Only used by automatic layout. A shared drawing symbol otherwise forces
    distant return branches to connect with a wire across the entire circuit.
    """
    specs = {str(s["name"]): s for s in instances}
    names = set(specs)
    result = list(instances)
    conns = []
    targets = {}
    for conn in connections:
        c = dict(conn)
        for side, other in (("a", "b"), ("b", "a")):
            endpoint, mate = c.get(side), c.get(other)
            if not (isinstance(endpoint, (list, tuple)) and len(endpoint) >= 2
                    and isinstance(mate, (list, tuple)) and len(mate) >= 2):
                continue
            name = str(endpoint[0])
            spec = specs.get(name)
            if spec is None or _master_short(spec["master"]) not in _AUTO_GND_MASTERS:
                continue
            mate_spec = specs.get(str(mate[0]))
            if mate_spec is None or _master_short(mate_spec["master"]) in _AUTO_GND_MASTERS:
                continue
            by_pin = targets.setdefault(name, {})
            key = (str(mate[0]), str(mate[1]))
            if key not in by_pin:
                local = name
                if by_pin:
                    index = len(by_pin) + 1
                    local = f"{name}_local{index}"
                    while local in names:
                        index += 1
                        local = f"{name}_local{index}"
                    names.add(local)
                    result.append({k: v for k, v in dict(spec, name=local).items()
                                   if k not in ("x", "y", "angle", "mirror", "annot")})
                by_pin[key] = local
            c[side] = [by_pin[key], endpoint[1]]
        conns.append(c)
    return result, conns


def auto_layout_positions(instances, connections, var_spec=None, diag=None):
    """按信号流算坐标：主干链一行、分支向下成行、跨链件竖放在行间。

    输入是 build_schematic 的 instances/connections 清单（坐标可缺省），
    返回 {实例名: {"x":…, "y":…}}（含 VAR 实例名）。只算坐标，不改
    angle/mirror/params/连接 —— 网表与手工摆放完全一致。

    规则（功分器/放大链/滤波器这类 RF 链路图都收敛）：
    * 对称一分二优先：识别出 输入链→真 T 结→两条支链→双输出（威尔金森
      ML 类，导线直接搭 T）时，两支链镜像放主干行上下 ±row_h，隔离电阻
      竖放在两臂出脚同列正中 —— 关于主干行轴对称的经典画法；摆不下落回
      通用规则。分叉元件与上臂桥接元件的标注自动挪开避免线穿字；
    * 主干 = 端口(Term)间最短路径，放 y=0 行、从左到右（输入口朝右出线）；
    * 其余端口路径去掉已放前缀后作分支，挂在锚点引脚正下方一行
      （行距按 _ROW_GAP_MIN=2.6 起、逐行取 max(2.6, 上行实际深度+0.25)，
      不再用固定的 5 格；旧注释里的"行距 5"是 2026-09 前的废弃规则），
      仍从左到右；
    * 不在任何端口路径上的元件（隔离电阻这类跨链件）竖放在上下两行正中，
      对齐上方引入引脚的列，两端由曼哈顿走线补直角；
    * GROUND 紧靠所接地脚，端口外侧稍作横向错位，避免地线沿符号边缘下行；
    * VAR/MSUB 排图左上、仿真控制器排左下，行高按文本行数算，避开信号区。
    相邻引脚间导线长 2：参数文本比符号宽（约 2.2~2.6），间距再小文本会
    压到下一个符号；行内 origin 间距 ≥3，文本互不重叠。
    """
    gap = _CHAIN_GAP_MIN   # 链内相邻引脚间距基线；place_chain 按前后件文字
    #                        伸出量逐对加大（_pin_text_overhang），简单
    #                        R/L/C 互连不再被统一 1.9 拉远

    def _note(code, detail):
        """记录一次布局层降级（2026-11-05）。

        布局算法有 5 个"摆不下就悄悄退回更差方案"的出口（主干回退、
        对称一分二回退、行碰撞重试到上限、标注避让扫不到位、未知器件
        无文字区）。改造前它们只 print 到 stderr 或干脆不说，用户在
        图面上看到"图很乱"却拿不到任何可执行的解释。这里把它们收集成
        结构化条目，由 build_schematic 写进 layout_report 回给调用方
        （模型与用户都能看到"自动布局退化了、退在哪一步"）。

        diag 为 None 时是零成本空操作；不改坐标、不改返回值语义。
        """
        if diag is None:
            return
        try:
            bucket = diag.setdefault("degradations", [])
            entry = {"code": str(code), "detail": str(detail)}
            # 同一个出口可能每轮/每件都触发（标注避让 4 轮 × 每个元件），
            # 去重后才是"退化了哪几类"，不是一串重复行。
            if entry not in bucket:
                bucket.append(entry)
        except Exception:  # noqa: BLE001 — 诊断通道绝不拖垮布局
            pass

    specs = {str(s["name"]): s for s in instances}

    # 2026-10-30 备注：这里的 kind/offs/_multi_pin 与下方 _rough_box 都试过按
    # 实例名（或 (n,x,y,angle)）做 dict 记忆化，实测在大图上是负优化（A/B 交替
    # 测量 chain13/19/31 慢 1.4~1.9 倍）——这些闭包单次成本低于缓存查找本身。
    # 真正的规模问题在算法复杂度（≥50 级时 0.4~1.9 s），不在常数项。
    def kind(n):
        m = _master_short(specs[n]["master"])
        if m in _AUTO_GND_MASTERS:
            return "gnd"
        if m in _AUTO_ANNOT_MASTERS or _AUTO_INCLUDE_RE.search(m):
            return "annot"
        return "rf"

    rf = [n for n in specs if kind(n) == "rf"]
    rf_set = set(rf)

    placed = {}
    assigned = set()   # 已摆放的 rf（提前绑定：对称分支的闭包要先于主路径用到）
    row_of = {}

    # 端口朝向规范化（仅当调用方没给 angle）：主干首端口=in、链尾端口=out。
    # 必须在摆放**前**定下来 —— Term 的射频脚偏移 (1,0) 随角度旋转，先摆后改
    # 角度会让引脚坐标与导线端点错位。Term：输入 0 / 输出 180；TermG 相反
    # （实测其符号体在 origin 右侧、单脚在 origin 上，输入口要放 180 让
    # 符号体甩在电路外侧，否则第一段导线必然压符号）。
    resolved_angle = {}

    def _angle_of(n):
        if n in resolved_angle:
            return resolved_angle[n]
        if n in placed and placed[n].get("angle") is not None:
            return placed[n]["angle"]   # 对称分支的桥接件竖放角度（写在 placed）
        if n in specs:
            return specs[n].get("angle")
        return None   # var_spec 兜底创建的 VAR 等不在 specs 里

    def _normalize_port_angle(n, role):
        if specs[n].get("angle") is not None:
            return
        m = _master_short(specs[n]["master"])
        if m == "TERMG":
            resolved_angle[n] = 180 if role == "in" else 0
        elif m == "TERM":
            resolved_angle[n] = 0 if role == "in" else 180

    def offs(n):
        return _AUTO_PIN_OFFS.get(_master_short(specs[n]["master"]),
                                  _AUTO_PIN_OFFS_DEFAULT)

    def pin_abs(n, label):
        r = _rot_off(*offs(n).get(str(label), (0.0, 0.0)), _angle_of(n))
        return (placed[n]["x"] + r[0], placed[n]["y"] + r[1])

    # 分支脚：偏离元件通轴（1→2 引脚方向）的引脚，如 MTEE 的第 3 脚。
    # 注意按旋转后的几何算 —— 竖放 MLIN 的两个引脚都在轴上，不是分支脚。
    drop_pins = {}
    for n in rf:
        o = offs(n)
        la, lb = _AUTO_AXIS_LABELS.get(
            _master_short(specs[n]["master"]), ("1", "2"))
        p1 = o.get(la, (0.0, 0.0))
        p2 = o.get(lb, (1.0, 0.0))
        ax = _rot_off(p2[0] - p1[0], p2[1] - p1[1], _angle_of(n))
        labels = set()
        # 轴向量斜向的多端件（BFR106:1=c(0.5,0.5) 2=b(0,0) 3=e(0.5,-0.5)）
        # 没有"通轴"——三脚都是信号脚,共基/共射的主路径可能经任一脚,
        # 全部当 drop 会把主路径拦腰截断（CB_FM_Amp 主干被挤成输出链,
        # 2026-09-29 实测）。只有轴水平/竖直的多端件（MTEE 类）才有分支脚。
        if len(o) >= 3 and _master_short(specs[n]["master"]) \
                not in _AUTO_PIN_OFFS:
            # 未知多端器件（三端管类，引脚档案不在 _AUTO_PIN_OFFS）：
            # 默认两脚偏移会把第 3+ 脚判成"分支脚"，主信号路径在管子处
            # 被拦腰截断、链路散成两截互不相认的行（document1.pdf 大跨度
            # 折返形态的成因之一）。按 BFR106 同款处理：全部引脚可作
            # 信号通路；分支/桥接误识别由真 T 结判定与桥接守卫兜底。
            # （不用 _multi_pin —— 它在下方才定义，先引用会 UnboundLocalError）
            drop_pins[n] = set()
            continue
        if abs(ax[0]) > 1e-9 and abs(ax[1]) > 1e-9:
            drop_pins[n] = labels
            continue
        for l, (dx, dy) in o.items():
            rx, ry = _rot_off(dx, dy, _angle_of(n))
            if abs(ax[0] * ry - ax[1] * rx) > 1e-9:
                labels.add(l)
        drop_pins[n] = labels

    # 邻接：adj_side 只含"水平引脚"边（信号通路的内部边）；竖直引脚（MTEE
    # 分支脚这类，旋转后 dy≠0）只允许作分支/桥接的引入边。没有这条规则，
    # 隔离电阻（两端都是分支脚）会被误认成某条端口路径的一段，把真正的
    # λ/4 支线挤成桥接件（Wilkinson_5G9 实测踩过）。
    adj_side = {n: set() for n in rf}
    gnd_mates = {}  # rf 实例名 -> 连接的 GROUND 集合（挂靠判定用）
    adj_all = {n: set() for n in rf}
    gnd_partners = {}   # gnd 实例名 -> [(rf 实例名, rf 引脚标签)]
    pin_of = {}
    edge_drop = {}  # frozenset({a,b}) -> 是否分支脚引入边
    partner = {}    # gnd/annot 也记一下第一个连接对象
    # 引脚节点：被一条连线直接相连的两个引脚属同一节点（同一 (实例,引脚)
    # 出多条连线同理）。节点大小 >=3 即三分叉结 —— 没有 MTEE、用导线直接
    # 搭 T 的拓扑（Wilkinson_1G7_ML）靠它识别分支，见下方分支判定。
    node_parent = {}

    def _node_find(key):
        while node_parent.get(key, key) != key:
            node_parent[key] = node_parent.get(node_parent[key], node_parent[key])
            key = node_parent[key]
        return key

    def _node_union(a, b):
        ra, rb = _node_find(a), _node_find(b)
        if ra != rb:
            node_parent[rb] = ra

    for conn in connections or []:
        a, b = conn.get("a"), conn.get("b")
        if not (isinstance(a, (list, tuple)) and isinstance(b, (list, tuple))):
            continue
        na, nb = str(a[0]), str(b[0])
        if na not in specs or nb not in specs or na == nb:
            continue
        partner.setdefault(na, (nb, str(b[1]), str(a[1])))
        partner.setdefault(nb, (na, str(a[1]), str(b[1])))
        # 两端点都先注册（代表自身也是节点成员，缺了会把 3 分叉数成 2）
        node_parent.setdefault((na, str(a[1])), (na, str(a[1])))
        node_parent.setdefault((nb, str(b[1])), (nb, str(b[1])))
        _node_union((na, str(a[1])), (nb, str(b[1])))
        if na not in rf_set or nb not in rf_set:
            # 接地对端单独记档:分支挂靠要判"单件支路的对端是不是地"
            #（adj_all 只收 rf-rf 边,查不到地）;gnd_partners 记下每个
            # 地符号的全部 rf 伙伴 —— 共享地的就近成组挂点要用
            if na in rf_set and kind(nb) == "gnd":
                gnd_mates.setdefault(na, set()).add(nb)
                gnd_partners.setdefault(nb, []).append((na, str(a[1])))
            elif nb in rf_set and kind(na) == "gnd":
                gnd_mates.setdefault(nb, set()).add(na)
                gnd_partners.setdefault(na, []).append((nb, str(b[1])))
            continue
        la, lb = str(a[1]), str(b[1])
        adj_all[na].add(nb)
        adj_all[nb].add(na)
        pin_of.setdefault((na, nb), la)
        pin_of.setdefault((nb, na), lb)
        if la in drop_pins.get(na, ()) or lb in drop_pins.get(nb, ()):
            edge_drop[frozenset((na, nb))] = True
        else:
            adj_side[na].add(nb)
            adj_side[nb].add(na)

    node_size = {}
    for key in node_parent:
        root = _node_find(key)
        node_size[root] = node_size.get(root, 0) + 1

    def _junction(n, label):
        """(实例, 引脚) 所在节点是否 >=3 分叉（真 T 结）。"""
        return node_size.get(_node_find((n, str(label))), 1) >= 3

    def _multi_pin(n):
        return len(offs(n)) >= 3

    def _axis_angle(n, entry, exit_, want_dir):
        """选 angle∈{0,90,180,270} 使 entry→exit 轴旋转后指向 want_dir(±1,0)。

        仅对两脚串联件调用;pin1 恒在 origin 时 entry 偏移为 0,轴=exit 偏移。
        R/C 默认轴 (0,-1)（竖放），水平链上须转 90°——此前不转，输出链引脚
        坐标错位是贴边绕行的根因之一（2026-09-29 基线实测）。"""
        if entry is None or exit_ is None:
            return 0
        o = offs(n)
        ax0 = (o[str(exit_)][0] - o[str(entry)][0],
               o[str(exit_)][1] - o[str(entry)][1])
        for ang in (0, 90, 180, 270):
            rx, ry = _rot_off(*ax0, ang)
            if abs(ry) < 1e-9 and rx * want_dir > 1e-9:
                return ang
        return 0

    def _shunt_angle(n, free_lbl, want_dy):
        """骑线件自由脚朝向 want_dy(±1)。

        自由脚不在 origin:转自由脚偏移到 (0,want)。
        自由脚在 origin(ads_rflib:R/C 的 pin1):转**另一脚**到反侧
        (0,-want) —— 体沿 want 方向延伸、自由脚留在近端。从 origin 脚
        本身算旋转恒为 0°,桥接/竖堆件会整体横放（fig4 R1 实测踩过）。"""
        o = offs(n)
        other = next((l for l in o if str(l) != str(free_lbl)), None)
        if other is None:
            return 0
        fx, fy = o.get(str(free_lbl), (0.0, 0.0))
        if abs(fx) < 1e-9 and abs(fy) < 1e-9:
            ox, oy = o[str(other)]
            for ang in (0, 90, 180, 270):
                rx, ry = _rot_off(ox, oy, ang)
                if abs(rx) < 1e-9 and ry * -want_dy > 1e-9:
                    return ang
            return 0
        for ang in (0, 90, 180, 270):
            rx, ry = _rot_off(fx, fy, ang)
            if abs(rx) < 1e-9 and ry * want_dy > 1e-9:
                return ang
        return 0

    def _stack_angle(n, entry, exit_):
        """竖堆串联件:angle 使 entry→exit 轴旋转后指向 +y(向上堆)。"""
        if entry is None or exit_ is None:
            return 0
        o = offs(n)
        ax0 = (o[str(exit_)][0] - o[str(entry)][0],
               o[str(exit_)][1] - o[str(entry)][1])
        for ang in (0, 90, 180, 270):
            rx, ry = _rot_off(*ax0, ang)
            if abs(rx) < 1e-9 and ry > 1e-9:
                return ang
        return 0

    def place_chain(chain, row_y, anchor, gap_x=None, direction=1,
                    shunt_up=None):
        """链沿 row_y 行排布(direction=1 向右 / -1 向左)。

        anchor=None 时 chain[0] 是源头，origin 直接放 cur_x；否则 chain[0]
        的引入引脚对齐 anchor 的引脚 x。链内每件按"链脚 label 集合"分类:
        两个不同链脚=串联件（angle 自动转到水平轴，链向 direction）；
        单一链脚=骑线 shunt 件（pin1 落在行线上，自由脚朝下/上由支路定）；
        三端及以上元件不自动转角度，按 entry/exit 偏移落位。
        返回链尾引脚沿排布方向侧的下一个 cur_x。"""
        g = gap if gap_x is None else float(gap_x)
        cur_x = float(pin_abs(anchor, pin_of.get((anchor, chain[0]), "1"))[0]) \
            if anchor is not None else 0.0
        if anchor is not None and direction < 0:
            # 向左排:链首件让出锚点脚左侧的连线走廊(水平线长 g);
            # 向右排保持 entry 引脚对齐锚点(竖直引入线)的旧语义
            cur_x += direction * g
        cur_row_y = row_y
        prev = None   # (实例名, 出脚 label, 出脚 x, 出脚是否竖直) —— 逐对间距用
        for i, n in enumerate(chain):
            nxt = chain[i + 1] if i + 1 < len(chain) else None
            entry = pin_of.get((n, chain[i - 1])) if i else \
                (pin_of.get((n, anchor)) if anchor is not None else None)
            exit_ = pin_of.get((n, nxt)) if nxt else None
            link_lbls = {str(l) for l in (entry, exit_) if l is not None}
            chain_set = set(chain) | {anchor}
            # 自由脚=非链脚且所在节点非分叉结（≥3 分叉的是分叉脚,如威尔金森
            # 输入链尾 ML1 的出脚,必须保持横放,转角会竖起整条输入链）
            free_lbls = [str(l) for l in offs(n)
                         if str(l) not in link_lbls and not _junction(n, l)] \
                if not _multi_pin(n) else []
            if specs[n].get("angle") is None and n not in resolved_angle:
                if len(link_lbls) == 2 and not _multi_pin(n):
                    resolved_angle[n] = _axis_angle(n, entry, exit_, direction)
                elif free_lbls:
                    # 骑线 shunt:自由脚朝向 —— 调用方指定(行挂锚点上方时
                    # 朝上,免得地脚插回主排)优先;否则默认朝下,自由脚
                    # 对端 rf 已放在上方则朝上
                    want = shunt_up if shunt_up is not None else -1
                    if shunt_up is None:
                        for m in adj_all[n]:
                            if m not in chain_set and m in placed \
                                    and kind(m) == "rf" and pin_abs(
                                        m, pin_of.get((m, n), "1"))[1] > row_y + 1e-6:
                                want = 1
                                break
                    resolved_angle[n] = _shunt_angle(n, free_lbls[0], want)
            eo = _rot_off(*offs(n).get(str(entry), (0.0, 0.0)), _angle_of(n)) \
                if entry else (0.0, 0.0)
            xo = _rot_off(*offs(n).get(str(exit_), (0.0, 0.0)), _angle_of(n)) \
                if exit_ else eo
            if i and prev is not None:
                # 逐对间距（2026-09-30 紧凑化）：基线 g 之上，按"前件文字
                # 区越过其出脚、沿链方向伸出的距离 + 余量"加大（纯几何
                # 口径，按 zone 绝对边界算 —— 出脚向后/向前出线都能正确
                # 处理）。简单 R/L/C 互连取基线 1.4，参数文字长的器件
                # （MTEE/CLIN）自动让出实际占用 —— 不再用统一 1.9 把所有
                # 元件拉远。只算前件（over_prev）：本件文字对再下一件的
                # 让位由 prev 携带的 zone 在下一轮体现；若把本件 over_me
                # 计进自己的入口推进，链尾端口的射频脚会被推离前件出脚
                # 列、破坏"脚对脚"对齐不变量（显式角度案例实测）。
                # 高文字块通道（MTEE 6 行类，zone 高 >2.4 会占满行间
                # 竖直空间）：与前件任一方是高块时，间距下限
                # 提到 1.9 —— 两侧文字区之间必须留出标注避让通道，
                # 否则 7.5 步避让全候选被堵（MTEE 威尔金森 MTEE2 实测：
                # gap 1.4 时 ML2 文字与 MTEE2 文字交叠 0.25、避让无解）。
                # CLIN 4 行（zone 高 2.15）在 1.4 下无避让死锁，不提。
                p_exit_x, p_zone, p_vert, p_n_prev = prev
                if p_zone is not None:
                    over_prev = max(0.0, p_zone[2] - p_exit_x) \
                        if direction > 0 else max(0.0, p_exit_x - p_zone[0])
                    # 只认横放高块：竖放件（竖放 MLIN zone 高 2.7）的
                    # 文字在自身 origin 右侧铺开、不占入口通道，其对
                    # 后件的让位由 over_prev（x 向伸出）覆盖
                    _p_tall = (p_zone[3] - p_zone[1]) > 2.4                         and int(_angle_of(p_n_prev) or 0) % 180 == 0
                else:
                    over_prev = 0.0
                    _p_tall = False
                _my_zone0 = _annot_text_zone(
                    _master_short(specs[n]["master"]), 0.0, 0.0,
                    0.0, 0.0, _angle_of(n))
                _me_tall = _my_zone0 is not None \
                    and (_my_zone0[3] - _my_zone0[1]) > 2.4 \
                    and int(_angle_of(n) or 0) % 180 == 0
                g_pair = max(g, over_prev + _GAP_TEXT_MARGIN,
                             _CHAIN_GAP_TALL if (_p_tall or _me_tall) else 0.0)
                cur_x = p_exit_x + direction * g_pair \
                    + (direction * 1.0 if p_vert else 0.0)
            if _multi_pin(n):
                # 三端件：入口脚对齐 cur_x 与行线；出口脚高度即后续行线
                # （CE 放大器：输入行齐基极、输出行齐集电极，入口侧不再
                # 有 0.5 格落差要绕；共基放大器输入行齐发射极同理。
                # pin1/pin2 共线的多端件（MTEE/CLIN）两行等高，行为不变）
                placed[n] = {"x": cur_x - eo[0], "y": cur_row_y - eo[1]}
                cur_row_y = placed[n]["y"] + xo[1]
            elif len(link_lbls) == 2:
                # 串联：entry 脚对齐 cur_x，exit（出线）脚对齐行线
                placed[n] = {"x": cur_x - eo[0], "y": cur_row_y - xo[1]}
            else:
                # 骑线 shunt:引入引脚落在行线上(CIN.1 骑 PORT1-LIN 线;
                # 链尾 Term 的射频脚对齐前件出脚列 —— 显式角度时 origin
                # 随脚平移,对齐的是脚不是 origin)
                placed[n] = {"x": cur_x - eo[0], "y": cur_row_y - eo[1]}
                xo = eo
            vertical = abs(xo[1]) > 1e-9 or abs(eo[1]) > 1e-9
            _pz = _annot_text_zone(_master_short(specs[n]["master"]),
                                   placed[n]["x"], placed[n]["y"],
                                   0.0, 0.0, _angle_of(n))
            prev = (placed[n]["x"] + xo[0], _pz, vertical, n)
        if prev is not None:
            # 返回值与旧语义一致:链尾出脚沿排布方向的下一可用列
            _px, _pz, _pv, _pn = prev
            return _px + direction * g + (direction * 1.0 if _pv else 0.0)
        return cur_x

    # 1) 主干：端口间"水平引脚边"图上的最短路径（并列时端口名序小的优先）
    ports = sorted(n for n in rf if _master_short(specs[n]["master"]) in _AUTO_PORT_MASTERS)
    cand = []
    for i in range(len(ports)):
        for j in range(i + 1, len(ports)):
            stack = [(ports[i], (ports[i],))]
            while stack:
                cur, path = stack.pop()
                if cur == ports[j]:
                    cand.append((len(path), tuple(sorted((ports[i], ports[j]))),
                                 list(path)))
                    continue
                for nx in sorted(adj_side[cur], reverse=True):
                    if nx not in path:
                        stack.append((nx, path + (nx,)))
    cand.sort(key=lambda c: (c[0], c[1], c[2]))
    if cand:
        main = cand[0][2]
    else:
        main = _fallback_chain(rf, adj_side if any(adj_side.values()) else adj_all)
        # 布局层降级必须可见（2026-11-05）：过去这里静默换成"全图最长链"，
        # 用户只看到主干不是输入→输出，却没有任何字段说明"为什么"。
        _note("main_fallback",
              ("这张图里没有端口符号(MOUT/MTERM/TERMG)，主干按全图最长链排；"
               "如需输入→输出从左到右，请至少放一个输入端口和一个输出端口"
               if not ports else
               f"找到 {len(ports)} 个端口（{', '.join(ports[:6])}）但它们之间没有"
               f"引脚路径连通，主干改用全图最长链；信号流向可能与预期不一致，"
               f"请检查端口是否接错或缺失"))

    def _match_sym_split():
        """识别 输入链→真 T 结→k 条支链(k≥2)→k 路输出 的对称分裂。

        全部支链必须从分叉元件的**同一个引脚节点**出发（导线直接搭 T 的
        拓扑，Wilkinson_5G9_ML/1G7 类）；MTEE 分支脚不在 adj_side 路径上，
        天然不会进来。返回布局计划或 None。
        """
        if __import__("os").environ.get("SYM_MATCH_DEBUG"):
            print(f"[cand] main={main} 候选 {len(cand)} 条: "
                  f"{[(len(c[2]), c[2]) for c in cand]}")
        for c in cand[1:]:
            p2 = c[2]
            if p2[0] != main[0] or p2[-1] == main[-1]:
                continue
            k = 0
            while k < min(len(main), len(p2)) - 1 and main[k] == p2[k]:
                k += 1
            if k < 1:
                continue
            s = main[k - 1]
            lbl = pin_of.get((s, main[k]))
            if lbl is None or not _junction(s, lbl):
                continue
            prefix = main[:k]
            # 同一前缀的全部端口路径 = 全部支链（main 的后缀算第一条）。
            # 按路径长度升序认领、元素不重叠才算新臂 —— 经由隔离电阻的
            # 长绕行路径与已认领臂共享元件，必须跳过，否则臂会互相交叠。
            arms = [main[k:]]
            taken = set(arms[0])
            for c2 in sorted(cand, key=lambda c: len(c[2])):
                q = c2[2]
                if q[:k] != prefix:
                    continue
                suf = list(q[k:])
                if not suf or any(e in taken for e in suf):
                    continue
                arms.append(suf)
                taken.update(suf)
            if len(arms) < 2 or len(arms) > 5:
                if __import__("os").environ.get("SYM_MATCH_DEBUG"):
                    print(f"[match] 拒绝 {len(arms)} 臂 (前缀 {prefix})")
                continue
            if __import__("os").environ.get("SYM_MATCH_DEBUG"):
                print(f"[match] 命中 k={len(arms)} 前缀={prefix} 臂={arms}")
            return {"prefix": prefix, "split": s, "arms": arms}
        return None

    def _sym_rows(k):
        """k 条支链的行分配（关于主干行对称）：k=2 → ±D；k=3 → 0,±D
        （一条直通主干行）；k=4 → +D,+2D,-D,-2D（两两成对，让 (0,1)(2,3)
        式的桥都落在相邻行）；k=5 → 0,+D,+2D,-D,-2D。更多的臂收益与
        可读性都变差，交回通用布局。"""
        d = _SYM_ROW_H
        if k == 2:
            return [d, -d]
        if k == 3:
            return [0.0, d, -d]
        if k == 4:
            return [d, 2 * d, -d, -2 * d]
        # k=5（含直通臂）存在顺序依赖的未解缺陷（A2 落 -7.5、全部叠 x=0，
        # 测试文件内稳定复现、单进程独立跑不可复现，2026-09-29 记录待查）
        # —— 查明前 k=5 交回通用布局（功能正确，图面次之）。
        raise RuntimeError(f"{k} 路分支暂不做对称布局（k=5 待查）")

    def _place_sym_split(plan):
        """对称一分 k：输入链放主干行，k 条支链按 _sym_rows 镜像铺开，
        隔离电阻竖放在所跨两臂出脚同列正中 —— 关于主干行轴对称的经典
        画法。摆不下（桥接引脚不同列、跨行桥等）就抛错，由调用方落回
        通用布局。"""
        arms = plan["arms"]
        rows = _sym_rows(len(arms))
        used = set(plan["prefix"]) | {n for a in arms for n in a}
        bridges = []
        while True:
            found = False
            for n in [n for n in rf if n not in used]:
                nbrs = adj_all[n] & used
                if len(nbrs) >= 2 and adj_all[n] <= used and all(
                        any(nbr in a for a in arms) for nbr in nbrs):
                    bridges.append(n)
                    used.add(n)
                    found = True
                    break
            if not found:
                break
        # 前端 shunt 支路收编（2026-09-29 用户规则：优先把对称部分对称，
        # 前端不对称的支路像图四挂在输入端）。剩余 rf 必须全是"挂在已用
        # 节点上的死胡同支路"（无端口、单锚点、单元件）才收编；锚点还须
        # 在输入链（prefix）上且不在分叉出脚列 —— 出脚列向下是臂下拉线，
        # 支路骑线。任一不满足就回通用布局。多元件竖直链的竖放文字互压
        # 没有实测常数，同样不收。
        front_arms = []
        remaining = set(rf) - used
        if remaining:
            seen = set()
            for n0 in sorted(remaining):
                if n0 in seen:
                    continue
                block, stack = set(), [n0]
                while stack:
                    c = stack.pop()
                    if c in block:
                        continue
                    block.add(c)
                    stack.extend(m for m in adj_all[c]
                                 if m in remaining and m not in block)
                seen |= block
                anchors = {(n, m, str(pin_of.get((n, m), "1")),
                            str(pin_of.get((m, n), "1")))
                           for n in block for m in adj_all[n] if m in used}
                if (len(block) != 1 or len(anchors) != 1
                        or any(_master_short(specs[n]["master"])
                               in _AUTO_PORT_MASTERS for n in block)):
                    raise RuntimeError(
                        "对称布局盖不全（剩余件不是单元件单锚点支路）")
                n, m, lbl_n, lbl_m = next(iter(anchors))
                if m in plan["prefix"]:
                    up = False
                else:
                    arm_idx = next((i for i, a in enumerate(arms)
                                    if m in a), None)
                    if arm_idx is None:
                        raise RuntimeError(
                            "对称布局盖不全（支路锚点不在输入链或臂上）")
                    # 上臂支路向上挂、下臂向下挂 —— 都朝臂外侧延伸，
                    # 不侵入行间信号区（2026-09-29 用户图：臂出脚的
                    # Cout 上挂/下挂 + 倒置地）。
                    up = rows[arm_idx] > 0
                front_arms.append((n, m, lbl_n, lbl_m, up))
        for n in plan["prefix"]:
            assigned.add(n)
            row_of[n] = 0
        _normalize_port_angle(plan["prefix"][0], "in")
        place_chain(plan["prefix"], 0.0, None, _SYM_GAP)
        for arm, r in zip(arms, rows):
            for n in arm:
                assigned.add(n)
                row_of[n] = 0
            _normalize_port_angle(arm[-1], "out")
            place_chain(arm, r, plan["split"], _SYM_GAP)
        arm_of = {n: i for i, a in enumerate(arms) for n in a}
        for br in bridges:
            na = sorted(m for m in adj_all[br]
                        if m in used and arm_of.get(m) is not None)[0]
            nb = sorted(m for m in adj_all[br]
                        if m in used and arm_of.get(m) != arm_of[na])[0]
            ra, rb = rows[arm_of[na]], rows[arm_of[nb]]
            r_hi, r_lo = max(ra, rb), min(ra, rb)
            # 跨行桥：竖线会视觉短路夹在中间的臂 —— 交回通用布局
            if any(r_lo < r < r_hi for r in rows):
                raise RuntimeError("桥跨中间臂")
            # 电阻文字块高约 2.6 格、骑在符号中心上方 —— 两臂行距扣掉
            # 文字带后余量不足（<3.5 格）就放不下，交回通用布局
            if abs(ra - rb) < 3.5:
                raise RuntimeError("行距放不下竖放桥接件（含文字带）")
            xa = pin_abs(na, pin_of.get((na, br), "1"))[0]
            xb = pin_abs(nb, pin_of.get((nb, br), "1"))[0]
            if abs(xa - xb) > 1e-6:
                raise RuntimeError("两臂桥接引脚不同列")
            # 竖放角度按实测引脚偏移算：使"连上臂的脚"旋转后朝上、另一脚
            # 朝下（R/C 实测默认竖放 (0,-1)，与旧横放假设的 90/270 不同）。
            # 角度错了连线器会绕行出矩形框（2026-09-29 实机渲染实测）。
            # origin 让两脚关于两臂行中点对称。
            lbl_up = str(pin_of.get((br, na), "1"))
            lbl_lo = str(pin_of.get((br, nb), "1"))
            ang = _shunt_angle(br, lbl_lo, -1)
            ry_up = _rot_off(*offs(br).get(lbl_up, (0.0, 0.0)), ang)[1]
            ry_lo = _rot_off(*offs(br).get(lbl_lo, (0.0, 0.0)), ang)[1]
            br_y = (ra + rb) / 2.0 - (ry_up + ry_lo) / 2.0
            placed[br] = {"x": xa, "y": br_y, "angle": ang}
            placed[br]["annot"] = (0.0, 1.0)
            placed[br]["_annot_pinned"] = True   # 对称分支刻意位:免回收
            assigned.add(br)
            row_of[br] = 0
            # 标注避让：处于较高行的桥接元件文字挂在符号下方，桥接竖线
            # 向下必穿字 —— 移到符号上方（v6 MTEE 同款）；较低行竖线向上
            # 离开文字，不用动。
            if kind(na) == "rf":
                placed[na]["annot"] = (-0.6, 1.4)
                placed[na]["_annot_pinned"] = True
        # 前端/臂上支路：挂锚点引脚延伸方向竖放（图四画法，C=Cin 类
        # 输入去耦与臂出脚 Cout）。下挂锚点列与分叉出脚列同列时正下方
        # 是臂下拉线，骑线 —— 拒收回通用。
        if front_arms:
            split_lbl = str(pin_of.get((plan["split"], arms[0][0]), "2"))
            split_x = pin_abs(plan["split"], split_lbl)[0]
            for n, m, lbl_n, lbl_m, up in front_arms:
                axy = pin_abs(m, lbl_m)
                if not up and abs(axy[0] - split_x) < 1e-9:
                    raise RuntimeError("对称布局盖不全（支路锚点在分叉出脚列）")
                # 竖放角度按实测引脚偏移算：地脚（非锚点脚）旋转后必须朝
                # 挂放方向延伸（下挂向下/上挂向上），否则地符号会骑在
                # 符号体上（R/C 实测默认竖放，硬编码 90/270 已不适用）。
                free_lbl = next(str(l) for l in offs(n)
                                if str(l) != str(lbl_n))
                ang = _shunt_angle(n, free_lbl, 1.0 if up else -1.0)
                ao = _rot_off(*offs(n).get(str(lbl_n), (0.0, 0.0)), ang)
                sgn = 1.0 if up else -1.0
                placed[n] = {"x": round(axy[0] - ao[0], 4),
                             "y": round(axy[1] - ao[1] + sgn * 1.0, 4),
                             "angle": ang}
                assigned.add(n)
                row_of[n] = 0
        # 分叉元件：向下的分叉竖线从出脚正下走，必穿它脚下的参数文字
        # （实测横向符号文字最右到 origin+1.4，越过出脚 0.4）——
        # 左移让出出脚列。2026-09-29 planner 路径复核：竖放文字区
        # [x+0.1, x+2.3] 无论左右移都躲不开（左压端口文字、右撞隔离
        # 电阻走廊+其竖线、上移压上臂文字）——保守文字区模型下该
        # 形态无纯净位。维持 -0.75（渲染验收通过的形态：竖线擦的是
        # 文字区右缘的空白带，实际字形不与线相交，ml_sym_final.png
        # 视觉验收记录在案）；几何门禁按"竖放文字×竖线"已知形态
        # 处理，不静默。
        s = plan["split"]
        lbl = str(pin_of.get((s, arms[0][0]), "2"))
        if kind(s) == "rf" and offs(s).get(lbl, (0.0, 0.0)) == (1.0, 0.0) \
                and not _angle_of(s):
            # -0.85:P1 文字右缘 0.78 与竖放文字区左缘 x+0.1+annot 需
            # 分离(0.03 互压实测),-0.85 → 左缘 0.65,净距 0.13
            placed[s]["annot"] = (-0.85, 0.0)
            placed[s]["_annot_pinned"] = True

    sym_plan = _match_sym_split() if main and cand else None
    sym_rows_used = []
    if sym_plan:
        try:
            _place_sym_split(sym_plan)
            sym_rows_used = _sym_rows(len(sym_plan["arms"]))
        except Exception as _sym_err:  # noqa: BLE001 — 识别了但摆不下就落回通用布局
            _n_arms = len(sym_plan.get("arms") or [])
            placed.clear()
            resolved_angle.clear()
            assigned.clear()
            row_of.clear()
            sym_plan = None
            # 降级必须可见：识别出对称一分二却摆不下，整段计算作废后
            # 改用通用布局，图面与"对称经典画法"完全不同 —— 用户需要
            # 知道这是退化而不是算法没识别出来（2026-11-05）。
            _note("sym_split_fallback",
                  f"识别出 {_n_arms} 路对称一分二但摆不下"
                  f"（{type(_sym_err).__name__}: {_sym_err}），已退回通用信号流布局")

    if not sym_plan:
        assigned = set(main)
        row_of = {n: 0 for n in main}

        if main:
            _normalize_port_angle(main[0], "in")
            if main[-1] != main[0]:
                _normalize_port_angle(main[-1], "out")

        place_chain(main, 0.0, None)

        # 2) 分支：每个未分配端口，在"水平边"连通块里找已放锚点（经分支脚引入），
        #    锚点引脚正下方一行放整条支链
        branch_no = {}
        branch_tails = {}   # 行号 -> 该行支链元素（跨链件列对齐时整体平移用）

        def side_path_in(drop_node, p, prev):
            """BFS 树里 drop_node -> p 的路径（drop_node 在前）。"""
            tail = []
            node = drop_node
            while node is not None:
                tail.append(node)
                node = prev[node]
            return tail

        def _extend_tail(tail, anchor):
            """从 tail[-1] 沿未放邻居单向延伸成完整支链（度≤2 的链）。

            只取最短路径会把 CB-R2-R1 这类偏置链拆成单件逐个下挂，一行一个
            （CB_FM_Amp 基线实测的散乱来源）；沿"水平边"延伸到链尾。
            出口脚换网络即断（偏置链尾的上拉 R1.2→N__14、馈电 LC.2→N__14:
            这些对端由竖堆挂靠/独立支路处理,不该串进同一条链）。"""
            tail = list(tail)
            while True:
                cur = tail[-1]
                in_lbl = pin_of.get(
                    (cur, tail[-2] if len(tail) > 1 else anchor))
                nxts = [m for m in sorted(adj_side[cur])
                        if m not in assigned and m not in tail]
                if len(nxts) != 1:
                    break
                out_lbl = pin_of.get((cur, nxts[0]))
                if in_lbl is not None and out_lbl is not None and                         _node_find((cur, str(in_lbl))) !=                         _node_find((cur, str(out_lbl))):
                    break
                tail.append(nxts[0])
            return tail

        def _link_lbls(n, prev_n, next_n):
            lbls = set()
            for m in (prev_n, next_n):
                if m is not None:
                    lbls.add(str(pin_of.get((n, m), "1")))
            return lbls

        def _rough_box(n):
            """已放件的保守占位矩形（布局阶段近似，含引脚伸出与 pad）。
            竖放件窄高、横放件扁宽、多端件按符号圈;用于支路挂靠的净空判定。

            2026-10-30 试过按 (n, x, y, angle) 记忆化（cProfile 显示被调 17.7
            万次），实测负优化：key 里含浮点坐标，命中率低而构造/哈希开销固定，
            A/B 交替测量在大图上慢 1.4~1.9 倍。保持无状态纯计算。
            """
            p = placed[n]
            x, y = p["x"], p["y"]
            if kind(n) == "gnd":
                # 实测(CB_FM_Amp_AGENT bbox 建档):x±0.125、270°体在 y[-0.25,0]
                a = int(_angle_of(n) or 0) % 360
                if a == 90:
                    return (x - 0.15, y - 0.05, x + 0.15, y + 0.3)
                return (x - 0.15, y - 0.3, x + 0.15, y + 0.05)
            if _multi_pin(n):
                return (x - 0.5, y - 0.65, x + 0.7, y + 0.65)
            o = offs(n)
            la, lb = _AUTO_AXIS_LABELS.get(
                _master_short(specs[n]["master"]), ("1", "2"))
            ax = _rot_off(o.get(lb, (1.0, 0.0))[0] - o.get(la, (0.0, 0.0))[0],
                          o.get(lb, (1.0, 0.0))[1] - o.get(la, (0.0, 0.0))[1],
                          _angle_of(n))
            if abs(ax[1]) > abs(ax[0]):      # 竖放
                lo, hi = min(y, y + ax[1]), max(y, y + ax[1])
                return (x - 0.35, lo - 0.15, x + 0.35, hi + 0.15)
            lo, hi = min(x, x + ax[0]), max(x, x + ax[0])
            return (lo - 0.15, y - 0.45, hi + 0.15, y + 0.45)

        def _box_hit(n, box):
            b = _rough_box(n)
            return not (b[2] < box[0] or box[2] < b[0]
                        or b[3] < box[1] or box[3] < b[1])

        # 动态行距（2026-09-30 紧凑化）：通用分支行的 y 不再是 -5.0×行号，
        # 而是按上一行实际内容向下的最大深度逐行累计 —— MTEE 参数 6 行
        # （文字下探 5.05）的下一行自动保持 ~5.3，纯 R/L/C 行收到 ~2.6。
        _row_y_cache = {0: 0.0}

        def _row_depth(r):
            """行 r 上已放内容相对行线的向下最大深度（含文字区与
            骑线支路的地脚延伸；地符号此时尚未落位，按引脚最低点 +0.8
            预留）。"""
            ry = _row_y_cache[r]
            depth = 0.0
            for e, p in placed.items():
                if row_of.get(e) != r:
                    continue
                b = _rough_box(e)
                depth = max(depth, ry - b[1])
                zn = _annot_text_zone(
                    _master_short(specs[e]["master"]) if e in specs else "VAR",
                    p["x"], p["y"], *(p.get("annot") or (0.0, 0.0)),
                    _angle_of(e))
                if zn is not None:
                    depth = max(depth, ry - zn[1])
                if gnd_mates.get(e):
                    p_low = min(p["y"] + _rot_off(dx, dy, _angle_of(e))[1]
                                for dx, dy in offs(e).values())
                    depth = max(depth, ry - p_low + 0.8)
            return depth

        def _row_y(r):
            r = int(r)
            got = _row_y_cache.get(r)
            if got is not None:
                return got
            y = _row_y(r - 1) - max(_ROW_GAP_MIN,
                                    _row_depth(r - 1) + _ROW_GAP_MARGIN)
            _row_y_cache[r] = y
            return y

        def _anchor_free_dir(anchor, jlbl):
            """锚点件 jlbl 脚的水平出线方向:脚偏移带 x 符号用之,否则与链
            出口脚相反（BFR106 b 脚在 origin,约定与 c 脚链向相反）。"""
            jx = _rot_off(*offs(anchor).get(str(jlbl), (0.0, 0.0)),
                          _angle_of(anchor))[0]
            if abs(jx) > 1e-9:
                return 1 if jx > 0 else -1
            for l in offs(anchor):
                if str(l) != str(jlbl):
                    ox = _rot_off(*offs(anchor)[l], _angle_of(anchor))[0]
                    if abs(ox) > 1e-9:
                        return -1 if ox > 0 else 1
            return -1

        def _dir_occupied(anchor, jxy, d):
            """锚点脚出线方向 d 上 1.5 格处是否被已放件占位(横延会撞)。"""
            probe = (jxy[0] + d * 2.5 - 0.15, jxy[1] - 0.45,
                     jxy[0] + d * 2.5 + 1.15, jxy[1] + 0.45)
            if d < 0:
                probe = (jxy[0] + d * 2.5 - 1.15, jxy[1] - 0.45,
                         jxy[0] + d * 2.5 + 0.15, jxy[1] + 0.45)
            return any(_box_hit(m, probe) for m in placed if m != anchor)

        def _place_short_branch(tail, anchor, drop_node):
            """短支路就近挂靠（2026-09-29 用户规则:偏置/去耦/负载/接地支路
            就近放置）——锚点是多端件（三端管）、支路无端口时:
              单件+对端地 → 沿锚点脚出线方向横放延伸 1.5 格（方向被占则竖放
              就近下垂列）;多件竖堆链（LC-馈电-VCC 类）→ 锚点脚旁净空列
              向上堆叠,尾件地脚朝上倒置地;骑线偏置链（CB-R2-R1,全件单链脚）
              → 沿锚点空闲水平向同轴延伸,全部 pin1 骑在锚点引脚行延长线上。"""
            jlbl = pin_of.get((anchor, drop_node), "1")
            jxy = pin_abs(anchor, jlbl)
            tail_lbls = [_link_lbls(n, tail[i - 1] if i else drop_node,
                                    tail[i + 1] if i + 1 < len(tail) else None)
                         for i, n in enumerate(tail)]
            if len(tail) == 1 \
                    and gnd_mates.get(tail[0]) \
                    and all(m == anchor for m in adj_all[tail[0]]):
                # 单件支路:rf 邻只有锚点、且带接地脚（RE/RLOAD/RD 类）——
                # 沿锚点脚出线方向横放延伸,方向被占则竖放就近下垂。
                # （2026-09-30 紧凑化：不再要求锚点是三端器件 —— 两脚元件
                # 的输出/级间节点同样是接地支路的归属地，FM_SC 的 RD 曾因
                # 锚点是普通电容而退到节点下方 5 格的整行分支。
                #  只收**两脚**元件：三端件（λ/4 偏置线 MTL1 类）的 pin3
                #  还挂着去耦链，当"单件+地"收进竖堆会把它和整条去耦链
                #  一起拖成竖排（放大器链案例实测），必须回通用分支行）
                if len(offs(tail[0])) != 2:
                    return False
                n = tail[0]
                if True:
                    entry = pin_of.get((n, anchor), "1")
                    free = next(l for l in offs(n) if str(l) != str(entry))
                    d = _anchor_free_dir(anchor, jlbl)
                    if not _dir_occupied(anchor, jxy, d):
                        resolved_angle[n] = _axis_angle(n, entry, free, d)
                        eo = _rot_off(*offs(n).get(str(entry), (0.0, 0.0)),
                                      _angle_of(n))
                        placed[n] = {"x": jxy[0] + d * 1.5 - eo[0],
                                     "y": jxy[1] - eo[1]}
                    else:
                        # 方向被链占用:竖放就近列。侧向按锚点几何选 —— 三端
                        # 器件且锚点引脚是**最上引脚**（其上无其他引脚,如
                        # BJT 的集电极 c 在顶角）时优先上挂:支路与母线同 net
                        # 走廊共享成 T 分支;下挂则会撞发射极馈线走廊
                        # （CB_FM_Amp 实测 RLOAD 下挂所有列都被 y=-1 走廊
                        # 拦死,A* 绕出 C 形）。其余（发射极这类下方引脚、
                        # 两脚元件的行线引脚）就近下垂。
                        others_above = any(
                            pin_abs(anchor, l2)[1] > jxy[1] + 0.3
                            for l2 in offs(anchor) if str(l2) != str(jlbl))
                        if _multi_pin(anchor):
                            side = 1.0 if not others_above else -1.0
                        else:
                            side = -1.0
                        resolved_angle[n] = _shunt_angle(n, free, side)
                        eo = _rot_off(*offs(n).get(str(entry), (0.0, 0.0)),
                                      _angle_of(n))
                        # 列优先 ±1.0:与走线计划的拐点列重合,支路
                        # 一拐直进、不产生与母线平行的水平尾段。
                        # 两脚锚点只给出线方向一侧的列 —— 反侧的横进段
                        # 会从锚点出脚折回、穿过锚点自己的符号体
                        if _multi_pin(anchor):
                            col_cands = [jxy[0] + 1.0, jxy[0] - 1.0,
                                         jxy[0] + 1.5, jxy[0] - 1.5,
                                         jxy[0] + 2.5, jxy[0] - 2.5,
                                         jxy[0] + 3.5]
                        else:
                            col_cands = [jxy[0] + d * w
                                         for w in (1.0, 1.5, 2.0, 2.5,
                                                   3.0, 3.5)]
                        row_y = jxy[1] + side * 2.0

                        def _col_wire_hits(c):
                            """连接线走廊(横 jxy→c 于锚脚行 + 竖 c→行)
                            穿已放件或其他引脚连接的可能 L 路径即弃。"""
                            for seg in (((jxy[0], jxy[1]), (c, jxy[1])),
                                        ((c, jxy[1]), (c, row_y - eo[1]))):
                                for m in placed:
                                    if m != anchor and _segment_hits_box(
                                            seg[0], seg[1], _rough_box(m)):
                                        return True
                                # 锚点其他引脚→已放对端的两种 L 变体
                                for m2 in adj_all[anchor]:
                                    l2 = str(pin_of.get((anchor, m2), "1"))
                                    if l2 == str(jlbl) or m2 not in placed:
                                        continue
                                    ap2 = pin_abs(anchor, l2)
                                    pp2 = pin_abs(
                                        m2, pin_of.get((m2, anchor), "1"))
                                    for wp2 in ([(pp2[0], ap2[1])],
                                                [(ap2[0], pp2[1])]):
                                        opts = [ap2] + wp2 + [pp2]
                                        if any(_segment_hits_route(
                                                seg[0], seg[1], c2, d2,
                                                {jxy, (c, row_y - eo[1])},
                                                {opts[0], opts[-1]})
                                               for c2, d2 in
                                               zip(opts, opts[1:])):
                                            return True
                            return False

                        box_y = row_y + (eo[1] if side < 0 else 0.0)
                        box = (box_y - 1.3 if side < 0 else row_y - 0.3,
                               box_y + 0.3 if side < 0 else row_y + 1.3)
                        col_x = next(
                            (c for c in col_cands
                             if not any(_box_hit(m, (c - 0.35, box[0],
                                                     c + 0.35, box[1]))
                                        for m in placed if m != anchor)
                             and not _col_wire_hits(c)),
                            jxy[0] + 1.5)
                        placed[n] = {"x": col_x - eo[0],
                                     "y": jxy[1] + side * 2.0}
                    assigned.add(n)
                    row_of[n] = row_of.get(anchor, 0)
                    return True
            if len(tail) >= 2 and all(len(s) == 1 for s in tail_lbls):
                # 骑线链水平延伸:全部 pin1 骑在同一行线上（偏置链）。
                # 行侧按走廊净空选:锚点脚上/下 2 格的带状区哪侧撞已放件
                # 少就用哪侧 —— 三端管的基极脚下方常被发射极馈线占用,
                # 硬下挂会把连接线挤成跨网交叉（CB_FM_Amp conn7 实测:
                # 下挂必穿 CDCIN→Q1.3 的 L 线,上挂则连接线纯竖直 0 拐弯）。
                d = _anchor_free_dir(anchor, jlbl)
                width = 1.0 + 1.9 * len(tail)

                def _other_wires():
                    """锚点其他引脚→已放对端的"可能 L 路径"列表。
                    变体剔除:穿过锚点自身盒内部、压锚点其他引脚点的 L
                    不可能被走线计划采纳（blocked() 会拒）,不算数。"""
                    out_w = []
                    anchor_box = _rough_box(anchor)
                    others = {l: pin_abs(anchor, l) for l in offs(anchor)
                              if str(l) != str(jlbl)}
                    for m in adj_all[anchor]:
                        lbl = str(pin_of.get((anchor, m), "1"))
                        if lbl == str(jlbl) or m not in placed:
                            continue
                        ap = pin_abs(anchor, lbl)
                        pp = pin_abs(m, pin_of.get((m, anchor), "1"))
                        for wp in ([(pp[0], ap[1])], [(ap[0], pp[1])]):
                            pts = [ap] + wp + [pp]
                            bad = False
                            for s1, s2 in zip(pts, pts[1:]):
                                if _segment_hits_box(s1, s2, anchor_box,
                                                     strict=True):
                                    bad = True
                                    break
                                for q in others.values():
                                    qx = min(s1[0], s2[0]) - 1e-9 <= q[0]                                         <= max(s1[0], s2[0]) + 1e-9
                                    qy = min(s1[1], s2[1]) - 1e-9 <= q[1]                                         <= max(s1[1], s2[1]) + 1e-9
                                    on = (abs(s1[1] - s2[1]) < 1e-9
                                          and abs(q[1] - s1[1]) < 1e-9 and qx)                                          or (abs(s1[0] - s2[0]) < 1e-9
                                             and abs(q[0] - s1[0]) < 1e-9 and qy)
                                    if on and q != ap:
                                        bad = True
                                        break
                                if bad:
                                    break
                            if not bad:
                                out_w.append(pts)
                    return out_w

                head_x = jxy[0] + d * gap

                def _side_hits(side):
                    row_y = jxy[1] + side * 2.0
                    band = (min(head_x, jxy[0]) - 0.7, row_y - 0.7,
                            max(head_x, jxy[0]) + 0.7, row_y + 0.7)
                    n = sum(1 for m in placed if m != anchor
                            and _box_hit(m, band))
                    # 连接器两种 L 变体与锚点其他引脚的可能 L 路径交叉数
                    for wp in ([(jxy[0], row_y)], [(head_x, jxy[1])]):
                        cpts = [jxy] + wp + [(head_x, row_y)]
                        for s1, s2 in zip(cpts, cpts[1:]):
                            for opts in _other_wires():
                                if any(_segment_hits_route(
                                        s1, s2, c, d2,
                                        {jxy, (head_x, row_y)},
                                        {opts[0], opts[-1]})
                                       for c, d2 in zip(opts, opts[1:])):
                                    n += 1
                    return n

                down_hits = _side_hits(-1.0)
                up_hits = _side_hits(1.0)
                side = -1.0 if down_hits <= up_hits else 1.0
                row_y2 = jxy[1] + side * 2.0
                place_chain(tail, row_y2, anchor, direction=d,
                            shunt_up=(side > 0))
                for n in tail:
                    assigned.add(n)
                    row_of[n] = row_of.get(anchor, 0)
                return True
            # 多件竖堆链（LC-VCC 馈电类）:锚点脚上方净空列向上堆叠,
            # 尾件地脚朝上倒置地;自由脚对端 rf 未放时继续收进同列
            #（R1 的上拉 VCC 这类跨网络对端,由 _free_node_lbl 节点比对把关）
            # 守卫（2026-09-30）:竖堆是"接地馈电链"形态,链上至少一件带地;
            # 无地的三端单件（λ/4 偏置线类）交回通用分支行,否则会被连
            # 同去耦链一起拖成竖排（放大器链案例 MTL1+C3 实测）
            if not any(gnd_mates.get(m) for m in tail):
                return False
            def _free_node_lbl(chain_list, cur):
                i = chain_list.index(cur)
                in_lbl = pin_of.get(
                    (cur, chain_list[i - 1] if i else anchor))
                for l in offs(cur):
                    if str(l) != str(in_lbl):
                        return (cur, str(l))
                return (cur, str(in_lbl))
            tail = list(tail)
            while True:
                cur = tail[-1]
                grew = False
                for m in sorted(adj_all[cur]):
                    if m in assigned or m in tail or kind(m) != "rf":
                        continue
                    lbl_cur = str(pin_of.get((cur, m), "1"))
                    free_node = _free_node_lbl(tail, cur)
                    if _node_find((cur, lbl_cur)) != _node_find(free_node):
                        continue
                    tail.append(m)
                    grew = True
                    break
                if not grew:
                    break
            # 列优先贴锚点脚(+2.0):竖堆首件骑在 junction 母线上,离得越近
            # 分支线越短、越不容易与母线上的串联件形成平行出线;过远的列
            # 会被走线计划判成"同节点两条平行横线"（用户规则 2 明令禁止）
            col_cands = [jxy[0] + 2.0, jxy[0] + 3.5, jxy[0] + 4.5,
                         jxy[0] - 2.0, jxy[0] - 3.5, jxy[0] - 4.5]
            top_y = jxy[1] + 2.0 * len(tail) + 2.0
            col_x = next((c for c in col_cands
                          if not any(_box_hit(m, (c - 0.35, jxy[1] + 0.7,
                                                  c + 0.35, top_y))
                                     for m in placed if m != anchor)),
                         jxy[0] + 3.5)
            y = jxy[1] + 1.0
            for i, n in enumerate(tail):
                entry = pin_of.get((n, tail[i - 1])) if i else \
                    pin_of.get((n, anchor))
                exit_ = pin_of.get((n, tail[i + 1])) if i + 1 < len(tail) \
                    else None
                lbls = {str(l) for l in (entry, exit_) if l is not None}
                if specs[n].get("angle") is None and n not in resolved_angle \
                        and not _multi_pin(n):
                    if len(lbls) == 2:
                        # 竖堆串联件:entry 在下 exit 在上(LC 馈电类)
                        resolved_angle[n] = _stack_angle(n, entry, exit_)
                    else:
                        resolved_angle[n] = _shunt_angle(
                            n, next(l for l in offs(n)
                                    if str(l) not in lbls), 1)
                eo = _rot_off(*offs(n).get(str(entry), (0.0, 0.0)),
                              _angle_of(n)) if entry else (0.0, 0.0)
                placed[n] = {"x": col_x - eo[0], "y": y - eo[1]}
                no_ = _rot_off(*offs(n).get(str(exit_), (0.0, 0.0)),
                               _angle_of(n)) if exit_ else (0.0, 1.0)
                y = placed[n]["y"] + no_[1] + 2.0
                assigned.add(n)
                row_of[n] = row_of.get(anchor, 0)
            return True

        def _free_mate_unplaced(tail, anchor):
            """链上元件的非链脚是否连着未放的 rf 元件（如偏置链尾 R1 的上拉
            VCC 还没放）——是则推迟本轮，等对端落位后自由脚朝向才判得准。"""
            chain_set = set(tail) | {anchor}
            for n in tail:
                lbls = _link_lbls(
                    n, tail[tail.index(n) - 1] if tail.index(n) else None,
                    tail[tail.index(n) + 1]
                    if tail.index(n) + 1 < len(tail) else None)
                if len(lbls) == 2:
                    continue
                for m in adj_all[n]:
                    if m not in chain_set and kind(m) == "rf" \
                            and m not in assigned:
                        # 对端是桥接件且它的其他邻居都已放 → 它自己会以
                        # 已放区为锚,不算依赖（T 型功分器的隔离电阻:
                        # 不豁免会把下支路和桥一起拖进死锁推迟）
                        others = [x for x in adj_all[m] if x != n]
                        if others and all(x in assigned for x in others):
                            continue
                        return True
            return False

        # 1.5) 电源母线 + 同节点接地支路组（2026-09-29 CE_FM_Amp 用户手工
        #      参考图规则，泛化到任意多支路电路）：
        #      * 电源母线（rail bus）：net 含直流源(V_DC/I_DC)引脚、无端口、
        #        成员>=3、非源成员都是两脚串联件且各自另一脚的网络里有已放
        #        锚点 —— 各成员在自己锚点引脚行上方竖放（近端脚 +0.75），
        #        顶端齐平接一条水平母线（最高锚点行 +2.125），源横放母线
        #        右端、负端朝外接横地。替代旧的"LC-VCC-R1 竖直堆一列"
        #        （堆叠把 R1 推到 y=6，基极馈线被迫 6.5 格长绕行的根因）。
        #      * 接地支路组（shunt group）：同一节点上的全部"单件+地"元件
        #        （去耦电容/偏置下分压电阻/发射极电阻/负载电阻类）并排
        #        挂在节点行线一侧 —— 首列锚点引脚 +0.55（远离符号体方向），
        #        列距 1.0，元件节点脚骑在行线上（行线在该点顶点化），
        #        地脚朝挂放侧延伸、地符号随脚。向下优先；下方走廊被其他
        #        网络的行线截断时改向上挂（倒置地）。替代旧的"一条支路
        #        独占一行 row_h=5"（输出并联 COUT/RD 被推到 y=-5/-10 的根因）。
        def _node_groups():
            groups = {}
            for key in node_parent:
                groups.setdefault(_node_find(key), []).append(key)
            return groups

        def _pin_bound_box(n):
            """多端器件（三端管）的引脚包围盒 ±0.15 —— _rough_box 对多端件
            外扩 ±0.5/0.65 过肥，会把紧贴晶体管边缘的支路列整片误拒
            （CE_FM_Amp 的 R2 正下挂被拒实测）。两脚件仍用 _rough_box。"""
            if not _multi_pin(n):
                return _rough_box(n)
            xs, ys = [], []
            for l, (dx, dy) in offs(n).items():
                rx, ry = _rot_off(dx, dy, _angle_of(n))
                xs.append(placed[n]["x"] + rx)
                ys.append(placed[n]["y"] + ry)
            return (min(xs) - 0.15, min(ys) - 0.15,
                    max(xs) + 0.15, max(ys) + 0.15)

        def _corridor_clear(x_c, y_lo, y_hi, root, anchor, skip=None):
            """竖直走廊 x=x_c, y in [y_lo,y_hi]：不穿任何已放件（锚点按
            引脚包围盒、其余按粗占位盒；skip=正在试摆的元件，自身落位区
            不算障碍——先放置后查走廊会自锁），且不被其他网络的行线跨越。"""
            lo, hi = min(y_lo, y_hi), max(y_lo, y_hi)
            for m in placed:
                if m == skip:
                    continue
                if m == anchor:
                    b = _pin_bound_box(m)
                    if not (b[0] - 1e-9 <= x_c <= b[2] + 1e-9):
                        continue
                else:
                    b = _rough_box(m)
                if b[0] - 1e-9 < x_c < b[2] + 1e-9 \
                        and b[1] - 1e-9 < hi and lo < b[3] + 1e-9:
                    return False
            return not _row_wire_spans(root, lo, hi, x_c, x_c + 1e-6)

        def _away_dir(anchor, jlbl):
            """锚点引脚水平出线方向：远离符号体。引脚在符号左缘 → -1、
            右缘 → +1；中间按两侧净空选（右侧优先，与读序一致）。"""
            box = _pin_bound_box(anchor)
            jxy = pin_abs(anchor, jlbl)
            if jxy[0] <= box[0] + 1e-6:
                return -1
            if jxy[0] >= box[2] - 1e-6:
                return 1
            for d in (1, -1):
                probe = (jxy[0] + d * _RAIL_COL_DX - 0.35, jxy[1] - 0.45,
                         jxy[0] + d * _RAIL_COL_DX + 0.35, jxy[1] + 0.45)
                if not any(_box_hit(m, probe) for m in placed if m != anchor):
                    return d
            return 1

        def _placed_anchor_of(root, exclude=()):
            """节点上最合适的已放锚点引脚 (inst, lbl)：优先三端器件
            （晶体管的 b/c/e 是支路的天然枢纽），否则取最左已放件。"""
            cands = [k for k in _node_groups().get(root, [])
                     if k[0] in placed and k[0] not in exclude]
            if not cands:
                return None
            multi = [k for k in cands if _multi_pin(k[0])]
            if multi:
                return multi[0]
            return min(cands, key=lambda k: pin_abs(k[0], k[1])[0])

        def _row_wire_spans(root_skips, y_lo, y_hi, x1, x2):
            """其他网络的行线是否截断走廊 x∈[x1,x2]、y∈[y_lo,y_hi]：
            同一 net 的两个已放引脚 y 一致（<0.45 视作同行）、行高落在
            走廊 y 范围内（端点 ±0.05 豁免——走廊起点常压在自己网络的
            行线上）、x 跨越走廊区间，即存在截断行线。root_skips 是豁免
            网络（支路自身的网络与远端网络：立柱落回自己的行线是目标
            形态，不是交叉）。"""
            if not isinstance(root_skips, (set, frozenset, tuple, list)):
                root_skips = {root_skips}
            lo, hi = min(x1, x2), max(x1, x2)
            y_in_lo = min(y_lo, y_hi) + 0.05
            y_in_hi = max(y_lo, y_hi) - 0.05
            by_root = {}
            for key in node_parent:
                if key[0] not in placed:
                    continue
                by_root.setdefault(_node_find(key), []).append(key)
            for root2, keys in by_root.items():
                if root2 in root_skips:
                    continue
                pts = [pin_abs(k[0], k[1]) for k in keys]
                for i in range(len(pts)):
                    for j in range(i + 1, len(pts)):
                        if abs(pts[i][1] - pts[j][1]) < 0.45:
                            ry = (pts[i][1] + pts[j][1]) / 2.0
                            if not (y_in_lo < ry < y_in_hi):
                                continue
                            a, b = sorted((pts[i][0], pts[j][0]))
                            if a < lo < b or a < hi < b or (a >= lo and b <= hi
                                                            and a < b):
                                return True
            return False

        _rail_done = set()
        for root, members in _node_groups().items():
            src_pins = [k for k in members
                        if _master_short(specs[k[0]]["master"])
                        in _AUTO_DC_SRC_MASTERS]
            # 成员 >=2（源脚 + 至少一个轨成员）即触发 —— R12：射随器
            # 电源轨常只有一颗馈电电感；旧值 >=3 使单成员轨退回竖堆
            if len(members) < 2 or len(src_pins) != 1:
                continue
            if any(_master_short(specs[k[0]]["master"]) in _AUTO_PORT_MASTERS
                   for k in members):
                continue
            src_pin = src_pins[0]
            if src_pin[0] in assigned:
                continue
            elems = []
            ok = True
            for k in members:
                n = k[0]
                if n == src_pin[0]:
                    continue
                if n in assigned:
                    ok = False
                    break
                if n not in rf_set or _multi_pin(n):
                    continue
                other = next((str(l) for l in offs(n)
                              if str(l) != str(k[1])), None)
                if other is None:
                    continue
                far_root = _node_find((n, other))
                if far_root == root:
                    continue
                anchor = _placed_anchor_of(far_root, exclude=(n,))
                if anchor is None:
                    ok = False
                    break
                elems.append((n, str(k[1]), other, anchor))
            if not ok or not elems:
                # 成员数 >=1 即触发（R12：射随器电源轨常只有一颗馈电
                # 电感——单成员时母线=源-元件直连，竖挂+源顶置仍是
                # 经典画法；旧值 >=2 使单成员轨退回竖堆且落行下方）
                continue
            # 摆放：成员竖放（锚点侧脚 +0.75、母线侧脚 +1.75），列取
            # "锚点引脚行上方走廊净空"的方向；母线齐平于最高锚点行
            # + _RAIL_BUS_DY；源横放母线右端（+极压母线、-极朝外）。
            try:
                anchors_y = [pin_abs(a[0], a[1])[1] for a in
                             (e[3] for e in elems)]
                bus_y = max(anchors_y) + _RAIL_BUS_DY
                cols = []
                for n, rail_lbl, far_lbl, anchor in elems:
                    ax, ay = pin_abs(anchor[0], anchor[1])
                    far_root = _node_find((n, far_lbl))
                    col = None
                    for d in (1, -1):
                        c = round(ax + d * _RAIL_COL_DX, 4)
                        if _corridor_clear(c, ay, bus_y,
                                           {root, far_root}, anchor[0]):
                            col = c
                            break
                    if col is None:
                        raise RuntimeError("rail col blocked")
                    resolved_angle[n] = _shunt_angle(n, far_lbl, -1)
                    fo = _rot_off(*offs(n).get(str(far_lbl), (0.0, 0.0)),
                                  _angle_of(n))
                    placed[n] = {"x": round(col - fo[0], 4),
                                 "y": round(ay + 0.75 - fo[1], 4)}
                    assigned.add(n)
                    row_of[n] = 0
                    _rail_done.add(n)
                    cols.append(col)
                # 源本体摆位占用检查 + 右移重试（R7，2026-09-30）：
                # vccx=max(cols)+1.0 是盲位 —— 源符号 1.0 宽、文字右伸
                # 1.4，压到已放件时整个 rail pass 会带着坏坐标走下去
                vccx = None
                for off in (1.0, 1.5, 2.0, 2.5, 3.0, -0.5, -1.0):
                    cand = round(max(cols) + off, 4)
                    placed[src_pin[0]] = {"x": cand, "y": round(bus_y, 4),
                                          "angle": 0}
                    bsrc = _rough_box(src_pin[0])
                    if any(_box_hit(m, bsrc) for m in placed
                           if m != src_pin[0]):
                        placed.pop(src_pin[0], None)
                        continue
                    vccx = cand
                    break
                if vccx is None:
                    raise RuntimeError("rail src blocked")
                assigned.add(src_pin[0])
                row_of[src_pin[0]] = 0
                _rail_done.add(src_pin[0])
            except Exception:  # noqa: BLE001 — 摆不出就交回旧逻辑
                for n in list(_rail_done):
                    placed.pop(n, None)
                    assigned.discard(n)
                _rail_done.clear()
        # 接地支路组：按节点归组"单件+地"的未放元件
        shunt_by_node = {}
        for n in rf:
            if n in assigned or _multi_pin(n) or not gnd_mates.get(n):
                continue
            if _master_short(specs[n]["master"]) in _AUTO_PORT_MASTERS:
                continue
            gm = next(iter(gnd_mates[n]))
            # 一个地符号被多件共享也照常收编（2026-09-30 紧凑化：旧规则
            # 整组跳过、元件落到远端分支行；现在元件就近成组，共享的
            # 地符号由步骤 4 按全部伙伴引脚的中点挂置）—— 地脚标签从
            # partner 表取：partner[gm] = (n, n 的脚, gm 的脚)
            gp = partner.get(gm)
            g_lbl0 = str(gp[1]) if gp and gp[0] == n else None
            if g_lbl0 is None:
                continue
            node_lbl = next((str(l) for l in offs(n) if str(l) != g_lbl0),
                            None)
            if node_lbl is None:
                continue
            shunt_by_node.setdefault(_node_find((n, node_lbl)), []).append(n)
        for root, shunts in sorted(shunt_by_node.items(),
                                   key=lambda kv: str(kv[1][0])):
            anchor = _placed_anchor_of(root)
            if anchor is None:
                continue
            members = _node_groups().get(root, [])
            if len(members) < 2:
                continue
            try:
                ax, ay = pin_abs(anchor[0], anchor[1])
                # 节点行线跨度：已放引脚的 x 极值（决定支路列的活动范围，
                # 外扩 0.2 容纳锚点旁的近距列；单锚点时只按远离符号体方向）
                pins_x = [pin_abs(k[0], k[1])[0] for k in members
                          if k[0] in placed]
                lo_x = min(pins_x) if len(pins_x) > 1 else None
                hi_x = max(pins_x) if len(pins_x) > 1 else None
                d = _away_dir(anchor[0], anchor[1])
                # 挂放侧：向下优先；下方走廊被其他网络的行线截断则上挂
                side = -1.0
                span_probe = ax + d * (_RAIL_COL_DX + _SHUNT_COL_STEP
                                       * (len(shunts) - 1))
                if _row_wire_spans({root}, ay - 1.9, ay - 0.1,
                                   ax, span_probe):
                    side = 1.0
                for i, n in enumerate(sorted(shunts)):
                    if n in assigned:
                        continue   # 已被第一轮支路组或步骤 2 摆放
                    gm = next(iter(gnd_mates[n]))
                    gp = partner.get(gm)
                    g_lbl = str(gp[1]) if gp and gp[0] == n else None
                    if g_lbl is None:
                        continue
                    node_lbl = next(str(l) for l in offs(n)
                                    if str(l) != g_lbl)
                    col = None
                    # 候选列两个方向都试（锚点在节点行线端点时，远离符号体
                    # 的一侧可能整个落在行线跨度外，如基极节点在最右端）
                    # 列生成:先扫行线跨度内的**空槽**(与全部已放同组
                    # 列距 >=0.72 的位置,0.05 粒度)—— 手工图 RD 落在
                    # COUT 与 LOUT 之间的窄槽;没有空槽再按步进列外扩。
                    # 竖放 R 的参数文字右伸 ~1.75 格,列距不足会让邻列
                    # 地线穿文字(fuzz 例48 实测)。
                    _grp_cols = sorted({round(placed[m2]["x"], 4)
                                        for m2 in shunts if m2 in placed
                                        and m2 != n})
                    _ms = _master_short(specs[n]["master"])
                    _step = 2.0 if _ms == "R" else _SHUNT_COL_STEP
                    _extras = [k * 0.05 for k in range(-16, 17)]

                    def _zone_abs(name, x, y):
                        return _annot_text_zone(
                            _master_short(specs[name]["master"]),
                            x, y,
                            *(placed.get(name, {}).get("annot") or (0.0, 0.0)),
                            _angle_of(name))

                    def _try_place(c):
                        """试把 n 放到列 c:占位 -> 跨度界/符号盒/文字区/走廊
                        检查,全过返回 c,否则回滚返回 None。"""
                        if lo_x is not None and not (lo_x - 0.2 <= c
                                                     <= hi_x + 0.2):
                            return None
                        resolved_angle[n] = _shunt_angle(n, g_lbl, side)
                        no = _rot_off(
                            *offs(n).get(node_lbl, (0.0, 0.0)),
                            _angle_of(n))
                        placed[n] = {"x": round(c - no[0], 4),
                                     "y": round(ay - no[1], 4)}
                        box = _rough_box(n)
                        zn = None
                        hit = False
                        for m in placed:
                            if m == n:
                                continue
                            # 锚点按引脚包围盒查（真实符号体）——完全豁免
                            # 会让支路元件叠进晶体管身体里（CB 基极组实测）
                            b_m = _pin_bound_box(m)                                 if m == anchor[0] else _rough_box(m)
                            if not (b_m[2] < box[0] or box[2] < b_m[0]
                                    or b_m[3] < box[1] or box[3] < b_m[1]):
                                hit = True
                                break
                        if not hit and lo_x is not None:
                            # 跨节点邻列的文字区互斥 —— 仅限同节点行线
                            # 跨度内的候选（fuzz 例45 S1 实测:两支路列
                            # 距 0.7 时邻列地线穿文字）。发射极这类单锚
                            # 组（lo_x=None）不查 —— 查了会把 RE1 全拒
                            # 推到通用分支行远端（CE_FM_Amp_AGENT 实测）
                            zn = _zone_abs(n, placed[n]["x"], placed[n]["y"])
                            if zn is not None:
                                _grp = set(shunts)
                                for m2 in placed:
                                    # 锚点不再豁免（2026-09-30）：支路文字
                                    # 与锚点器件（三端管）文字互压同样要
                                    # 换列 —— CE_FM_Amp_AGENT 紧凑间距下
                                    # R2 文字压 Q1 名字实测；锚点符号盒
                                    # 仍按引脚包围盒查（上方 box 检查）
                                    if m2 == n or m2 in _grp:
                                        continue
                                    zm = _zone_abs(m2, placed[m2]["x"],
                                                   placed[m2]["y"])
                                    if zm is None:
                                        continue
                                    if not (zn[2] < zm[0] or zm[2] < zn[0]
                                            or zn[3] < zm[1]
                                            or zm[3] < zn[1]):
                                        hit = True
                                        break
                        if not hit and zn is not None:
                            # 默认文字区不得包含**离行引脚**（2026-09-30）:
                            # 引脚是未来导线的端点,区里含别行引脚=文字区
                            # 被别行行线深穿（CE 实测 R2 挤进基极-发射极
                            # 行距 0.5 的窄缝,文字只能跳到行另一侧）。
                            # 同行引脚(y≈ay)豁免 —— 行线擦文字上缘是
                            # 手工图常态,由避让的深穿口径统一处理。
                            for m2 in placed:
                                if m2 == n:
                                    continue
                                for lbl2 in offs(m2):
                                    px2, py2 = pin_abs(m2, str(lbl2))
                                    if abs(py2 - ay) <= 0.3:
                                        continue
                                    if (zn[0] - 0.15 <= px2 <= zn[2] + 0.15
                                            and zn[1] - 0.15 <= py2
                                            <= zn[3] + 0.15):
                                        hit = True
                                        break
                                if hit:
                                    break
                        clear = _corridor_clear(
                            c, ay, ay + side * 2.1, {root},
                            anchor[0], skip=n)
                        if not hit and clear:
                            return c
                        placed.pop(n, None)
                        resolved_angle.pop(n, None)
                        return None

                    def _scan_slots():
                        _slot_cands = []
                        if _grp_cols and lo_x is not None:
                            c0 = round(lo_x + 0.05, 2)
                            while c0 <= hi_x - 0.05:
                                if all(abs(c0 - gc) >= 0.72
                                       for gc in _grp_cols):
                                    _slot_cands.append(round(c0, 4))
                                c0 = round(c0 + 0.05, 2)
                        for dd in (d, -d):
                            # 加密网格:支路列要落进邻符号之间的窄槽
                            # (CE 手工图 RD 落 COUT 与 LOUT 间 0.75 槽),
                            # 0.05 粒度 × 足够范围;列距仍由 _step 分档
                            for extra in _extras:
                                if _slot_cands:
                                    if len(_slot_cands) <= i:
                                        break
                                    c = _slot_cands[i]
                                else:
                                    c = round(ax + dd * (_RAIL_COL_DX
                                                         + _step * i + extra),
                                              4)
                                got = _try_place(c)
                                if got is not None:
                                    return got
                            if _slot_cands and len(_slot_cands) <= i:
                                break
                        return None

                    def _shift_segment_and_rescan():
                        """跨度让位（2026-09-30 紧凑化泛化）：同组支路放不进
                        节点行线跨度时，把跨度端点**外侧的整段同行链**（沿
                        邻接收集的串联件、其骑线支路与端口）整体向外平移
                        腾出缺口，而不是只挪一个端点元件 —— 端点元件外侧常
                        被下游元件顶住（FM_SC 输出节点 RD 被 L3 顶住、只能
                        落到远端分支行的实测根因）。平移 0.05 步进、上限
                        2.0 格，每步对被移元件做符号盒 + 文字区碰撞校验；
                        地符号此时尚未落位、随宿主在步骤 4 自动跟随。
                        平移后重扫列。返回列或 None。"""
                        nonlocal lo_x, hi_x
                        if lo_x is None:
                            return None
                        resolved_angle[n] = _shunt_angle(n, g_lbl, side)
                        anchor_row = row_of.get(anchor[0], 0)

                        def _pin_xs(m2):
                            return [pin_abs(m2, str(l))[0] for l in offs(m2)]

                        def _collect_seg(direction):
                            """跨度外侧的同行链段：从跨度端点元件沿邻接走，
                            只收"全部引脚都在界外同侧"的已放件 —— 链在
                            与上游连接处自然截断（电源轨、上游链不会被
                            拖走）。"""
                            if direction == "hi":
                                bound = hi_x
                            else:
                                bound = lo_x
                            seed, seed_key = None, None
                            for k2 in members:
                                m2 = k2[0]
                                if (m2 not in placed or m2 == n
                                        or m2 in shunts or m2 == anchor[0]):
                                    continue
                                xs = _pin_xs(m2)
                                if direction == "hi":
                                    if min(xs) < bound - 1e-6:
                                        continue
                                    key = max(xs) - bound
                                else:
                                    if max(xs) > bound + 1e-6:
                                        continue
                                    key = bound - min(xs)
                                if seed is None or key < seed_key:
                                    seed, seed_key = m2, key
                            if seed is None:
                                return []
                            seg, stack = set(), [seed]
                            while stack:
                                cur = stack.pop()
                                if cur in seg:
                                    continue
                                seg.add(cur)
                                for m2 in sorted(adj_all[cur]):
                                    if (m2 not in placed or m2 in seg
                                            or m2 == n or m2 == anchor[0]):
                                        continue
                                    if row_of.get(m2) != anchor_row:
                                        continue
                                    xs = _pin_xs(m2)
                                    if direction == "hi" and                                             min(xs) >= bound - 1e-6:
                                        stack.append(m2)
                                    elif direction == "lo" and                                             max(xs) <= bound + 1e-6:
                                        stack.append(m2)
                            return seg

                        def _seg_clear(seg):
                            """平移后的碰撞校验：被移件的符号盒、文字区不得
                            撞任何未移动件（段内相对关系不变，不互查）。"""
                            for m2 in seg:
                                bx = _rough_box(m2)
                                for m3 in placed:
                                    if m3 in seg or m3 == n:
                                        continue
                                    b3 = (_pin_bound_box(m3)
                                          if m3 == anchor[0]
                                          else _rough_box(m3))
                                    if not (b3[2] < bx[0] or bx[2] < b3[0]
                                            or b3[3] < bx[1] or bx[3] < b3[1]):
                                        return False
                                zm = _zone_abs(m2, placed[m2]["x"],
                                               placed[m2]["y"])
                                if zm is None:
                                    continue
                                for m3 in placed:
                                    if m3 in seg or m3 == n:
                                        continue
                                    z3 = _zone_abs(m3, placed[m3]["x"],
                                                   placed[m3]["y"])
                                    if z3 is None:
                                        continue
                                    if not (zm[2] < z3[0] or z3[2] < zm[0]
                                            or zm[3] < z3[1] or z3[3] < zm[1]):
                                        return False
                            return True

                        for direction in ("hi", "lo"):
                            seg = _collect_seg(direction)
                            if not seg:
                                continue
                            snap = {m2: placed[m2]["x"] for m2 in seg}
                            for k in range(1, 41):
                                dx = 0.05 * k * (1 if direction == "hi" else -1)
                                for m2 in seg:
                                    placed[m2]["x"] = round(snap[m2] + dx, 4)
                                if not _seg_clear(seg):
                                    break
                                px = [pin_abs(k2[0], str(k2[1]))[0]
                                      for k2 in members if k2[0] in placed]
                                old_lo, old_hi = lo_x, hi_x
                                lo_x, hi_x = min(px), max(px)
                                got = _scan_slots()
                                if got is not None:
                                    return got
                                lo_x, hi_x = old_lo, old_hi
                            for m2 in seg:
                                placed[m2]["x"] = snap[m2]
                        return None

                    col = _scan_slots()
                    if col is None and lo_x is not None:
                        col = _shift_segment_and_rescan()
                    if col is None:
                        continue
                    assigned.add(n)
                    row_of[n] = row_of.get(anchor[0], 0)
            except Exception:  # noqa: BLE001 — 单件失败不影响其余
                continue
        # Series return branches (source/emitter -> R/L/... -> ground) are
        # terminal chains, not bridges. Walk from the already placed anchor
        # through distinct pins and keep the whole chain in a local column.
        # The generic branch walker only extends across the same net and used
        # to strand the last component at x=0 (C-shaped return wiring).
        for anchor in sorted(assigned):
            if not _multi_pin(anchor):
                continue
            for head in sorted(adj_all[anchor]):
                if head in assigned or _multi_pin(head):
                    continue
                tail = []
                prev, cur = anchor, head
                while cur not in assigned and cur not in tail and not _multi_pin(cur):
                    if specs[cur].get("angle") is not None or len(offs(cur)) != 2:
                        break
                    entry = str(pin_of.get((cur, prev), "1"))
                    exit_ = next(l for l in offs(cur) if str(l) != entry)
                    tail.append((cur, entry, str(exit_)))
                    neighbors = adj_all[cur] - {prev}
                    if gnd_mates.get(cur):
                        if neighbors:
                            break
                        if len(tail) < 2:
                            break  # single shunts already have placement rules
                        jxy = pin_abs(anchor, pin_of[(anchor, head)])
                        col = jxy[0] + 0.55
                        y = jxy[1] - 0.8
                        for n, en, ex in tail:
                            ang = _axis_angle(n, en, ex, 1)
                            resolved_angle[n] = (ang + 270) % 360
                            eo = _rot_off(*offs(n)[en], resolved_angle[n])
                            xo = _rot_off(*offs(n)[ex], resolved_angle[n])
                            placed[n] = {"x": col - eo[0], "y": y - eo[1]}
                            y = placed[n]["y"] + xo[1] - 0.8
                            assigned.add(n)
                            row_of[n] = row_of.get(anchor, 0)
                        break
                    if len(neighbors) != 1:
                        break
                    nxt = next(iter(neighbors))
                    if str(pin_of.get((cur, nxt))) != str(exit_):
                        break
                    prev, cur = cur, nxt

        pending = [n for n in ports if n not in assigned] + \
                  [n for n in rf if n not in assigned and n not in ports]
        for _round in range(2):   # 第二轮:自由脚对端已放齐后再放偏置类链
            deferred = []
            for p in pending:
                if p in assigned:
                    continue
                # 从 p 沿全边 BFS，第一次触达已放元件 = 锚点；路径上的元件 = 支链。
                # 只把**最短路径上**的元件当分支 —— 跨链桥（隔离电阻类）不在最短
                # 路径上，自然留给第 3 步竖放在行间（旧的"整块连通分量 + 出边计数"
                # 会把桥接件一起吞进分量，两条出边导致分支判定失败，Wilkinson_1G7
                # 这类无 MTEE、导线直接搭 T 的拓扑实测踩过）。
                prev = {p: None}
                queue = [p]
                anchor = drop_node = None
                hit = False
                while queue and not hit:
                    cur = queue.pop(0)
                    for nx in sorted(adj_all[cur]):
                        if nx in assigned:
                            anchor, drop_node = nx, cur
                            hit = True
                            break
                        if nx not in prev:
                            prev[nx] = cur
                            queue.append(nx)
                if anchor is None:
                    if _round == 1:
                        # 与已放区域完全不连通的孤立块：兜底放行间
                        placed[p] = {"x": 0.0, "y": _row_y(1)}
                        assigned.add(p)
                        row_of[p] = 1
                    continue
                # 到已放区域有 ≥2 条边的是跨链桥（隔离电阻类，两端都接已放元件），
                # 不能当分支 —— 否则会把真正的支线挤掉（Wilkinson_5G9 的 R1 实测）
                n_ext = sum(1 for m in adj_all[drop_node] if m in assigned)
                if n_ext >= 2:
                    continue
                if not edge_drop.get(frozenset((drop_node, anchor))):
                    # 非分支脚引入：只有锚点引脚所在节点是真 T 结（>=3 分叉）才算
                    # 分支 —— 否则跳过，交给第 3 步按跨链件处理
                    if not _junction(anchor, pin_of.get((anchor, drop_node), "1")):
                        continue
                tail = _extend_tail(side_path_in(drop_node, p, prev), anchor)
                # 短支路挂靠:锚点多端、支路无端口
                if len(tail) == 1 and not any(
                        _master_short(specs[n]["master"])
                        in _AUTO_PORT_MASTERS for n in tail):
                    # 单件死端支路（去耦/负载/分压类）：无论锚点是三端器件
                    # 还是普通两脚元件都优先就近挂靠，不再退到整行分支
                    if _place_short_branch(tail, anchor, drop_node):
                        continue
                if __import__("os").environ.get("AUTO_LAYOUT_DEBUG"):
                    print(f"[branch] p={p} anchor={anchor} drop={drop_node} "
                          f"tail={tail} round={_round}")
                # 自由脚对端未放齐时推迟一轮（等对端落位、朝向才判得准）；
                # 第二轮不再推迟 —— 环形拓扑（支线耦合器）会互相等待死锁，
                # 全部落到第 3 步桥接兜底摆成退化形态（P2/P4 同点重叠）
                if _round == 0 and _free_mate_unplaced(tail, anchor):
                    deferred.append(p)
                    continue
                row = row_of.get(anchor, 0) + 1
                branch_no[anchor] = branch_no.get(anchor, 0) + 1
                row += branch_no[anchor] - 1  # 同一锚点多条分支依次再往下一行
                # 行占位（后验）：链摆下后与已放件相撞则整链下移一行重摆
                #（支线耦合器 P2/P4 同点重叠的根因：不同锚点的支链共享
                # 分支行，互不知道对方已占用；先验带估对排布方向不敏感）
                row_y = _row_y(row)
                _snap = {n2: dict(placed[n2]) for n2 in placed}
                _snap_ang = dict(resolved_angle)
                while True:
                    place_chain(tail, row_y, anchor)
                    _crash = False
                    for n2 in tail:
                        if n2 not in placed:
                            continue
                        b2 = _rough_box(n2)
                        for m2 in placed:
                            if m2 in tail or m2 == anchor:
                                continue
                            bm = _rough_box(m2)
                            if not (b2[2] < bm[0] or bm[2] < b2[0]
                                    or b2[3] < bm[1] or bm[3] < b2[1]):
                                _crash = True
                                break
                        if _crash:
                            break
                    if not _crash or row >= 12:
                        if _crash:
                            # 行碰撞重试到上限（12 行）仍撞：接受碰撞而不是
                            # 无限下移。这是布局质量真实下降，必须报出来
                            #（2026-11-05：过去静默，用户只看到"两个元件叠了"）。
                            _note("row_crash_accepted",
                                  f"分支链 {sorted(tail)[:4]} 下移到第 {row} 行仍与已放元件"
                                  f"重叠，已接受该重叠（行重试上限 12）")
                        break
                    placed.clear()
                    placed.update(_snap)
                    resolved_angle.clear()
                    resolved_angle.update(_snap_ang)
                    row += 1
                    for n2 in tail:
                        row_of[n2] = row
                    row_y = _row_y(row)
                branch_tails.setdefault(row, []).extend(tail)
                for n in tail:
                    assigned.add(n)
                _normalize_port_angle(tail[-1], "out")
            pending = deferred

        # 3) 桥接件/独立块（隔离电阻类，两端都是分支脚或不在端口路径上）：
        #    竖放件骑在上下两行正中、对齐上方引入引脚的列；横放链平铺在中线
        while True:
            rest = sorted(n for n in rf if n not in assigned)
            if not rest:
                break
            head = rest[0]
            chain = [head]
            seen = {head}
            cur = head
            while True:
                nxts = [m for m in sorted(adj_side[cur])
                        if m not in assigned and m not in seen]
                if len(nxts) != 1:
                    break
                cur = nxts[0]
                seen.add(cur)
                chain.append(cur)
            nbrs = sorted(adj_all[head], key=lambda m: row_of.get(m, 99))
            if not nbrs or nbrs[0] not in placed:
                placed[head] = {"x": 0.0, "y": _row_y(1)}
                assigned.add(head)
                row_of[head] = 1
                continue
            upper = nbrs[0]
            up_row = row_of.get(upper, 0)
            lo_row = max([row_of.get(m, up_row + 1) for m in nbrs[1:]] or [up_row + 1])
            up_pin = pin_abs(upper, pin_of.get((upper, head), "1"))
            mid_y = (_row_y(up_row) + _row_y(lo_row)) / 2.0
            if up_row == lo_row and len(nbrs) >= 2:
                # 同行双锚点（闭环环拓扑，如支线耦合器）：两锚点间的本行
                # 空档往往被同环元件占用 —— 桥放到锚点行下方 1.4 格的
                # "人行道"上、居中于两锚点，两向各一段 L 形短 stub 连接；
                # 若 stub 擦到某元件文字，7.5 步避让会自动挪开文字
                lower = next(m for m in nbrs[1:] if m in placed)
                pb = pin_abs(lower, pin_of.get((lower, head), "1"))
                for n2 in chain:
                    assigned.add(n2)
                    row_of[n2] = up_row
                width = len(chain) + (len(chain) - 1) * gap
                x0 = (up_pin[0] + pb[0]) / 2.0 - width / 2.0
                lane_y = _row_y(up_row) - 1.4
                place_chain(chain, lane_y, None, gap)
                dx = x0 - placed[head]["x"]
                if dx:
                    for n2 in chain:
                        placed[n2]["x"] = round(placed[n2]["x"] + dx, 4)
                continue
            for n in chain:
                assigned.add(n)
                row_of[n] = up_row + 1
            angle = int(_angle_of(head) or 0) % 180
            if len(chain) == 1 and angle == 90:  # 竖放单件（R90 等）
                lower = next((m for m in nbrs[1:] if m in placed), None)
                _lower_pt = pin_abs(lower, pin_of.get((lower, head), "1")) \
                    if lower else up_pin
                lower_x, lower_y = _lower_pt[0], _lower_pt[1]
                # 两端都接"信号通路引脚"（非分支脚）时，把下锚点所在支链整体
                # 平移，使两个锚点同列 —— 桥接件竖直直连两端、上下两个输出
                # 口同列，这是功分器的标准画法（Wilkinson_1G7_ML 实测拓扑）。
                # 任一端接分支脚（MTEE pin3 类）则不动：分支脚的列由支路下拉
                # 对齐决定，动了会把下拉线挤成横向长绕行（Wilkinson_5G9 拓扑）。
                if lower is not None and abs(lower_x - up_pin[0]) > 1e-9:
                    up_lbl = pin_of.get((upper, head), "1")
                    lo_lbl = pin_of.get((lower, head), "1")
                    up_is_drop = up_lbl in drop_pins.get(upper, ())
                    lo_is_drop = lo_lbl in drop_pins.get(lower, ())
                    if not up_is_drop and not lo_is_drop:
                        members = branch_tails.get(row_of.get(lower), [])
                        if members and all(m in placed for m in members):
                            dx = up_pin[0] - lower_x
                            for m in members:
                                placed[m]["x"] = round(placed[m]["x"] + dx, 4)
                            lower_x += dx
                # 放在两处连接点的中间，缩短最长的跨区导线；上下线各走一个直角。
                # 2026-09-30 布局-走线协同：竖放桥的 x 有自由度（只要在两
                # 锚点列之间，连线器给各一段 L 线）——行内压缩后中点可能
                # 恰好撞已放件的文字区（5G9 案例 R1 撞 MTEE2 六行参数列
                # 实测）。候选位按"文字/符号不撞优先、线长次之"选：中点、
                # 两侧锚点列、中间均分点，第一个干净位胜出；全撞保持中点。
                _bx_y = mid_y - 0.5
                _span = lower_x - up_pin[0]
                _bx_cands = [round((up_pin[0] + lower_x) / 2, 4),
                             round(up_pin[0], 4), round(lower_x, 4)]
                _bx_cands += [round(up_pin[0] + _span * f, 4)
                              for f in (0.25, 0.75, 0.4, 0.6, 0.15, 0.85)
                              if up_pin[0] < up_pin[0] + _span * f < lower_x]

                def _bridge_x_clear(c):
                    z = _annot_text_zone(
                        _master_short(specs[head]["master"]), c, _bx_y,
                        0.0, 0.0, _angle_of(head))
                    if z is not None:
                        for m2 in placed:
                            z2 = _annot_text_zone(
                                _master_short(specs[m2]["master"])
                                if m2 in specs else "VAR",
                                placed[m2]["x"], placed[m2]["y"],
                                *(placed[m2].get("annot") or (0.0, 0.0)),
                                _angle_of(m2))
                            if z2 is not None and not (
                                    z[2] < z2[0] or z2[2] < z[0]
                                    or z[3] < z2[1] or z2[3] < z[1]):
                                return False
                    box = (c - 0.35, min(_bx_y, _bx_y + 1.0) - 0.15,
                           c + 0.35, max(_bx_y, _bx_y + 1.0) + 0.15)
                    for m2 in placed:
                        b2 = _rough_box(m2)
                        if not (b2[2] < box[0] or box[2] < b2[0]
                                or b2[3] < box[1] or box[3] < b2[1]):
                            return False
                    # 布局-走线协同（2026-09-30）：本桥两段 L 连线的**横段**
                    # 不得穿任何已放件的文字区 —— 桥挪到锚点列会让横段
                    # 横贯整图，堵死邻件标注的全部避让位（MTEE 威尔金森
                    # 案例 R1 选上锚列后横贯线堵死 MTEE2 文字避让实测）。
                    # L 线两种变体（先横/先竖）的横段分别落在两端行，
                    # 全部检查；走线器两序等长时取先横 —— 按保守口径
                    # 任一变体穿字即拒。
                    _top_y = _bx_y + 1.0
                    _zones = []
                    for m2 in placed:
                        z2 = _annot_text_zone(
                            _master_short(specs[m2]["master"])
                            if m2 in specs else "VAR",
                            placed[m2]["x"], placed[m2]["y"],
                            *(placed[m2].get("annot") or (0.0, 0.0)),
                            _angle_of(m2))
                        if z2 is not None:
                            _zones.append(z2)
                    for ya_, yb_, xa_, xb_ in (
                            (up_pin[1], _top_y, up_pin[0], c),
                            (_bx_y, lower_y, c, lower_x)):
                        for hy_ in (ya_, yb_):
                            seg = (min(xa_, xb_), hy_, max(xa_, xb_), hy_)
                            if seg[0] >= seg[2]:
                                continue
                            for z2 in _zones:
                                if (seg[1] > z2[1] and seg[1] < z2[3]
                                        and seg[0] < z2[2] and seg[2] > z2[0]):
                                    return False
                    return True

                _bx = next((c for c in _bx_cands if _bridge_x_clear(c)),
                           round((up_pin[0] + lower_x) / 2, 4))
                placed[head] = {"x": _bx, "y": _bx_y}
                cur_x = up_pin[0] + gap
            else:
                cur_x = place_chain(chain, mid_y, None)
                # 桥接链锚到上方引脚的列：整体平移，让链头对齐 up_pin.x
                # 2026-09-30 布局-走线协同：单件竖放桥的 x 有自由度（在两
                # 锚点列之间，连线器给各一段 L 线）——盲目对齐上锚列会让
                # 桥的下行 L 线横贯整图、堵死邻件标注的全部避让位，且桥
                # 自身文字可能撞已放参数列（MTEE 威尔金森 R1 实测两症）。
                # 候选位（上锚列/中点/下锚列/均分点）按"符号+文字+连线
                # 横段都不撞已放件"选，全撞回退上锚列（旧行为）。
                _bx_y = mid_y
                _bx_default = up_pin[0]
                _lower2 = next((m for m in nbrs[1:] if m in placed), None)
                _lpt = pin_abs(_lower2, pin_of.get((_lower2, head), "1")) \
                    if _lower2 else up_pin
                lower_x, lower_y = _lpt[0], _lpt[1]
                _bx_cands = [_bx_default,
                             round((up_pin[0] + lower_x) / 2, 4),
                             round(lower_x, 4)]
                _span = lower_x - up_pin[0]
                _bx_cands += [round(up_pin[0] + _span * f, 4)
                              for f in (0.25, 0.75, 0.4, 0.6, 0.15, 0.85)
                              if up_pin[0] < up_pin[0] + _span * f < lower_x]
                if len(chain) == 1 and not _multi_pin(head) \
                        and specs[head].get("angle") is None \
                        and _lower2 is not None:
                    up_lbl = str(pin_of.get((head, upper), "1"))
                    _ang = _shunt_angle(head, next(
                        str(l) for l in offs(head) if str(l) != up_lbl), 1)


                    def _bridge_penalty(c):
                        """候选位罚分：0 = 符号/文字/连线横段全干净；
                        否则按"互压数+穿字数+撞盒数"计罚，横段总长做
                        次序 —— 全候选有罚时选罚最小（破坏最小）。"""
                        pen = 0.0
                        seg_len = 0.0
                        z = _annot_text_zone(
                            _master_short(specs[head]["master"]), c, _bx_y,
                            0.0, 0.0, _ang)
                        _zones = []
                        for m2 in placed:
                            z2 = _annot_text_zone(
                                _master_short(specs[m2]["master"])
                                if m2 in specs else "VAR",
                                placed[m2]["x"], placed[m2]["y"],
                                *(placed[m2].get("annot") or (0.0, 0.0)),
                                _angle_of(m2))
                            if z2 is not None:
                                _zones.append(z2)
                        if z is not None:
                            for z2 in _zones:
                                if not (z[2] < z2[0] - 0.02
                                        or z2[2] < z[0] - 0.02
                                        or z[3] < z2[1] - 0.02
                                        or z2[3] < z[1] - 0.02):
                                    pen += 1.0
                        box = (c - 0.35, min(_bx_y, _bx_y + 1.0) - 0.15,
                               c + 0.35, max(_bx_y, _bx_y + 1.0) + 0.15)
                        for m2 in placed:
                            b2 = _rough_box(m2)
                            if not (b2[2] < box[0] or box[2] < b2[0]
                                    or b2[3] < box[1] or box[3] < b2[1]):
                                pen += 1.0
                        # 两段 L 连线的横段（先横变体在桥端行、先竖变体
                        # 在锚点行）不得穿任何已放文字区
                        for ya_, yb_, xa_, xb_ in (
                                (up_pin[1], _bx_y + 1.0, up_pin[0], c),
                                (_bx_y, lower_y, c, lower_x)):
                            for hy_ in (ya_, yb_):
                                seg = (min(xa_, xb_), hy_,
                                       max(xa_, xb_), hy_)
                                if seg[0] >= seg[2]:
                                    continue
                                seg_len += seg[2] - seg[0]
                                for z2 in _zones:
                                    if (seg[1] > z2[1] and seg[1] < z2[3]
                                            and seg[0] < z2[2]
                                            and seg[2] > z2[0]):
                                        # 权重 2.0：横段穿字会把邻件标注
                                        # 的避让空间整个堵死（危害高于桥
                                        # 自身文字与参数列的保守互压）
                                        pen += 2.0
                        return pen + seg_len * 0.001

                    _bx = min(_bx_cands, key=_bridge_penalty)
                else:
                    _bx = _bx_default
                dx = _bx - placed[head]["x"]
                if dx:
                    for n in chain:
                        placed[n]["x"] += dx
                # 单件竖放桥的引脚定向：连接上锚点的引脚必须朝上 ——
                # place_chain 的 shunt 朝向只看"对端在上方"，不看连接
                # 映射，pin2 连上锚点却被转到下端时，连线被迫穿自己
                # 符号体（MTEE 威尔金森隔离电阻实测 (5.65,-0.5)->(5.65,-3.5)）
                if len(chain) == 1 and not _multi_pin(head) \
                        and specs[head].get("angle") is None:
                    up_lbl = str(pin_of.get((head, upper), "1"))
                    ry = _rot_off(*offs(head).get(up_lbl, (0.0, 0.0)),
                                  _angle_of(head))[1]
                    if ry < -1e-9:
                        old_ang = _angle_of(head)
                        new_ang = (int(old_ang or 0) + 180) % 360
                        resolved_angle[head] = new_ang
                        oy = _rot_off(0.0, 1.0, old_ang)[1] \
                            if old_ang is not None else 1.0
                        ny = _rot_off(0.0, 1.0, new_ang)[1]
                        placed[head]["y"] = round(
                            placed[head]["y"] + (oy - ny) * 1.0, 4)
                        placed[head]["angle"] = new_ang
                cur_x = up_pin[0] + gap

    # 3.9) 链尾跨网络件的朝向:angle 未定的两脚件,若某一引脚的 rf 对端
    # 全部已放且都偏离本件行线（偏置链尾上拉到电源节点这类跨网络延续,
    # 链内分类时对端还没放、看不到方向）,把该脚转向对端质心 —— 布线
    # 随之 1 拐弯直连,不再绕边（2026-09-29 CB_FM_Amp 实测:R1.2 朝下时
    # R1→VCC 拐 2 弯绕左边缘 19.2 格,朝上 1 弯 13.7 格）。
    node_members = {}
    for key in node_parent:
        node_members.setdefault(_node_find(key), []).append(key)
    for n in rf:
        if n not in placed or n in resolved_angle                 or specs[n].get("angle") is not None                 or placed[n].get("angle") is not None or _multi_pin(n):
            continue
        lbl_mates = {}
        for m in adj_all[n]:
            lbl_mates.setdefault(str(pin_of.get((n, m), "1")), []).append(m)
        labels = [str(l) for l in offs(n)]
        if len(labels) != 2 or not lbl_mates:
            continue
        row_y = placed[n]["y"]
        exits = []
        for lbl in labels:
            mates = [m for m in lbl_mates.get(lbl, []) if m in placed]
            if mates and all(
                    abs(pin_abs(m, pin_of.get((m, n), "1"))[1] - row_y) > 0.5
                    for m in mates):
                exits.append((lbl, mates))
        if len(exits) != 1:
            continue
        lbl, mates = exits[0]
        ys = [pin_abs(m, pin_of.get((m, n), "1"))[1] for m in mates]
        want = 1 if sum(ys) / len(ys) > row_y else -1
        resolved_angle[n] = _shunt_angle(n, lbl, want)

    # 4) GROUND：贴近地脚；Term 的地脚在符号边缘，向符号外侧错开再下行
    for n in specs:
        if kind(n) != "gnd":
            continue
        mates = [(m, l) for m, l in gnd_partners.get(n, []) if m in placed]
        if len(mates) >= 2:
            # 共享地（多件同节点共用一个地符号）：挂在全部伙伴地脚的
            # 下方中点 —— 各伙伴的地脚短线下探后水平汇入，比"整组退到
            # 远端分支行"或"只贴第一个伙伴"都近（2026-09-30 用户规则三）
            pts = [pin_abs(m, l) for m, l in mates]
            ys = [q[1] for q in pts]
            xs = [q[0] for q in pts]
            y_low = min(ys)
            if max(ys) - y_low <= 0.45 and max(xs) - min(xs) <= 6.0:
                placed[n] = {"x": round(sum(xs) / len(xs), 4),
                             "y": y_low - 0.5}
                resolved_angle[n] = 270
                continue
        p = partner.get(n)
        if p and p[0] in placed:
            xy = pin_abs(p[0], p[1])
            shift_x = 0.0
            if _master_short(specs[p[0]]["master"]) in _AUTO_PORT_MASTERS:
                other_pin = "2" if str(p[1]) == "1" else "1"
                other = pin_abs(p[0], other_pin)
                shift_x = -0.35 if other[0] > xy[0] else 0.35
            # 地的挂放方向沿所接引脚的延伸方向：竖放元件的上端脚（引脚在
            # origin 上方）只能向上接地（GND 挂脚上方、符号倒置 90°），
            # 其余（下端脚、水平元件的脚、端口地脚）沿用下挂 270°。
            # GROUND 角度实测建档（2026-09-29 渲染 gnd4.pdf 提取几何）：
            # 0° 接入线水平向右/符号体在右、90° 符号体在 origin 上方
            # （倒置接地，挂导线顶端）、180° 镜像向左、270° 符号体在
            # origin 下方（正置接地，挂导线底端）。
            op = placed[p[0]]
            pin_off = _rot_off(*offs(p[0]).get(str(p[1]), (0.0, 0.0)),
                               _angle_of(p[0]))
            if pin_off[1] > 1e-9:
                placed[n] = {"x": xy[0] + shift_x, "y": xy[1] + 0.5}
                resolved_angle[n] = 90
            elif abs(pin_off[1]) <= 1e-9 and abs(pin_off[0]) > 1e-9:
                # 水平引脚的侧向接地 —— 仅限"自由端"（该脚节点上除地外
                # 无其他 rf 引脚，如横放直流源负端、水平支路末端）。
                # 链上中段元件的水平脚侧挂会把地符号骑到行线上（fuzz
                # 实测 G1 文字被主线穿过）—— 中段脚仍走下方正置。
                root = _node_find((p[0], str(p[1])))
                free_end = not any(
                    k[0] != p[0] and kind(k[0]) == "rf"
                    for k in node_parent if _node_find(k) == root)
                if free_end:
                    sgn = 1 if pin_off[0] > 0 else -1
                    placed[n] = {"x": xy[0] + sgn * 0.5 + shift_x,
                                 "y": xy[1]}
                    resolved_angle[n] = 0 if sgn > 0 else 180
                else:
                    placed[n] = {"x": xy[0] + shift_x, "y": xy[1] - 0.5}
                    resolved_angle[n] = 270
            else:
                placed[n] = {"x": xy[0] + shift_x, "y": xy[1] - 0.5}
                resolved_angle[n] = 270
        else:
            placed[n] = {"x": 0.0, "y": -0.5}
            resolved_angle[n] = 270

    # 5) 注释件（2026-11-05 四象限模板）：VAR/MSUB/INCLUDE/控制器全部排
    #    上左区（电路主行上方，整体平移后 x<0、y>0），NOTE/TEXT/EQN 排
    #    上右区（电路最右元件 x_max+2 起始列）；原点 (0,0) 为注释区(y>0)
    #    与电路区(y<=0)的水平分界。旧落位（VAR/MSUB 贴电路左上、控制器
    #    排电路下方 min_y-3.2-2.2*row 逐行下移）已废弃 —— INCLUDE 与
    #    S_PARAM 等控制器不再放电路下方，改为在上区逐行上移防互压
    #    （_ctrl_row 机制保留，方向由下移翻转为上移）。
    if rf or placed:
        min_x = min(v["x"] for v in placed.values()) if placed else 0.0
        max_x = max(v["x"] for v in placed.values()) if placed else 0.0
    else:
        min_x = max_x = 0.0

    def annot_y(nlines):
        return round(1.6 + 0.62 * max(nlines - 1, 0), 2)

    var_count = len((var_spec or {}).get("values") or {})
    _annot_left = round(min_x - 9.0, 4)   # 上左区列（平移后落在 x<0）
    # 原 5.4 段（var_spec 的 VAR 兜底位置）前置到此处：必须先于上左区
    # 堆叠基线计算并赶在注解避让之前，否则多变量 VAR 文字块会被控制器行压住。
    _vname = None
    if var_spec is not None:
        _vname = str(var_spec.get("name") or "VAR1")
        placed.setdefault(_vname, {"x": _annot_left,
                                   "y": annot_y(var_count + 1)})
    _hi_y = 3.0   # 上左区堆叠基线：VAR/MSUB 文字块最低行之下
    for n in specs:
        if kind(n) != "annot":
            continue
        m = _master_short(specs[n]["master"])
        nlines = len(specs[n].get("params") or {})
        if m == "VAR":
            placed[n] = {"x": _annot_left,
                         "y": annot_y(max(nlines, var_count) + 1)}
            _hi_y = max(_hi_y, placed[n]["y"])
        elif m == "MSUB":
            placed[n] = {"x": round(min_x - 4.5, 4),
                         "y": annot_y(nlines + 1)}
            _hi_y = max(_hi_y, placed[n]["y"])
    if _vname is not None:
        _hi_y = max(_hi_y, placed.get(_vname, {}).get("y", 0.0))
    _hi_y = round(_hi_y + 1.2, 4)
    _ctrl_row = 0   # 上左区控制器/模型包含的行序号:同区多件(INCLUDE+控制器)
    #               逐行上移，否则 INC1 与 SP1 叠在同一点(CE_FM_Amp_AGENT
    #               实测互压；机制沿用旧逐行下移，方向翻转)
    _note_row = 0   # 上右区文字件行序号，同样逐行上移防互压
    for n in specs:
        if kind(n) != "annot":
            continue
        m = _master_short(specs[n]["master"])
        if m in ("VAR", "MSUB"):
            continue
        if m in ("NOTE", "TEXT", "EQN", "MEAS_EQN"):
            placed[n] = {"x": round(max_x + 2.0, 4),
                         "y": round(_hi_y + 2.2 * _note_row, 2)}
            _note_row += 1
        else:
            placed[n] = {"x": _annot_left,
                         "y": round(_hi_y + 2.2 * _ctrl_row, 2)}
            _ctrl_row += 1

    # 5.6) 对称布局：VAR 文字块高度随变量数增长（实测 8 变量块高 3.9、
    #      底距 origin 3.58，每多 1 变量 +0.62）——定格规则：文字底必须
    #      保持在输入行文字顶 (≈-0.15) 之上 0.3 格，同时尽量贴近信号区；
    #      变量少时贴在 row_max+0.8，变量多时按文字高度抬高。
    if sym_plan:
        row_max = max(abs(r) for r in sym_rows_used)

        def _var_y(n_vars):
            base = row_max + 0.8
            tall = 0.15 + 3.58 + 0.62 * max(n_vars - 8, 0)
            return round(max(base, tall), 4)

        for n in specs:
            if kind(n) == "annot" \
                    and _master_short(specs[n]["master"]) == "VAR":
                placed[n]["y"] = _var_y(len(specs[n].get("params") or {}))
        # var_spec 路径创建的 VAR1 不在 specs 里，单独定格
        if var_spec is not None:
            vname = str(var_spec.get("name") or "VAR1")
            if vname in placed:
                placed[vname]["y"] = _var_y(len(var_spec.get("values") or {}))

    # 6) 四象限平移（2026-11-05，替代旧"整体平移到 x>=0"）：电路区移到
    #    注释区下方 —— 电路 x 从 0 起（下左/下右横跨），电路最高点 y ≤ 0
    #    （主行 ≤0）；注释区（上左/上右）保持 y > 0，与电路最高点留
    #    ≥1.0 间隔。注释件坐标不随电路下移。
    if placed:
        _annot_names = {n for n in specs if kind(n) == "annot"}
        if var_spec is not None:
            _annot_names.add(str(var_spec.get("name") or "VAR1"))
        _annot_names &= set(placed)
        _circ = [n for n in placed if n not in _annot_names]
        if _circ:
            cx_min = min(placed[n]["x"] for n in _circ)
            cy_max = max(placed[n]["y"] for n in _circ)
            if _annot_names:
                a_ymin = min(placed[n]["y"] for n in _annot_names)
                target_top = min(round(a_ymin - 1.0, 4), 0.0)
            else:
                target_top = 0.0
            dy = round(cy_max - target_top, 4)
            for n, v in placed.items():
                v["x"] = round(v["x"] - cx_min, 4)
                if n not in _annot_names:
                    v["y"] = round(v["y"] - dy, 4)
                else:
                    v["y"] = round(v["y"], 4)
    # 7.5) 通用标注避让：按每条连线的曼哈顿规划路径复算文字区冲突，
    #      冲突元件的标注在候选偏移（上移/左移…）里挑第一个既不被任何
    #      规划线穿过、也不与其他文字区互压的位置。对称分支已发的 annot
    #      一并复查（已避开的不会被动，幂等）。实机证据：MTEE 拓扑
    #      layout=auto 时 pin3 下拉竖线穿 MTEE 自己 6 行文字、隔离电阻
    #      下端长横线穿支路文字（2026-09-29 渲染实测 7 处）。
    _zone_unknown_reported = set()

    def _zone_of(n, extra=(0.0, 0.0)):
        p = placed[n]
        old = p.get("annot") or (0.0, 0.0)
        key = _master_short(specs[n]["master"]) if n in specs else "VAR"
        angle = _angle_of(n) if n in specs else None
        z = _annot_text_zone(key, p["x"], p["y"],
                             old[0] + extra[0], old[1] + extra[1], angle)
        # 未建档 master：文字区返回 None → 该件文字完全不参与避让与互压检查
        #（GROUND 是真实无文字，属正常情形，不报）。新增器件类型必须补
        # _annot_text_zone 的盒，否则文字被线穿过也不会有任何提示（2026-11-05）。
        if z is None and key not in ("GROUND",) and key not in _zone_unknown_reported:
            _zone_unknown_reported.add(key)
            _note("annot_zone_unknown",
                  f"{key} 没有登记文字区模型（_annot_text_zone），其标注不参与"
                  f"走线避让与互压检查；如出现线压字，需在该表补 {key} 的渲染实测盒")
        return z

    def _hard_seg_hit(pt_a, pt_b, z, n):
        """7.5 避让的冲突判定：分级口径统一走 text_wire_conflict_level
        （单一事实来源）。返回 True = 硬冲突（必须避让）。

        2026-09-30 补深穿口径：硬冲突同样只认"深穿"——线在文字区
        内部的重合长度 >0.15 才挪字。竖线擦竖放文字区上/下缘的保守
        边带（交叠 ≤0.15，真实字形不相交：Q1.b→R1 竖线擦 R2 文字区
        上缘 0.08 实测）不算，否则骑行线支路的文字全被赶出符号。
        """
        if not _seg_hits(pt_a, pt_b, z):
            return False
        if text_wire_conflict_level(_angle_of(n), pt_a, pt_b) != "hard":
            return False
        if abs(pt_a[0] - pt_b[0]) < 1e-9:   # 竖线:区内重合 = y 向跨度
            depth = (min(max(pt_a[1], pt_b[1]), z[3])
                     - max(min(pt_a[1], pt_b[1]), z[1]))
        else:                               # 横线:区内重合 = x 向跨度
            depth = (min(max(pt_a[0], pt_b[0]), z[2])
                     - max(min(pt_a[0], pt_b[0]), z[0]))
        return depth > 0.15

    def _soft_seg_hit_deep(pt_a, pt_b, z, n):
        """软冲突（横线 × 竖放文字）的**深穿**判定：线要进入文字区内部
        超过 0.15 才算需要避让。行线擦文字上/下缘的 graze（穿透 <0.15）
        是手工图常态（CE 手工参考图 R1/R2 即此形态），不触发挪动 ——
        旧口径任何 soft 命中就全候选域找"完全无碰"落点，支路文字被赶出
        符号 2.8 格（CE_FM_Amp_AGENT RD 实测）。"""
        if not _seg_hits(pt_a, pt_b, z):
            return False
        if text_wire_conflict_level(_angle_of(n), pt_a, pt_b) != "soft":
            return False
        depth = min(pt_a[1] - z[1], z[3] - pt_a[1])
        return depth > 0.15

    # 规划线段：用 plan_wire_routes 的真实规划路径（2026-09-29 与走线
    # 计划统一口径 —— 旧的逐连接 _ortho_points 朴素 L 重放与布线层路径
    # 不同，避让决策会基于幽灵路径：真被采用的线没查、没被采用的线
    # 反而把文字挪走）。规划失败退回朴素重放兜底。
    plan_segs = []
    try:
        # 角度先合并再规划 —— 此处 placed 还没落 resolved_angle（第 7 步
        # 才写），竖放件会被按横放算符号框，规划/避让口径与最终布线层
        # 不一致（支线耦合器 TLv2 实测：内部规划全线落 y=0 兜底）
        _placed_for_plan = {n2: dict(p2) for n2, p2 in placed.items()}
        for _n2, _a2 in resolved_angle.items():
            if _n2 in _placed_for_plan and _a2 is not None:
                _placed_for_plan[_n2]["angle"] = _a2
        _routes = plan_wire_routes(instances, connections,
                                   _placed_for_plan)
    except Exception:  # noqa: BLE001
        _routes = None
    if _routes is not None:
        for conn_i, conn in enumerate(connections or []):
            if conn_i not in _routes or _routes[conn_i][0] is None:
                continue
            a, b = conn.get("a"), conn.get("b")
            if not (isinstance(a, (list, tuple))
                    and isinstance(b, (list, tuple))):
                continue
            na, nb = str(a[0]), str(b[0])
            if na not in placed or nb not in placed:
                continue
            pa = pin_abs(na, str(a[1]))
            pb = pin_abs(nb, str(b[1]))
            pts = [pa] + [tuple(w) for w in _routes[conn_i][0]] + [pb]
            for s1, s2 in zip(pts, pts[1:]):
                if s1 != s2:
                    plan_segs.append((s1, s2))
    else:
        for conn in connections or []:
            a, b = conn.get("a"), conn.get("b")
            if not (isinstance(a, (list, tuple))
                    and isinstance(b, (list, tuple))):
                continue
            na, nb = str(a[0]), str(b[0])
            if na not in placed or nb not in placed:
                continue
            pa = pin_abs(na, str(a[1]))
            pb = pin_abs(nb, str(b[1]))
            pts = _ortho_points(pa[0], pa[1], pb[0], pb[1])
            for s1, s2 in zip(pts, pts[1:]):
                if s1 != s2:
                    plan_segs.append((s1, s2))

    def _seg_hits(pt_a, pt_b, z, pad=0.05):
        if z is None:
            return False
        # 注意：不做"线端点压自己引脚就豁免"——MTEE 的 pin3 下拉竖线
        # 从自己引脚出发向下穿自己文字，恰恰是必须被检出并避让的情形
        (x1, y1), (x2, y2) = pt_a, pt_b
        if abs(y1 - y2) < 1e-9:
            return (z[1] - pad <= y1 <= z[3] + pad
                    and max(x1, x2) >= z[0] - pad and min(x1, x2) <= z[2] + pad)
        if abs(x1 - x2) < 1e-9:
            return (z[0] - pad <= x1 <= z[2] + pad
                    and max(y1, y2) >= z[1] - pad and min(y1, y2) <= z[3] + pad)
        return False

    def _zones_overlap(z1, z2, pad=0.02):
        # pad 0.02（2026-09-30 紧凑化）：zone 模型各含 ~0.05 保守边带，
        # 两个文字区的 zone 边缘间隙 0.03（如 RISO 竖放文字与左挪的
        # MTEE 参数列）在真实渲染中不重叠 —— 只把 zone 实质相交或
        # 间隙 <0.02 当互压，不再用 0.05 pad 把保守边带的擦边当互压
        # （MTEE 威尔金森案例 MTEE2 避让候选被 RISO zone 卡死实测）。
        return not (z1[2] < z2[0] - pad or z2[2] < z1[0] - pad
                    or z1[3] < z2[1] - pad or z2[3] < z1[1] - pad)

    names = [n for n in placed if _zone_of(n)]
    settled = set()
    for _pass in range(4):
        changed = False
        for n in names:
            if n in settled or placed[n].get("_annot_pinned"):
                continue
            z = _zone_of(n)
            # 触发口径（2026-09-30）：硬冲突必触发；软冲突须**深穿**才触发
            # （擦边 graze 不算，见 _soft_seg_hit_deep）。互压仍不触发：
            # 支路密集区的保守互压靠支路列间距解决，触发挪动会把元件
            # 推出组外（CE_FM_Amp_AGENT RE1 被推到右下远端实测）。
            if not any(_hard_seg_hit(a, b, z, n)
                       or _soft_seg_hit_deep(a, b, z, n)
                       for a, b in plan_segs):
                continue
            import os as _os
            _dbg = _os.environ.get("SYM_ANNOT_DEBUG")
            fixed = False
            if _dbg:
                hits = [(a, b) for a, b in plan_segs if _seg_hits(a, b, z)]
                print(f"[annot] {n} zone={tuple(round(v,2) for v in z)} "
                      f"被 {len(hits)} 条规划线穿过: {hits}")
            def _try(cand):
                # fixed/changed 必须 nonlocal —— 否则赋值落在 _try 局部,
                # 外层候选扫描看不到"已接受"、不 break,把整个候选域扫完
                # 且偏移逐次**叠加**(非相对同一基准):CE 的 RD +2.8 =
                # 1.4+1.4 两次叠加,2026-09-30 才定位的历史漂移真根因
                nonlocal fixed, changed
                p = placed[n]
                oldv = p.get("annot") or (0.0, 0.0)
                newv = (round(oldv[0] + cand[0], 4),
                        round(oldv[1] + cand[1], 4))
                # 归属约束(2026-09-30):挪动后的文字区必须仍与符号"搭着"——
                # x 或 y 至少一个方向投影重叠,另一方向到符号盒的间隙
                # ≤1.2(横)/2.2(纵)。纵向放宽到 2.2 是 MTEE 五行文字块
                # (高 4.7)历史验证位 (-1.2,-2.2) 的需要 —— 块顶仍朝符号
                # 下垂,读图归属不变;CE 的 RD(+2.8)/PORT1(-2.4) 是横向
                # 投影都脱开的真悬空,被此规则拦下。
                z2 = _zone_of(n, cand)
                box = (_rough_box_public(specs[n], placed[n])
                       if n in specs else None)
                if not _attached(z2, box):
                    return
                # 同侧规则(2026-09-30):竖放/横放 R/C/L 的文字不得越过
                # origin 行跑到符号体的对侧 —— 体向下的支路电阻文字跳到
                # 行上方,读图会把它认成别的元件(CE 实测 R2 挤进 0.5 行距
                # 的窄缝时文字被迫跨行)。MTEE/MLIN 等文字块在体侧方铺开,
                # 不受此限;RISO1 类体向上元件的上移(0,+1.0)是同侧,放行。
                if n in specs:
                    _k2 = _master_short(specs[n]["master"])
                    if _k2 in ("R", "C", "L"):
                        _a2 = int(_angle_of(n) or 0) % 360
                        if _a2 == 270 and newv[1] > 0.10:
                            return
                        if _a2 == 90 and newv[1] < -0.10:
                            return
                        if _a2 % 180 == 0 and newv[1] > 0.10:
                            return
                p["annot"] = newv
                settled.add(n)
                fixed = changed = True

            def _attached(z, box, pad=0.05, attach_h=1.2, attach_v=2.2):
                """文字区 z 与符号盒 box 是否保持归属可判读的搭接。"""
                if z is None or box is None:
                    return True
                x_ov = z[0] <= box[2] + pad and box[0] <= z[2] + pad
                y_ov = z[1] <= box[3] + pad and box[1] <= z[3] + pad
                if x_ov and y_ov:
                    return True
                if x_ov:   # 垂直方向脱开:查纵间隙
                    gap = max(box[1] - z[3], z[1] - box[3])
                    return gap <= attach_v
                if y_ov:   # 水平方向脱开:查横向间隙
                    gap = max(box[0] - z[2], z[0] - box[2])
                    return gap <= attach_h
                return False

            def _ok(off, hard_only):
                z2 = _zone_of(n, off)
                # hard_only=True: 任何线穿都拒。hard_only=False: 只豁免
                # "水平段 × 竖放文字"的软冲突,竖直段命中仍拒 —— 否则会
                # 接受被自己下拉线穿过的候选(ML1 实测)
                if any(_hard_seg_hit(a, b, z2, n) for a, b in plan_segs):
                    return False
                if hard_only and any(
                        _seg_hits(a, b, z2) for a, b in plan_segs):
                    return False
                if any(m != n and _zone_of(m)
                       and _zones_overlap(z2, _zone_of(m)) for m in names):
                    return False
                return True

            for hard_only in (True, False):
                for dy in (0.0, 1.4, 2.0, 3.4, -0.3, -2.2, 4.8):
                    for dx in (0.0, -1.2, -1.9, -2.6, -3.3, -0.7, -1.5):
                        off = (dx, dy)
                        if off == (0.0, 0.0):
                            continue
                        # 归属约束在 _try 里按"文字区仍与符号搭接"判定
                        # (方向化间隙上限),不再用平坦 |off| 和封顶 ——
                        # MTEE 五行块的历史验证位 (−1.2,−2.2) 需要纵向上限
                        if _ok(off, hard_only):
                            if _dbg:
                                print(f"[annot] {n} -> {off} "
                                      f"({'硬' if hard_only else '软'})")
                            _try(off)
                            break
                    if fixed:
                        break
                if fixed:
                    break
            # 所有候选都躲不开（扫掠型长线）：保持原位，由路由层处理
            if not fixed:
                # 标注避让失败必须可见（2026-11-05）：这里"保持原位"意味着
                # 文字区被规划线穿过，图面上是"线压字"。路由层只能避免新增
                # 线穿过，无法搬走文字。
                _note("annot_unresolved",
                      f"{n} 的标注在 4 轮候选扫描内无可用位置，保持原位等待路由层避让")
        if not changed:
            break

        # 收敛复查（2026-09-29）：前面轮次留下的 annot 偏移（幽灵路径
        # 时代 / 元件被后续 pass 挪动后）若已无必要 —— 默认位无线穿、
        # 无互压 —— 就收回默认位。避免"文字离符号很远"的漂移残留
        #（CE_FM_Amp_AGENT R1 实测：文字漂到符号左上 3 格外）。
        for n in names:
            p = placed[n]
            old = p.get("annot") or (0.0, 0.0)
            if old == (0.0, 0.0) or p.get("_annot_pinned"):
                continue
            z_default = _zone_of(n, (-old[0], -old[1]))
            # 软冲突豁免与避让一致:水平段穿竖放文字区不算阻回收的硬冲突
            _hard = [s for s in plan_segs if _hard_seg_hit(s[0], s[1],
                                                           z_default, n)]
            _soft = [s for s in plan_segs if _seg_hits(s[0], s[1],
                                                       z_default)]
            if _hard or any(abs(s[0][1] - s[1][1]) >= 1e-9
                            for s in _soft):
                continue
            if any(m != n and _zone_of(m)
                   and _zones_overlap(z_default, _zone_of(m)) for m in names):
                continue
            p["annot"] = (0.0, 0.0)

    # 7) 输出规范化后的端口角度（build_schematic 在实例未给 angle 时应用；
    #    角度已在摆放前参与引脚坐标计算，位置与朝向一致）
    for n, a in resolved_angle.items():
        if n in placed:
            placed[n]["angle"] = a
    return placed


def _pin_points(name, specs, p, placed):
    """该实例全部引脚的绝对坐标（端点符号豁免的唯一判据，2026-10-14）。

    端点豁免不能靠 bbox 猜引脚位置：R/L 的引脚画在体内（±0.06875），
    FET 的 gate 在原点、drain/source 在 (0.5,±0.5)，而真实符号体到 0.575。
    必须用引脚档案 + 实例角度算出来。
    """
    if name not in specs:
        return ()
    spec = specs[str(name)]
    ang = p.get("angle")
    if ang is None:
        ang = int(spec.get("angle") or 0)
    offs = _AUTO_PIN_OFFS.get(_master_short(spec["master"]),
                              _AUTO_PIN_OFFS_DEFAULT)
    out = []
    for _lbl, (dx, dy) in offs.items():
        rx, ry = _rot_off(dx, dy, int(ang or 0))
        out.append((round(p["x"] + rx, 6), round(p["y"] + ry, 6)))
    return tuple(out)


def plan_wire_routes(instances, connections, placed):
    """网络级走线计划（2026-09-29 用户规则 2）:返回 {连接索引: 折点列表}。

    规则:
    * 先按电气网络规划节点与共享线段 —— 同一 junction 向左/向右的出线在
      同一直线上(共线),第三方向形成清晰的 T 形分支;同一节点不得拉出两条
      表达同一分流关系的平行线。实现:同 net 的拐点坐标吸附到该 net 已有
      走廊(水平 y / 竖直 x),重叠段表达同电位,由 _wire_connection 的
      同 net 豁免合并成一条线;
    * 每条连线直线或 1 个拐弯;两序(先横后竖/先竖后横)按
      "与同 net 走廊共线 > 不穿其他 net 的引脚点与符号占位 > 总长短"选择;
      两序都被拒时做 2 拐弯走廊偏移(±1/±2/±3),仍不行退回先横后竖,
      由在线 _route_around 兜底;
    * 符号占位用 _rough_box 保守矩形(与在线 inst.bbox 判定同规则:
      _segment_hits_box strict 豁免端点符号与引脚伸出段)。
    """
    specs = {str(s["name"]): s for s in instances}

    def pin_xy(name, lbl):
        p = placed[str(name)]
        ang = p.get("angle")
        if ang is None:
            ang = int(specs[str(name)].get("angle") or 0)
        o = _AUTO_PIN_OFFS.get(_master_short(specs[str(name)]["master"]),
                               _AUTO_PIN_OFFS_DEFAULT)
        dx, dy = _rot_off(*o.get(str(lbl), (0.0, 0.0)), int(ang or 0))
        return (round(p["x"] + dx, 6), round(p["y"] + dy, 6))

    # 电气 net:并查集(连接引脚对 union)
    parent = {}

    def find(k):
        while parent.get(k, k) != k:
            parent[k] = parent.get(parent[k], parent[k])
            k = parent[k]
        return k

    conns = []
    for i, conn in enumerate(connections or []):
        a, b = conn.get("a"), conn.get("b")
        if not (isinstance(a, (list, tuple)) and isinstance(b, (list, tuple))):
            continue
        ka = (str(a[0]), str(a[1]))
        kb = (str(b[0]), str(b[1]))
        ra, rb = find(ka), find(kb)
        if ra != rb:
            parent[rb] = ra
        conns.append((i, ka, kb))

    def net_tag(k):
        r = find(k)
        return f"{r[0]}.{r[1]}"

    # 引脚点(带 net)与符号占位
    pin_pts = []
    for _i, ka, kb in conns:
        r = net_tag(ka)
        pin_pts.append((*pin_xy(*ka), r))
        pin_pts.append((*pin_xy(*kb), r))
    boxes = []
    pin_sym = set()
    for n, p in placed.items():
        if str(n) not in specs:
            continue
        m = _master_short(specs[str(n)]["master"])
        if m in _AUTO_GND_MASTERS:
            boxes.append((str(n), (p["x"] - 0.2, p["y"] - 0.5,
                                   p["x"] + 0.5, p["y"] + 0.2),
                          _pin_points(n, specs, p, placed)))
            continue
        boxes.append((str(n), _symbol_keepout(specs[str(n)], p),
                      _pin_points(n, specs, p, placed)))

    hy = {}   # net tag -> 共享水平走廊 y 集合
    vx = {}   # net tag -> 共享竖直走廊 x 集合
    out = {}   # 连接索引 -> (折点列表, net 标签)
    planned = []   # 已规划折线 [(net 标签, pts)] —— 跨网交叉检查用

    def seg_hits_sym(seg, endpoints_syms):
        a, b = seg
        for entry in boxes:
            n, box = entry[0], entry[1]
            pins = entry[2] if len(entry) > 2 else None
            strict = n in endpoints_syms
            if not _segment_hits_box(a, b, box, strict=strict, pins=pins):
                continue
            # 线段恰好穿过该符号自身引脚点（同网络）= 合法引脚搭接
            #（T 结打在引脚上）—— 五路直通臂的直线穿过 A2.1 引脚
            # 被粗占位盒拦截的误杀由此解除（2026-09-30 R13）
            if _seg_through_own_pin(a, b, n):
                continue
            return True
        return False

    def _seg_through_own_pin(a, b, n):
        spec = specs.get(n)
        if spec is None:
            return False
        p = placed.get(n)
        if p is None:
            return False
        o = _AUTO_PIN_OFFS.get(_master_short(spec["master"]),
                               _AUTO_PIN_OFFS_DEFAULT)
        ang = int(p.get("angle") or spec.get("angle") or 0)
        for _l, (dx, dy) in o.items():
            rx, ry = _rot_off(dx, dy, ang)
            px, py = p["x"] + rx, p["y"] + ry
            on = (abs(a[0] - b[0]) < 1e-9
                  and abs(px - a[0]) < 1e-6
                  and min(a[1], b[1]) - 1e-6 <= py <= max(a[1], b[1]) + 1e-6)                 or (abs(a[1] - b[1]) < 1e-9
                    and abs(py - a[1]) < 1e-6
                    and min(a[0], b[0]) - 1e-6 <= px <= max(a[0], b[0]) + 1e-6)
            if on:
                return True
        return False

    def plan_one(pa, pb, tag, end_syms):
        def segs(wp):
            pts = [pa] + list(wp) + [pb]
            return list(zip(pts, pts[1:]))

        def blocked(wp):
            all_pts = [pa] + list(wp) + [pb]
            last_k = len(all_pts) - 2
            for k, s in enumerate(zip(all_pts, all_pts[1:])):
                # 跨网交叉:不同电气网络的规划线不得交叉/重叠/触点
                #（同一节点拉出平行线或十字交叉都是用户明令禁止的;
                #  离线不查的话在线 _route_clear 会拒,布线整体失败）
                for otag, opts in planned:
                    if otag == tag:
                        continue
                    o_ends = {opts[0], opts[-1]}
                    if any(_segment_hits_route(s[0], s[1], c, d,
                                               {pa, pb}, o_ends)
                           for c, d in zip(opts, opts[1:])):
                        return True
                for (px, py, pn) in pin_pts:
                    if pn == tag:
                        continue
                    x1, y1 = s[0]
                    x2, y2 = s[1]
                    if abs(y1 - y2) < 1e-9:
                        if abs(py - y1) < 1e-9 and \
                                min(x1, x2) - 1e-9 <= px <= max(x1, x2) + 1e-9:
                            return True
                    elif abs(x1 - x2) < 1e-9:
                        if abs(px - x1) < 1e-9 and \
                                min(y1, y2) - 1e-9 <= py <= max(y1, y2) + 1e-9:
                            return True
                # 端点符号豁免只给"真正压在引脚上"的首末段 —— 中间段的
                # 途经点落在符号盒内部时不得触发引脚体内豁免（否则沿符号
                # 边绕行的折线会在体内布点、整段放行，2026-09-29 实测）
                syms = end_syms if k in (0, last_k) else set()
                if seg_hits_sym(s, syms):
                    return True
            return False

        # 共线直连也要过完整检查 —— 两脚件首尾同轴时，直线会穿过同轴
        # 第三个件的符号体（支线耦合器 TLh1.2→TLh2.1 直线穿 TLh2 体，
        # 2026-09-29 实测）；被挡则落到下方两序/偏移候选。
        if abs(pa[0] - pb[0]) < 1e-9 or abs(pa[1] - pb[1]) < 1e-9:
            if not blocked([]):
                return []

        def score(wp):
            s = 0
            for s1, s2 in segs(wp):
                if abs(s1[1] - s2[1]) < 1e-9 and \
                        round(s1[1], 6) in hy.get(tag, ()):
                    s -= 10
                if abs(s1[0] - s2[0]) < 1e-9 and \
                        round(s1[0], 6) in vx.get(tag, ()):
                    s -= 10
            length = sum(abs(s1[0] - s2[0]) + abs(s1[1] - s2[1])
                         for s1, s2 in segs(wp))
            return (s, length)

        cands = [[(pb[0], pa[1])], [(pa[0], pb[1])]]
        good = [c for c in cands if not blocked(c)]
        if good:
            return min(good, key=score)
        # 2 拐弯走廊偏移:端点邻域 + 符号边距列(障碍两侧的通道,
        # 与在线 _route_around 的 margin 网格同源 —— 目标列被 y 走廊
        # 挡死时,从障碍外侧下探再横进是唯一无交叉路径)
        xs_try = [pa[0] + off for off in (1.0, -1.0, 2.0, -2.0, 3.0, -3.0)]
        y0, y1 = sorted((pa[1], pb[1]))
        for _entry in boxes:
            box = _entry[1]
            if box[1] < y1 and box[3] > y0:
                xs_try.extend((box[0] - 0.25, box[2] + 0.25))
        ys_try = [pa[1] + off for off in (1.0, -1.0, 2.0, -2.0, 3.0, -3.0)]
        for _entry in boxes:
            box = _entry[1]
            if box[0] < max(pa[0], pb[0]) and box[2] > min(pa[0], pb[0]):
                ys_try.extend((box[1] - 0.25, box[3] + 0.25))
        for c in ([(pa[0], yk), (pb[0], yk)] for yk in ys_try):
            if not blocked(c):
                return c
        for c in ([(xk, pa[1]), (xk, pb[1])] for xk in xs_try):
            if not blocked(c):
                return c
        # 全候选被拒（环形/密集拓扑）—— 盲选 cands[0] 会横穿符号
        # （支线耦合器 3 项已知问题根源）。改为罚分选优：收集全部
        # 候选（含被拒的），按"跨网引脚命中数 + 符号穿越数 + 跨网
        # 规划线交叉数"升序、长度次序取最小 —— 退化路线至少是
        # 违规最少的，在线 _route_clear 仍会拒并在真几何上重寻。
        def _penalty(wp):
            pts_all = [pa] + list(wp) + [pb]
            pen = 0.0
            for s1, s2 in zip(pts_all, pts_all[1:]):
                for (px, py, pn2) in pin_pts:
                    if pn2 == tag:
                        continue
                    if abs(s1[1] - s2[1]) < 1e-9:
                        if abs(py - s1[1]) < 1e-9 and                                 min(s1[0], s2[0]) - 1e-9 <= px <=                                 max(s1[0], s2[0]) + 1e-9:
                            pen += 10
                    elif abs(s1[0] - s2[0]) < 1e-9:
                        if abs(px - s1[0]) < 1e-9 and                                 min(s1[1], s2[1]) - 1e-9 <= py <=                                 max(s1[1], s2[1]) + 1e-9:
                            pen += 10
                for n2, box, *rest in boxes:
                    pins2 = rest[0] if rest else None
                    strict = n2 in {ka[0], kb[0]}
                    if _segment_hits_box(s1, s2, box, strict=strict, pins=pins2):
                        pen += 5 if not strict else 2
                # 跨网规划线交叉（上方注释承诺的第三项，2026-10-12 补实现）：
                # 已规划折线是后续在线布线的硬约束，罚分若不统计它，会把
                # "必然被在线 _route_clear 拒绝"的候选选出来（FM_MURATA 里
                # R1->CB 的折点因此交叉发射极走廊，触发整图失败链）。
                for otag, opts in planned:
                    if otag == tag:
                        continue
                    o_ends = {opts[0], opts[-1]}
                    if any(_segment_hits_route(s1, s2, c, e2, {pa, pb}, o_ends)
                           for c, e2 in zip(opts, opts[1:])):
                        pen += 8
            pen += sum(abs(s1[0] - s2[0]) + abs(s1[1] - s2[1])
                       for s1, s2 in zip(pts_all, pts_all[1:])) * 0.01
            return pen

        all_c = []
        seen_c = set()
        for wp_c in (cands + [[(pb[0], yk)] and [(pa[0], yk), (pb[0], yk)]
                              for yk in ys_try]
                     + [[(xk, pa[1]), (xk, pb[1])] for xk in xs_try]):
            key = tuple(map(tuple, wp_c))
            if key not in seen_c:
                seen_c.add(key)
                all_c.append(wp_c)
        best = min(all_c, key=_penalty)
        return best

    for i, ka, kb in conns:
        tag = net_tag(ka)
        pa, pb = pin_xy(*ka), pin_xy(*kb)
        end_syms = {ka[0], kb[0]}
        wp = plan_one(pa, pb, tag, end_syms)
        pts = [pa] + [tuple(w) for w in wp] + [pb]
        planned.append((tag, pts))
        out[i] = ([tuple(w) for w in wp], tag, [])
        for s1, s2 in zip(pts, pts[1:]):
            if abs(s1[1] - s2[1]) < 1e-9:
                hy.setdefault(tag, set()).add(round(s1[1], 6))
            elif abs(s1[0] - s2[0]) < 1e-9:
                vx.setdefault(tag, set()).add(round(s1[0], 6))

    # T 形分支顶点化(2026-09-29 用户规则 2):同 net 后画的分支端点落在
    # 母线段中部时,把该点插入母线折点 —— ADS 导线在段中部搭接的电气
    # 连通未定义,顶点化后变成端点对端点的清晰 T(保存后门禁实测拒收
    # 段中部搭接,CB_FM_Amp_AGENT (11.6,0)/(12.25,0) 三处)。
    def _split_pass():
        changed = False
        items = list(out.items())
        for idx_a, (wp_a, tag_a, _sk) in items:
            if not wp_a:
                continue
            ka = conns_map[idx_a]
            pa = pin_xy(*ka[1])
            pb = pin_xy(*ka[2])
            pts_a = [pa] + list(wp_a) + [pb]
            # 其他同 net 折线的全部顶点(引脚端点+拐点)——拐点搭母线
            # 中部同样无定义(RLOAD 从母线右段下探的 T 形,实测 (12.25,0))
            for idx_b, (wp_b, tag_b, _sk2) in items:
                if idx_b == idx_a or tag_b != tag_a or wp_b is None:
                    continue
                kb = conns_map[idx_b]
                vb = [pin_xy(*kb[1])] + list(wp_b) + [pin_xy(*kb[2])]
                for e in vb:
                    for k in range(len(pts_a) - 1):
                        s1, s2 = pts_a[k], pts_a[k + 1]
                        if e in (s1, s2):
                            continue
                        on = ((abs(s1[1] - s2[1]) < 1e-9
                               and abs(e[1] - s1[1]) < 1e-9
                               and min(s1[0], s2[0]) < e[0] < max(s1[0], s2[0]))
                              or (abs(s1[0] - s2[0]) < 1e-9
                                  and abs(e[0] - s1[0]) < 1e-9
                                  and min(s1[1], s2[1]) < e[1] < max(s1[1], s2[1])))
                        if on:
                            pts_a.insert(k + 1, e)
                            changed = True
            out[idx_a] = (pts_a[1:-1], tag_a, _sk)
        return changed

    conns_map = {i: (i, ka, kb) for i, ka, kb in conns}

    for _ in range(3):   # 一个分支点可能引发链式再分裂
        if not _split_pass():
            break
    # 同 net 重合段消除(2026-09-29 CE_FM_Amp 实测):同一 hub 的多条
    # 连接各自从引脚画到 hub,共享的走廊段会被逐条 add_wire 画成
    # 完全重合的多根导线(几何门禁"重复重合线段"硬拦截)。按计划顺序
    # 消重:路径里与已画段完全重合的段记入 _skip_segs(绘制时跳过、
    # 网络绑定保留);整条全重合才标记 _bind_only。
    _drawn = []   # [(tag, pts)] 已确认要画的折线
    # 同网最长路径先画（R20）：手工参考图的形态是"一条长线 + 引脚上的
    # T 搭"—— 最长连接整条画出，短连接路径被包含 → 整条 bind_only。
    # 旧的按计划顺序画会先画短段、长段再叠上去（三根共线重叠线，
    # 输出行实测）。段数降序 = 折线优先。
    _conn_order = sorted(
        [i for i, ka, kb in conns if out[i][0] is not None],
        key=lambda i: -len(out[i][0] or []))
    _conns_map_by_i = {i: (i, ka, kb) for i, ka, kb in conns}
    for i in _conn_order:
        _ka, _kb = _conns_map_by_i[i][1], _conns_map_by_i[i][2]
        wp, tag, _skip0 = out[i]
        ka, kb = _ka, _kb
        pts = [pin_xy(*ka)] + list(wp) + [pin_xy(*kb)]

        def _seg_dup(seg):
            for _tag2, pts2 in _drawn:
                if tag != _tag2:
                    continue
                for c, d in zip(pts2, pts2[1:]):
                    if (abs(seg[0][0] - c[0]) < 1e-9
                            and abs(seg[0][1] - c[1]) < 1e-9
                            and abs(seg[1][0] - d[0]) < 1e-9
                            and abs(seg[1][1] - d[1]) < 1e-9) or \
                            (abs(seg[0][0] - d[0]) < 1e-9
                             and abs(seg[0][1] - d[1]) < 1e-9
                             and abs(seg[1][0] - c[0]) < 1e-9
                             and abs(seg[1][1] - c[1]) < 1e-9):
                        return True
                    # 包含关系:本段与已画段共线、且整段落在已画段内部
                    # —— 同一节点两同向出线的根因(Q1.c 的 T 下短段 vs
                    # 主线长段,2026-09-29 CE 实测),短段跳过、由长线
                    # 顶点化表达同一分流
                    (x1, y1), (x2, y2) = seg
                    if abs(y1 - y2) < 1e-9 and abs(c[1] - d[1]) < 1e-9 \
                            and abs(y1 - c[1]) < 1e-9:
                        lo1, hi1 = sorted((x1, x2))
                        lo2, hi2 = sorted((c[0], d[0]))
                        if lo2 - 1e-9 <= lo1 and hi1 <= hi2 + 1e-9:
                            return True
                    if abs(x1 - x2) < 1e-9 and abs(c[0] - d[0]) < 1e-9 \
                            and abs(x1 - c[0]) < 1e-9:
                        lo1, hi1 = sorted((y1, y2))
                        lo2, hi2 = sorted((c[1], d[1]))
                        if lo2 - 1e-9 <= lo1 and hi1 <= hi2 + 1e-9:
                            return True
            return False

        skip_flags = [_seg_dup((a, b)) for a, b in zip(pts, pts[1:])]
        if all(skip_flags):
            out[i] = (None, tag, [])   # 整条已被画过:仅绑定网络
        elif any(skip_flags):
            out[i] = ([tuple(w) for w in wp], tag, skip_flags)
        _drawn.append((tag, pts))

    return out


def _symbol_keepout(spec, p):
    """规划期的符号占位盒（与保存后真实 bbox 同源）。

    2026-10-14：`_rough_box_public` 过去只按**引脚包围盒**推算，于是避障盒
    比真实符号体小 —— FET 引脚只到 x=0.5、真实体到 x=0.575（实测见
    `_SYMBOL_BBOX`）。规划在 x=6.25 画竖线时落在 0.5..0.575 这条差里，
    规划判合法、保存后 `_geometry_report` 用真实 bbox 判"穿过 DEVICE_CORE"。
    **两套判据不同源是这次真实失败的根因。**

    现在优先用实测的 `_SYMBOL_BBOX`（按 master 短名 + 实例角度旋转），
    未实测的 master 退回引脚包围盒 + 保守余量 —— 保证是真实符号体的**超集**，
    宁可规划时多让一点，也不能让"规划合法、保存后非法"再发生。
    """
    x, y = float(p["x"]), float(p["y"])
    ang = int(p.get("angle") or spec.get("angle") or 0)
    m = _master_short(str(spec["master"]))
    measured = _SYMBOL_BBOX.get(m)
    if measured is not None:
        xs, ys = [], []
        for cx, cy in ((measured[0], measured[1]), (measured[2], measured[1]),
                       (measured[2], measured[3]), (measured[0], measured[3])):
            rx, ry = _rot_off(cx, cy, ang)
            xs.append(x + rx)
            ys.append(y + ry)
        # 再外扩一点余量：实测 bbox 只到符号**可见轮廓**，导线的粗细与
        # 标注可能还会外溢。留出 wire_clearance 量级的安全带。
        pad = _SYMBOL_KEEPOUT_PAD
        return (min(xs) - pad, min(ys) - pad, max(xs) + pad, max(ys) + pad)
    return _rough_box_public(spec, p)


def _rough_box_public(spec, p):
    """placed 实例的保守占位矩形(布局/走线计划共用的符号 box 近似)。

    竖放件窄高、横放件扁宽、多端件（三端管）用旋转后的引脚包围盒
    （零内边距，引脚保持在盒边上 —— 外扩 ±0.5/0.65 会把引脚全部圈进
    "体内"，触发 _segment_hits_box 的引脚体内豁免，沿符号边缘滑行或
    穿体的走线计划全被放行；BFR106 实测三脚全在真 bbox 边缘）；
    GND 由调用方特判。在线真 bbox 由 _symbol_boxes 提供,两者规则一致
    (strict 豁免语义相同)。"""
    x, y = float(p["x"]), float(p["y"])
    m = _master_short(str(spec["master"]))
    o = _AUTO_PIN_OFFS.get(m, _AUTO_PIN_OFFS_DEFAULT)
    if len(o) >= 3:
        xs, ys = [], []
        for _l, (dx, dy) in o.items():
            rx, ry = _rot_off(dx, dy, int(p.get("angle") or
                                          spec.get("angle") or 0))
            xs.append(x + rx)
            ys.append(y + ry)
        return (min(xs), min(ys), max(xs), max(ys))
    la, lb = _AUTO_AXIS_LABELS.get(m, ("1", "2"))
    ax = _rot_off(o.get(lb, (1.0, 0.0))[0] - o.get(la, (0.0, 0.0))[0],
                  o.get(lb, (1.0, 0.0))[1] - o.get(la, (0.0, 0.0))[1],
                  int(p.get("angle") or spec.get("angle") or 0))
    if abs(ax[1]) > abs(ax[0]):
        lo, hi = min(y, y + ax[1]), max(y, y + ax[1])
        return (x - 0.35, lo - 0.15, x + 0.35, hi + 0.15)
    lo, hi = min(x, x + ax[0]), max(x, x + ax[0])
    return (lo - 0.15, y - 0.45, hi + 0.15, y + 0.45)


def _ensure_cell_view(ws, library: str, cell: str, view: str) -> dict:
    """确保 lib:cell:view 存在；不存在就创建（cell 也没有就先建 cell）。"""
    try:
        probe = _open_design(library, cell, view, write=False)
        _close_design(probe)
        return {"created": False}
    except Exception:  # noqa: BLE001 — 打不开就按"需要创建"处理
        pass
    de = _de()
    try:
        lib_obj = de.get_open_library(library)
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"找不到库 {library}（无法创建 cell）：{e}")
    try:
        cell_obj = lib_obj.cell(str(cell))
    except Exception:  # noqa: BLE001
        cell_obj = None
    created_cell = False
    if cell_obj is None:
        cell_obj = lib_obj.create_cell(str(cell))
        created_cell = True
    try:
        cell_obj.create_view(str(view), str(view))
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(
            f"创建 {library}:{cell}:{view} 失败"
            f"（cell {'新建' if created_cell else '已存在'}）: {e}")
    return {"created": True}


def create_component_symbol(args: dict, ctx=None) -> dict:
    """从**已建好的子电路原理图**生成真实 ADS symbol 视图（可放置元件）。

    数据来源必须是 ADS 自己读到的原理图端子（不是调用方声明）：
    先用 db_uu 打开 schematic 只读，读回 numbered Terms；再用官方
    ``db_uu.create_symbol`` + ``keysight.ads.de.experimental.generate_symbol``
    按端子生成符号体与引脚，保存后只读复核 symbol 的引脚编号与名字。

    返回体如实区分：
    * ``symbol_created``：本次是否新建了 symbol 视图；
    * ``pins``：symbol 里真实读到的引脚（编号/名字）；
    * ``problems``：任何一步失败都进这里并整体判失败 —— 不把"生成了文件"
      当作"元件可用"。
    """
    import ads_ops  # noqa: F401 — 保持与同模块其它工具相同的延迟导入习惯

    library = str(args.get("library") or "").strip()
    cell = str(args.get("cell") or "").strip()
    if not library or not cell:
        raise RuntimeError("必须给出 library 与 cell")
    if not _TECH_NAME_RE.fullmatch(library) or not _TECH_NAME_RE.fullmatch(cell):
        raise RuntimeError("library/cell 必须是合法 ADS 名称（字母开头，字母数字下划线）")
    symbol_view = str(args.get("symbol_view") or "symbol").strip() or "symbol"
    replace = bool(args.get("replace"))

    ws = _require_workspace()
    db_uu = _db_uu()

    # ---- 1) 读原理图端子（只读）----------------------------------------
    schematic = _open_design(library, cell, "schematic", write=False)
    try:
        terms = list(getattr(schematic, "terms", None) or [])
        pins = []
        for term in terms:
            number = int(getattr(term, "number", 0) or 0)
            name = str(getattr(term, "name", "") or "")
            if number <= 0:
                continue
            pins.append({"num": number, "terminal": name, "role": name})
        pins.sort(key=lambda p: p["num"])
        if not pins:
            raise RuntimeError(
                f"{library}:{cell}:schematic 没有任何编号端子（Term）；"
                "不能生成 symbol —— 元件引脚必须先在原理图里定义为 Term")
    finally:
        _close_design(schematic)

    # ---- 2) 创建/复用 symbol 视图 ---------------------------------------
    symbol_name = f"{library}:{cell}:{symbol_view}"
    symbol_created = False
    view_exists = True
    try:
        probe = db_uu.open_design(symbol_name, mode=_design_mode(False))
        _close_design(probe)
    except Exception:  # noqa: BLE001 — 打不开即视为不存在（与 _ensure_cell_view 同口径）
        view_exists = False
    if view_exists and not replace:
        raise RuntimeError(
            f"{symbol_name} 已存在；为避免覆盖已有符号，请显式 replace=True")
    if not view_exists:
        db_uu.create_symbol((library, cell, symbol_view))
        symbol_created = True

    # ---- 3) 用官发生成器按原理图端子生成符号 -----------------------------
    try:
        from keysight.ads.de.experimental.generate_symbol import SymbolGenerator
    except Exception as exc:  # noqa: BLE001 — 旧版/裁剪安装可能没有该实验模块
        raise RuntimeError(
            "当前 ADS 安装没有 keysight.ads.de.experimental.generate_symbol，"
            "无法程序化生成 symbol 视图；可手工在 ADS 里从原理图创建 symbol，"
            f"或升级到提供该模块的版本（{type(exc).__name__}: {exc}）") from exc

    source = _open_design(library, cell, "schematic", write=False)
    symbol = db_uu.open_design(symbol_name, mode=_design_mode(True))
    try:
        generator = SymbolGenerator(symbol, source, float(args.get("lead_len") or 0.1),
                                    float(args.get("lead_spacing") or 0.1))
        generator.should_replace = bool(replace)
        generator.is_dual_symbol_type = False
        generator.generate_symbol()
        symbol.save_design()
    finally:
        _close_design(symbol)
        _close_design(source)

    # ==== 5) 只读复核：真实 symbol 引脚 ----------------------------------
    problems = []
    read_back = []
    check = db_uu.open_design(symbol_name, mode=_design_mode(False))
    try:
        # symbol 视图的引脚挂在 Term 上，必须用 PinIter(term) 枚举 ——
        # 实测 Design 没有 pins/get_pin_iter；term 无 pin 时 PinIter 为空。
        for term in list(getattr(check, "terms", None) or []):
            number = int(getattr(term, "number", 0) or 0)
            if number <= 0:
                continue
            try:
                n_pins = len(list(db_uu.PinIter(term)))
            except Exception:  # noqa: BLE001
                n_pins = 0
            read_back.append({"num": number,
                              "terminal": str(getattr(term, "name", "") or ""),
                              "pin_figures": n_pins})
        read_back.sort(key=lambda p: p["num"])
    except Exception as exc:  # noqa: BLE001
        problems.append(f"symbol 只读复核失败：{type(exc).__name__}: {exc}")
    finally:
        _close_design(check)
    expected_nums = [p["num"] for p in pins]
    actual_nums = [p["num"] for p in read_back]
    if expected_nums != actual_nums:
        problems.append(f"symbol 引脚编号与原理图端子不一致："
                        f"原理图 {expected_nums} vs symbol {actual_nums}")
    no_fig = [p["num"] for p in read_back if not p.get("pin_figures")]
    if no_fig:
        problems.append(f"symbol 引脚缺少 pin 图形（无法放置连线）：{no_fig}")
    return {"ok": not problems, "design": symbol_name,
            "library": library, "cell": cell, "symbol_view": symbol_view,
            "symbol_created": symbol_created, "replaced": view_exists and replace,
            "pins": read_back, "schematic_terms": pins,
            "problems": problems, "workspace": str(getattr(ws, "path", "") or ""),
            "note": ("symbol 视图已生成并读回核对。" if not problems else
                     "symbol 生成或复核未通过，不能当作可放置元件。")}


def _gnd_normalized_angles(instances, connections):
    specs = {str(s["name"]): s for s in instances}
    out = {}
    gnd_names = {n for n, s in specs.items()
                 if _master_short(str(s["master"])) in _AUTO_GND_MASTERS}
    if not gnd_names:
        return out
    for conn in connections or []:
        a, b = conn.get("a"), conn.get("b")
        if not (isinstance(a, (list, tuple)) and isinstance(b, (list, tuple))):
            continue
        na, nb = str(a[0]), str(b[0])
        if na == nb:
            continue
        for gnd, other, lbl in ((na, nb, str(b[1])), (nb, na, str(a[1]))):
            if gnd not in gnd_names or other not in specs:
                continue
            os_ = specs[other]
            po = _rot_off(*_AUTO_PIN_OFFS.get(
                _master_short(str(os_["master"])),
                _AUTO_PIN_OFFS_DEFAULT).get(lbl, (0.0, 0.0)),
                int(os_.get("angle") or 0))
            px = float(os_["x"]) + po[0]
            py = float(os_["y"]) + po[1]
            dx = float(specs[gnd]["x"]) - px
            dy = float(specs[gnd]["y"]) - py
            if abs(dy) >= abs(dx):
                out[gnd] = 90 if dy > 1e-9 else 270
            else:
                out[gnd] = 0 if dx > 1e-9 else 180
            break
    for n in gnd_names:
        out.setdefault(n, 270)
    return out


def _add_term_anchors(design, anchors: list) -> list:
    """把指定实例引脚提升为命名编号端子（子电路对外引脚）。

    ``anchors`` 每项：``{name, number, instance, pin}``。实现要点：

    * 端子挂在**该引脚已有的网络**上（不新建网络、不改连通性）；
    * 同一设计里必须统一"按编号连接"（ADS 实测约束：一个按名连接就全部
      要按名连接），这里一律用 add_numbered_term；
    * 读回实际端子编号/名称并如实返回，失败直接抛错由调用方整体回滚。
    """
    by_name = {}
    for inst in list(design.instances or []):
        by_name.setdefault(_inst_name(inst), inst)
    db_uu = _db_uu()   # 模块级名是 _db_uu()，不是 db_uu
    created = []
    for spec in anchors:
        name = str(spec.get("name") or "").strip()
        number = int(spec.get("number") or 0)
        inst_name = str(spec.get("instance") or "").strip()
        pin_no = int(spec.get("pin") or 0)
        if not name or number <= 0 or not inst_name or pin_no <= 0:
            raise RuntimeError(f"term_anchors 项不完整: {spec!r}")
        inst = by_name.get(inst_name)
        if inst is None:
            raise RuntimeError(f"term_anchor 指定的实例不存在: {inst_name}")
        # 引脚编号要读 InstPin.inst_term.term_number（_pin_label 已封装这一步）。
        # 实测（ADS 2027）：InstPin 本身没有 term_number/pin_number 属性 ——
        # 直接 getattr(pin, "term_number") 恒为 None，会永远找不到引脚。
        try:
            pin = _find_pin_on(inst, pin_no)
        except KeyError as exc:
            raise RuntimeError(f"term_anchor {name}: {exc}") from exc
        net = getattr(pin, "net", None)
        if net is None:
            raise RuntimeError(f"{inst_name}.{pin_no} 没有网络，无法建端子 {name}")
        term = design.add_numbered_term(net, name, number)
        # **逻辑端子必须带 pin 图形**：实测（ADS 2027）add_numbered_term 只建
        # 端子，PinIter(term) 为空；而 Generate Symbol 依赖 term 的 pin 才能
        # 生成符号引脚（否则 symbol 只有图形、没有引脚，无法放置连线）。
        # 引脚图形放在原实例引脚位置，方向取该引脚方向。
        try:
            loc = getattr(pin, "snap_point", None)
            if loc is None:
                loc_xy = (0.0, 0.0)
            elif hasattr(loc, "x") and hasattr(loc, "y"):
                # 实测返回 PointF：只有 x/y 属性，不可下标（getattr 的默认参数
                # 会被立即求值，loc[0] 会先抛 TypeError —— 必须分成两个分支）。
                loc_xy = (float(loc.x), float(loc.y))
            else:
                loc_xy = (float(loc[0]), float(loc[1]))
            angle = float(getattr(pin, "angle", 0.0) or 0.0)
            # 用 add_dot_for_pin 生成 **pin 图层上的点形状**：它也是合法
            # PinFig，但不会像 add_pin_fig_for_term_type 那样创建一个
            # 带 bbox 的实例（实测那种实例会压在元件符号上，让保存后的
            # 几何门禁把正常导线判成"穿过符号"）。
            fig = design.add_dot_for_pin(loc_xy)
            design.add_pin(term, fig, angle=angle)
        except Exception as exc:  # noqa: BLE001 — 建不出 pin 就必须整体失败
            raise RuntimeError(
                f"端子 {name} 的 pin 图形创建失败（symbol 生成依赖它）："
                f"{type(exc).__name__}: {exc}") from exc
        created.append({"name": name, "number": number,
                        "instance": inst_name, "pin": pin_no,
                        "pin_figure": True,
                        "read_back_name": str(getattr(term, "name", "") or name)})
    return created


def _netlist_gate(netlist_text: str, instances: list, connections: list,
                  design_ref: str, backup: dict, gen_error: str = "",
                  ignore_names=()):
    """保存后网表逐引脚等价核对。返回 (problems, netlist_equiv)。

    三种情形都必须拦下、不得当成功（2026-09-30 建图验收可信度轮）：
    * 网表没拿到 —— generate_netlist 抛异常（gen_error）或返回空：
      核对无从进行，"没核过"不等于"核过没问题"，按失败处理；
    * 核对过程本身抛异常：核对没跑完，同样不放行；
    * 划分比对 / 元件参数比对发现差异：原有失败路径。
    每条问题都带设计引用与写入前备份位置，拿到错误即可定位回滚点。
    """
    ctx = ("设计 %s；写入前备份: %s"
           % (design_ref, backup.get("path") or backup.get("note") or "（无）"))
    if not netlist_text:
        reason = gen_error or "generate_netlist 返回空网表"
        equiv = {"ok": None, "diffs": [reason], "n_components": 0}
        return ([f"网表未生成，逐引脚等价核对未完成，不能确认电气拓扑："
                 f"{reason}（{ctx}）"], equiv)
    import netlist_check as _nc
    try:
        _ok, _diffs, _parsed = _nc.check_netlist_equivalence(
            netlist_text, instances, connections, ignore_names=ignore_names)
        _cdiffs = _nc.check_components(netlist_text, instances)
    except Exception as e:  # noqa: BLE001 — 核对崩溃必须拦，不能静默当通过
        equiv = {"ok": None,
                 "diffs": [f"等价核对异常: {type(e).__name__}: {e}"],
                 "n_components": 0}
        return ([f"网表等价核对未完成（核对过程异常，不能当通过）："
                 f"{type(e).__name__}: {e}（{ctx}）"], equiv)
    equiv = {"ok": _ok and not _cdiffs, "diffs": _diffs,
             "component_diffs": _cdiffs, "n_components": len(_parsed)}
    problems = []
    if _diffs:
        problems.append(schematic_rules.format_violation(
            "R-23", "网表级电气等价失败（引脚划分比对）：\n- "
                        + "\n- ".join(_diffs[:12]) + f"（{ctx}）"))
    if _cdiffs:
        problems.append(schematic_rules.format_violation(
            "R-23", "网表元件/参数核对失败：\n- "
                        + "\n- ".join(_cdiffs[:12]) + f"（{ctx}）"))
    return problems, equiv


def build_schematic(args: dict, ctx=None) -> dict:
    """一次性建图：放元件 + 设参数 + 连线 + 保存 + 只读复核 + 连通核对。

    保存前失败不会落盘；保存后只读复核失败时磁盘可能已有本次改动，
    因此始终在写入前备份，并阻止继续追加修改。
    """
    library = str(args.get("library") or "").strip()
    cell = str(args.get("cell") or "").strip()
    view = str(args.get("view") or "schematic").strip() or "schematic"
    instances = args.get("instances") or []
    var_spec = args.get("var")
    connections = args.get("connections") or []
    recreate = bool(args.get("recreate"))
    layout_mode = str(args.get("layout") or "").strip().lower()
    if not layout_mode:
        # 缺省入口策略（2026-09-30）：调用方完全没给 layout 时——
        #   * 实例清单非空且**全部**未给坐标：自动升到 layout="auto"
        #     （建图指导与工具描述都优先推荐 auto；忘传 layout 不再
        #     报"缺坐标"然后逼模型自拟宽松坐标）；
        #   * 任一实例给了坐标：视为有意手工布置，按 explicit 走
        #     （部分坐标 + auto 混用会把手工位置覆盖掉，必须尊重）。
        #   * 只放 var 不放实例：explicit（VAR 有缺省位）。
        _any_xy = any(isinstance(s, dict) and (s.get("x") is not None
                                               or s.get("y") is not None)
                      for s in instances)
        layout_mode = "auto" if (instances and not _any_xy) else "explicit"
    name = f"{library}:{cell}:{view}"

    if not library or not cell:
        raise RuntimeError("必须给出 library 与 cell")
    for i, spec in enumerate(instances):
        if not isinstance(spec, dict) or not spec.get("master") or not spec.get("name"):
            raise RuntimeError(f"instances[{i}] 缺少 master 或 name: {spec!r}")

    # layout="auto"：坐标交给信号流自动布局（主干一行、分支向下、正交走线）；
    # 实例带不带 x/y 都行，带了也会被覆盖。电气拓扑不受影响。
    # 端口朝向也一并规范化（仅在调用方没给 angle 时）：Term 输入 0/输出 180，
    # TermG 相反（实测其符号体在 origin 右侧、引脚在 origin 上）。
    if layout_mode in ("auto", "flow"):
        # auto 规划按无镜像几何计算引脚；mirror 实例的引脚会翻转到规划
        # 位置之外（实测 rotate-then-flip）——图形规范化剥离（电气不变）
        instances = [{k: v for k, v in s.items() if k != "mirror"}
                     for s in instances]
        instances, connections = _localize_shared_grounds(instances, connections)
        # 布局/走线规划是纯计算，但仍在 ADS 主线程跑（见 layout_report 里的
        # 实测耗时与已知剩余限制：
        # 把它搬出主线程需要把 build_schematic 拆成"规划/应用"两阶段，属
        # 架构改动，本次不做）。这里至少把耗时如实报出来，让"卡了多久、
        # 卡在哪一步"可查，而不是靠用户感觉。
        _layout_t0 = time.monotonic()
        # 布局层降级诊断（2026-11-05）：auto_layout_positions 有 5 个"摆不下就
        # 退回更差方案"的出口。过去它们只 print 到 stderr 或完全不说，用户看到
        # 图面变乱却拿不到可执行解释。这里收集成结构化条目写进 layout_report，
        # 让模型与用户都能看到"退化了、退在哪一步、要不要改清单重摆"。
        _layout_diag = {}
        positions = auto_layout_positions(instances, connections, var_spec,
                                          diag=_layout_diag)
        _layout_ms = (time.monotonic() - _layout_t0) * 1000.0
        layout_report = {"method": "auto（信号流布局）",
                         "n_instances": len(instances),
                         "layout_ms": round(_layout_ms, 1)}
        if _layout_diag.get("degradations"):
            layout_report["degradations"] = _layout_diag["degradations"]
        # 网络级走线计划（2026-09-29 用户规则 2）:先按电气网络规划共享
        # 线段再绘制 —— 同一节点左右出线共线、T 形分支、同 net 走廊豁免
        _wire_t0 = time.monotonic()
        try:
            wire_plan = plan_wire_routes(instances, connections, positions)
            layout_report["wire_ms"] = round((time.monotonic() - _wire_t0) * 1000.0, 1)
        except Exception as plan_err:  # noqa: BLE001 — 计划失败回退在线寻路
            layout_report["wire_ms"] = round((time.monotonic() - _wire_t0) * 1000.0, 1)
            wire_plan = {}
            layout_report["fallback_reason"] = (
                f"网络级走线计划失败，已回退逐条在线寻路: "
                f"{type(plan_err).__name__}: {plan_err}")
            import sys as _sys
            print(f"[build_schematic] 走线计划失败,回退逐条寻路: {plan_err}",
                  file=_sys.stderr)
        new_connections = []
        for i, c in enumerate(connections):
            m = wire_plan.get(i)
            if m:
                if m[0] is None:
                    # 走线计划判定整条路径已被同 net 前序连接画出 ——
                    # 只做网络绑定,不再画线(重复段消除,2026-09-29)
                    c = dict(c, _bind_only=True, _net=m[1])
                else:
                    c = dict(c, waypoints=[list(w) for w in m[0]])
                    c["_net"] = m[1]
                    if len(m) > 2 and any(m[2]):
                        c["_skip_segs"] = list(m[2])
            new_connections.append(c)
        connections = new_connections
        new_instances = []
        for s in instances:
            pos = positions[str(s["name"])]
            spec = dict(s, x=pos["x"], y=pos["y"])
            if spec.get("angle") is None and pos.get("angle") is not None:
                spec["angle"] = pos["angle"]
            if pos.get("annot"):
                spec["annot"] = pos["annot"]
            new_instances.append(spec)
        instances = new_instances
        if var_spec is not None:
            vname = str(var_spec.get("name") or "VAR1")
            if vname in positions:
                var_spec = dict(var_spec, x=positions[vname]["x"],
                                y=positions[vname]["y"])

    for i, spec in enumerate(instances):
        for ax in ("x", "y"):
            if spec.get(ax) is None:
                raise RuntimeError(
                    f"instances[{i}]（{spec.get('name')}）缺少坐标 {ax}；"
                    "自己排坐标请给全 x/y，或用 layout=\"auto\" 让工具按信号流自动布局")

    # GND 朝向规范化（两轮用户反馈：横着的地 / 倒挂的正地）：按 GND 相对
    # 被接地引脚的方位定角度（ADS 逆时针，0=右 / 90=上 / 180=左 / 270=下）：
    # GND 在引脚上方→90、下方→270、右方→0、左方→180（_gnd_normalized_angles
    # 用 dy=gnd.y-pin.y，dy>0 取 90）。注意旧注释曾写"下 0°/上 180°/右 90°/
    # 左 270°"，与实现和 tests/test_auto_layout.py 的断言都相反 —— 错的只是
    # 注释，代码本身正确。
    # 覆盖模型乱给的 angle，mirror 同剥（对地翻转无意义）。
    gnd_angles = _gnd_normalized_angles(instances, connections)
    if gnd_angles:
        instances = [dict(s, angle=gnd_angles[str(s["name"])], mirror=None)
                     if str(s["name"]) in gnd_angles else s
                     for s in instances]
    if var_spec is not None:
        if not isinstance(var_spec, dict):
            raise RuntimeError("var 必须是对象 {name?, x?, y?, values{}}")
        if not (var_spec.get("values") or {}):
            raise RuntimeError("var.values 为空：VAR 实例至少要有一个变量")
    if not instances and var_spec is None:
        raise RuntimeError("instances 与 var 至少给一个，否则没有可构建的内容")

    # 连接去重：LLM 偶尔会把同一对引脚连两次 —— 第二条同线会被避障
    # 逼成绕行，网表不变但图面多出一条奇怪的路
    _seen_conn = set()
    _uniq_conn = []
    for _c in connections:
        try:
            k1 = (str(_c["a"][0]), str(_c["a"][1]))
            k2 = (str(_c["b"][0]), str(_c["b"][1]))
        except Exception:
            _uniq_conn.append(_c)
            continue
        if (k1, k2) in _seen_conn or (k2, k1) in _seen_conn:
            continue
        _seen_conn.add((k1, k2))
        _uniq_conn.append(_c)
    connections = _uniq_conn

    ws = _require_workspace()

    # 0) cell/view 就位（不存在则创建）
    created = _ensure_cell_view(ws, library, cell, view)

    # 1) 写入前备份；recreate 是破坏性操作，备份失败就拒绝执行
    backup = _backup_design(ws, library, cell)
    if recreate and not backup.get("backed_up"):
        if "没有可备份" not in (backup.get("note") or ""):
            raise RuntimeError(
                "recreate=True 会清空原设计，但写入前备份失败："
                f"{backup.get('note')}\n为保住用户的设计，已拒绝重建。"
                f"请先手动备份，或去掉 recreate 用 APPEND 追加。"
            )

    # 2) 打开写句柄（recreate 走 WRITE 空白覆盖；默认 APPEND 追加）
    db_uu = _db_uu()
    if recreate:
        import keysight.ads.de._pde.db as _pdb

        design = db_uu.open_design(name, mode=_pdb.DesignMode.WRITE)
    else:
        design = _open_design(library, cell, view, write=True)

    placed = []
    expected_routes = []
    n_before = 0
    try:
        n_before = len(list(design.instances))
        # layout="auto" 只为"从零铺一张图"设计：规划阶段看不到设计里已有
        # 的实例，增量追加时新元件会被排到与旧元件重叠的位置。已有内容
        # 且非 recreate 时明确拒绝，指明两条安全路径。
        if layout_mode in ("auto", "flow") and n_before > 0 and not recreate:
            raise RuntimeError(schematic_rules.format_violation(
                "R-20",
                f"设计里已有 {n_before} 个实例，layout=\"auto\" 只支持全新铺图"
                f"（recreate=True，会先备份覆盖）或空设计；增量修改请显式给"
                f"每个实例 x/y 坐标（追加模式），或改用 recreate 重建整图"))

        def _apply():
            out = []
            param_errors = []
            for spec in instances:
                kw = {"name": str(spec["name"])}
                if spec.get("angle") is not None:
                    kw["angle"] = spec["angle"]
                if spec.get("mirror"):
                    kw["mirror"] = spec["mirror"]
                inst = design.add_instance(
                    str(spec["master"]), (float(spec["x"]), float(spec["y"])), **kw)
                for k, v in (spec.get("params") or {}).items():
                    try:
                        _set_param(inst, k, v)
                    except (ValueError, KeyError) as e:
                        # 聚合所有参数错误：一次报全，省得用户改一个撞一个。
                        param_errors.append(f"{spec['name']}.{k}: {e}")
                ann = spec.get("annot")
                if ann:
                    # 文字避让偏移（相对默认位，v6 MTEE 同款机制）：
                    # 竖线下穿的元件把标注挪开，否则线穿字。
                    inst.move_annotation((float(ann[0]), float(ann[1])))
                out.append(str(spec["name"]))
            if param_errors:
                # 一次报全（含建议），而不是改一个撞一个；此时尚未 save_design
                raise ValueError("参数设置失败（本次放置未保存）：\n- "
                                 + "\n- ".join(param_errors))
            if var_spec:
                vname = str(var_spec.get("name") or "VAR1")
                vinst = design.add_instance(
                    "ads_datacmps:VAR",
                    (float(0 if var_spec.get("x") is None else var_spec["x"]),
                     float(8 if var_spec.get("y") is None else var_spec["y"])),
                    name=vname)
                for k, v in (var_spec.get("values") or {}).items():
                    vinst.vars[str(k)] = str(v)
                out.append(vname)
            scale_issue = _layout_scale_issue(design, connections)
            if scale_issue and not args.get("allow_large_geometry"):
                raise RuntimeError(schematic_rules.format_violation(
                    "R-19", "建图坐标尺度异常，已阻止保存：" + scale_issue))
            # 追加模式：设计里已有旧导线，新布线必须避让 —— 从设计里现读；
            # 折点被在线复核拒绝的连接由 _wire_all_connections 延后重寻
            routed = _design_wire_routes(design)
            old_count = len(routed)
            _wire_all_connections(design, connections, routed)
            expected_routes.extend(routed[old_count:])
            return out

        # 注意：**不能用 db_uu.Transaction 包裹 add_instance** ——
        # 实测（2026-09-24，tests/probe_gate_acceptance.py + G 系列实验）
        # Transaction 包裹的放置在 save_design() 后不会持久化：
        # 会话里看得到、落盘后再打开就丢了，表面上每一步都"成功"。
        # 保存前的放置失败不会落盘；保存后仍须只读复核，失败时查看备份。
        placed = _apply()
        # 层次引脚：把 term_anchors 指定的实例引脚提升为命名的 numbered Term，
        # 供上层原理图按编号连接（子电路封装用）。电气上等价于"该引脚所在的
        # 网络对外暴露一个端子"，不新增任何元件或网络合并。
        anchors = args.get("term_anchors") or []
        if anchors:
            _add_term_anchors(design, anchors)
        vendor_dependencies = model_ops.prepare_design_dependencies(
            design, str(ws.path), place_includes=True)
        placed.extend(vendor_dependencies["include_instances"])
        design.save_design()
    finally:
        # 先关写句柄再重开只读（同一设计的两个句柄不能并用，实测会失效）
        _close_design(design)

    # 3) 保存后只读复核：实例、参数、连通、导线几何，一切以磁盘为准
    d2 = _open_design(library, cell, view, write=False)
    _nl = ""
    _nl_err = ""
    try:
        audit = _design_audit(d2)
        by_name = {}
        for i in list(d2.instances):
            by_name.setdefault(_inst_name(i), i)
        missing = [n for n in placed if n not in by_name]
        params_bad = _verify_params(by_name, instances)
        netlist_instances = _netlist_parameter_specs(by_name, instances)
        params_bad.extend(_verify_var_values(by_name, var_spec))
        conn_results = _check_connection_list(by_name, connections)
        geo = _geometry_report(d2, expected_routes)
        annot_issues = _annotation_issues(d2, by_name)
        try:
            _nl = d2.generate_netlist()
        except Exception as _ne:  # noqa: BLE001
            _nl = ""
            _nl_err = f"网表生成失败: {_ne}"
    finally:
        _close_design(d2)

    problems = []
    if audit.get("error"):
        problems.append(schematic_rules.format_violation(
            "R-23", f"保存后审计失败: {audit['error']}"))
    if missing:
        problems.append(
            "保存后重开只读看不到这些实例: "
            + str(missing)
            + "。已知原因有二：① 把 add_instance 包进了 db_uu.Transaction ——"
            " 包裹的放置 save 后会静默丢失（本工具不用 Transaction，正常不会触发）；"
            "② 在只读句柄上改了没保存。"
        )
    if not audit.get("error") and audit.get("n_instances", 0) < n_before + len(placed):
        problems.append(
            f"实例数不符：保存前 {n_before}，期望至少 {n_before + len(placed)}，"
            f"磁盘上 {audit.get('n_instances', 0)}")
    if params_bad:
        rows = [f"  - {p['instance']}.{p['param']}: 请求 {p['requested']!r}，"
                f"磁盘 {p['on_disk']!r}" for p in params_bad]
        problems.append(schematic_rules.format_violation(
            "R-22", "参数复核失败：\n" + "\n".join(rows)))
    # 模型包含件复核（2026-11-05）：设计里"有一个 Include 实例"不等于
    # "网表里真有 #include" —— 空的 NetlistInclude（占位 IncludeFiles）
    # 一个 #include 都不产生，症状是仿真报 undefined model，而静态检查
    # 一切正常。这里以磁盘网表为准。
    _expected_includes = list((vendor_dependencies or {}).get("include_files") or [])
    if _expected_includes:
        _net_includes = model_ops._netlist_includes(_nl)
        if not _net_includes:
            problems.append(
                "网表里没有任何 #include：模型包含件没有生效"
                "（空 IncludeFiles 的 NetlistInclude，或缺原厂 Include 元件）。"
                "这样仿真只会报 undefined model / coded model 加载失败；"
                "调用 repair_model_includes 可把包内 .net 就地填进去。")
        else:
            _present = {model_ops._file_key(p) for p in _net_includes}
            _lack = [f for f in _expected_includes
                     if model_ops._file_key(f) not in _present]
            if _lack:
                problems.append("这些模型文件没有被网表 #include 引用："
                                + ", ".join(_lack))
    conn_fail = [c for c in conn_results if c.get("status") == "failed"]
    if conn_fail:
        rows = [f"  - {c['a']} <-> {c['b']}: {c.get('reason', '')}" for c in conn_fail]
        problems.append(schematic_rules.format_violation(
            "R-24", "连线复核失败（引脚不在同一网络）：\n" + "\n".join(rows)))
    # 网表级电气等价（2026-09-29 用户规则）：按"每个网络包含哪些元件
    # 引脚"的划分比对磁盘网表 vs 请求连接清单 —— 引脚级，能抓到
    # "网络数量相同但成员划错"与"元件参数值漂移"。网表没拿到或核对
    # 本身异常同样进 problems 拦截（2026-09-30），绝不静默放行。
    # （generate_netlist 在上面 try 内执行 —— 句柄关闭后调用会报
    #   invalid Design）
    nl_problems, netlist_equiv = _netlist_gate(
        _nl, netlist_instances, connections, name, backup, gen_error=_nl_err,
        ignore_names=[str(a.get("name")) for a in (args.get("term_anchors") or [])
                      if a.get("name")])
    problems.extend(nl_problems)
    if geo["problems"]:
        problems.append("保存后导线几何复核失败（以下以磁盘上读到的真实几何为准）：\n- "
                        + "\n- ".join(geo["problems"]))

    result = {
        "design": name,
        "created_cell": created.get("created", False),
        "recreate": recreate,
        "layout": layout_mode,
        "backup": backup,
        "placed": placed,
        "vendor_dependencies": vendor_dependencies,
        "n_instances": audit.get("n_instances", 0),
        "n_nets": audit.get("n_nets", 0),
        "connections": conn_results,
        "netlist_equivalence": netlist_equiv,
        "parameters_ok": not params_bad,
        "geometry": {
            "n_segments": geo["n_segments"],
            "problems": geo["problems"],
            "warnings": geo["warnings"],
            "unverified": geo["unverified"],
            # 图面质量指标（2026-09-30）：总长/绕行系数/拐弯/重复段/
            # 平行出线 —— 与保存后几何复核同源，验收直接可读
            "metrics": geo.get("metrics"),
        },
        # 标注归属复核（2026-09-30，渲染级兜底）：文字悬空/互压按实例
        # 点名。不拦截 —— 拦截在电气与几何 problems；规划期规则失效时
        # 这里必须可见，不能让"文字漂走"静默通过验收。
        "annotation_issues": annot_issues,
        # 布局方法与回退原因（2026-10-02）：规划期发生回退必须可见，
        # 不能只在 stderr 里一闪而过
        "layout_report": (layout_report if layout_mode in ("auto", "flow")
                          else {"method": "manual（调用方给定坐标）"}),
        # 明确边界：原理图排布 ≠ 物理版图验证
        "layout_scope": ("原理图自动排布只保证图面可读性与电气正确；"
                         "未检查铜皮、层叠、过孔与接地结构，不能据此认为 "
                         "PCB 版图通过。射频物理审查用 audit_rf。"),
        "sim_readiness": {
            # 距离"能仿真"还缺什么（此刻不拦截，run_simulation 会再拦一次）
            "problems": _gate_problems(audit, name),
            "warnings": _gate_warnings(audit),
        },
    }
    if problems:
        result["problems"] = problems
        raise RuntimeError(
            f"建图后只读复核未通过（设计 {name}）—— 已停止。"
            "请先解决下面的问题，不要在该设计上继续追加修改"
            f"（写入前副本: {backup.get('path') or backup.get('note')}；"
            "恢复方式：可对照该副本核查本机改动内容，设计版本未经确认前"
            "不要自动重跑建图）：\n\n- "
            + "\n\n- ".join(problems)
        )
    return result


def check_connections(args: dict, ctx=None) -> dict:
    """只读体检：实例 / 控制器 / 端口 / 网络 / 悬空引脚 / 基板引用 / 指定连接。"""
    library = args["library"]
    cell = args["cell"]
    view = args.get("view") or "schematic"
    connections = args.get("connections") or []
    name = f"{library}:{cell}:{view}"
    _require_workspace()
    d = _open_design(library, cell, view, write=False)
    try:
        audit = _design_audit(d)
        by_name = {}
        for i in list(d.instances):
            by_name.setdefault(_inst_name(i), i)
        conn_results = _check_connection_list(by_name, connections)
    finally:
        _close_design(d)
    return {
        "design": name,
        "n_instances": audit.get("n_instances", 0),
        "controllers": [c["name"] for c in audit.get("controllers", [])],
        "ports": [p["name"] for p in audit.get("ports", [])],
        "n_nets": audit.get("n_nets", 0),
        "floating_pins": audit.get("floating_pins", []),
        "broken_substrate_refs": audit.get("broken_substrate_refs", []),
        "connections": conn_results,
        "problems": _gate_problems(audit, name),
        "warnings": _gate_warnings(audit),
        "note": "problems 是 run_simulation 门禁会拦截的问题；warnings 只是疑点。",
    }


# ---------------------------------------------------------------------------
# simulation / dataset
# ---------------------------------------------------------------------------

def _audit_hint(audit: dict, name: str) -> str:
    """把体检结果翻译成一句人（和模型）能直接照做的话。"""
    lines = [f"设计 {name} 当前有 {audit.get('n_instances', 0)} 个实例"]
    if audit.get("controllers"):
        lines.append(f"  仿真控制器: {[c['name'] for c in audit['controllers']]}")
    if audit.get("ports"):
        lines.append(f"  端口/终端: {[p['name'] for p in audit['ports']]}")
    others = [f"{o['name']}({o['master']})" for o in audit.get("others", [])]
    if others:
        lines.append(f"  其它元件: {others}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 仿真输出目录
# ---------------------------------------------------------------------------

SIM_ROOT = "ads_agent_sim"                 # <workspace>/ads_agent_sim/<cell>_<时间戳>[_N]/
UNIQUE_TRIES = 2000                        # 同一秒内最多顺延多少个后缀
_INVALID_PATH_CHARS = '<>:"/\\|?*'


def _safe_name(name: str, fallback: str = "design") -> str:
    """把 cell 名转成可用的目录名（Windows 不允许 <>:"/\\|?* 与控制字符）。"""
    cleaned = "".join(
        "_" if (ch in _INVALID_PATH_CHARS or ord(ch) < 32) else ch for ch in str(name)
    )
    cleaned = cleaned.strip(" .")
    return cleaned or fallback


def unique_sim_dir(workspace_path: str, cell: str, now=None, tries: int = UNIQUE_TRIES) -> str:
    """为**一次**仿真创建唯一输出目录，绝不覆盖已有结果。

    为什么不能只用秒级时间戳：``strftime("%Y%m%d_%H%M%S")`` 的粒度是一秒，
    同一秒内连续跑两次同一个设计（改个参数再跑一次是最常见的用法），
    甚至两次并发仿真，都会落到同一个目录名 —— 前一次的结果被就地覆盖。

    这里的定胜负手段是 ``os.makedirs(..., exist_ok=False)`` 的**原子性**：
    目录已存在就抛 FileExistsError，于是顺延 ``_2`` / ``_3`` …。
    多个进程同时抢同一个名字时，只有一个能建成，其余自动往后排，
    因此并发也是安全的（不依赖时间戳精度，也不依赖随机数）。

    返回创建成功的目录绝对路径。
    """
    stamp = (now or datetime.datetime.now()).strftime("%Y%m%d_%H%M%S")
    parent = os.path.join(str(workspace_path), SIM_ROOT)
    os.makedirs(parent, exist_ok=True)

    base = f"{_safe_name(cell)}_{stamp}"
    for i in range(1, max(1, int(tries)) + 1):
        candidate = os.path.join(parent, base if i == 1 else f"{base}_{i}")
        try:
            os.makedirs(candidate, exist_ok=False)     # 原子：已存在就抛
        except FileExistsError:
            continue
        return candidate

    raise RuntimeError(
        f"无法为 {cell} 创建唯一输出目录：{parent} 下 {base} 已占用 {tries} 个同名目录。"
        f"请清理该目录后重试。"
    )


# ---- 仿真子进程的取消与回收 ------------------------------------------------
#
# hpeesofsim 是本插件自己起的独立子进程，但 keysight.edatoolbox 的
# ``CircuitSimulator.run_netlist`` 内部走 ``subprocess.check_call``（见
# site-packages/keysight/edatoolbox/util.py:159） —— **它没有任何 timeout
# 或 cancel 参数**。所以"能取消仿真"这件事不能声称是 SDK 的能力：SDK 侧
# 根本没有这个入口，是本插件改成自己 spawn 才拿得到 pid。
#
# 做法：``_simulate`` 里的 WorkspaceSimulator 覆写 ``_execute``，用自己
# 的 Popen 复刻 ``util.execute`` 的语义（路径→文件句柄、隐藏窗口、失败抛
# 同样形态的 ExecutionError），期间把 pid 登记进 ``_SIM_PROCS``，让
# ``cancel_sim_process`` 能针对**自己起的那个 pid** 做宽限→终止→回收。
#
# 边界（必须如实告知用户，不要包装）：
#   * 只能杀自己 spawn 的 pid，绝不按进程名批量结束 ADS 相关程序；
#   * hpeesofsim 可能已经写出部分 .ds，取消后结果是**部分结果**；
#   * 本次取消不阻断 hpeesofsim 自身的清理，宽限期后强制 terminate。
_CREATE_NO_WINDOW = 0x08000000
_SIM_DEFAULT_CANCEL_GRACE_S = 3.0
_SIM_POLL_INTERVAL_S = 0.2
_SIM_PROCS: dict = {}          # job_key -> {"proc": Popen, "job_id": ..., "started": ...}
_SIM_PROCS_LOCK = threading.Lock()


class _SimStopped(RuntimeError):
    """仿真被本插件自己终止（取消 / 超出执行预算）。

    刻意不继承 ``ExecutionError``：那是"hpeesofsim 自己失败"的语义，
    混用会让上层把"我们终止的"误报成"仿真崩了"。这个异常一路
    传到 _simulate，由它如实标成 cancelled / timed_out。
    """

    def __init__(self, cancel_requested: bool = False, timed_out: bool = False,
                 outcome: str = "", returncode=None):
        self.cancel_requested = bool(cancel_requested)
        self.timed_out = bool(timed_out)
        self.outcome = outcome or ""
        self.returncode = returncode
        if self.timed_out:
            msg = (f"仿真超出执行预算已被终止（{self.outcome or 'terminated'}，"
                   f"rc={returncode}）")
        else:
            msg = f"仿真已按取消请求停止（{self.outcome or 'terminated'}，rc={returncode}）"
        super().__init__(msg)


def _pid_alive(pid: int) -> bool:
    """进程是否还活着（Windows 用 OpenProcess+GetExitCodeProcess）。

    **绝不用 os.kill(pid, 0)**：Windows 上 os.kill 的第二个参数是退出码
    而不是信号 —— 它会真的 TerminateProcess 掉目标进程（compute 层已经
    踩过这个坑，会直接杀掉被测对象）。
    """
    if not pid:
        return False
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    import ctypes
    from ctypes import wintypes

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    STILL_ACTIVE = 259
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return False
    try:
        code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return False
        return code.value == STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def _terminate_sim_tree(proc, grace_s: float = _SIM_DEFAULT_CANCEL_GRACE_S) -> str:
    """先礼后兵地终止仿真进程树；返回结局（graceful/terminated/already_exited）。

    ``taskkill /T /F /PID <pid>`` 只针对本插件自己 spawn 的那个 pid，
    **不按进程名批量杀** —— 用户的 ADS 宿主与其它仿真不能受牵连。
    """
    if proc is None:
        return "already_exited"
    if proc.poll() is not None:
        return "already_exited"
    try:
        proc.terminate()
    except Exception:  # noqa: BLE001 — 已退出/句柄失效都当已结束
        pass
    deadline = time.monotonic() + max(0.0, float(grace_s))
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return "graceful"
        time.sleep(_SIM_POLL_INTERVAL_S)
    if proc.poll() is not None:
        return "graceful"
    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           creationflags=_CREATE_NO_WINDOW, timeout=15)
        except Exception:  # noqa: BLE001
            pass
    else:
        try:
            proc.kill()
        except Exception:  # noqa: BLE001
            pass
    try:
        proc.wait(timeout=10)
    except Exception:  # noqa: BLE001
        pass
    return "terminated"


def cancel_sim_process(ctx, job_key: str = "", grace_s: float = _SIM_DEFAULT_CANCEL_GRACE_S) -> dict:
    """取消正在跑的仿真子进程（供 _simulate 的等待循环调用）。

    与"请求取消"分开表达：返回 ``{"requested": True, "outcome": ...}``，
    outcome ∈ graceful（自己退了）/ terminated（被强制终止）/ already_exited
    （调用时已经结束，没赶上）。
    """
    with _SIM_PROCS_LOCK:
        entry = _SIM_PROCS.get(job_key) if job_key else None
        if entry is None and len(_SIM_PROCS) == 1:
            entry = next(iter(_SIM_PROCS.values()))
    if entry is None:
        return {"requested": True, "outcome": "not_running", "pid": None}
    proc = entry.get("proc")
    pid = getattr(proc, "pid", None)
    if ctx is not None:
        _ctx_phase(ctx, "sim:cancel_requested")
    outcome = _terminate_sim_tree(proc, grace_s=grace_s)
    return {"requested": True, "outcome": outcome, "pid": pid}


def _sim_env_grace_s() -> float:
    """取消宽限期（config.ini [agent] sim_cancel_grace_s，默认 3s）。"""
    try:
        import toolserver as _ts
        return float(_ts._setting("agent", "sim_cancel_grace_s", _SIM_DEFAULT_CANCEL_GRACE_S))
    except Exception:  # noqa: BLE001 — 没有 toolserver（离线脚本）就用默认
        return _SIM_DEFAULT_CANCEL_GRACE_S


def _sim_budget_s() -> float:
    """仿真执行预算（秒）：0 或非法表示不限。

    与 HTTP 层超时是两件事：HTTP 超时只结束调用方的等待，仿真子进程照样
    跑到底；这里的预算到了由本插件**终止**子进程并如实标 timed_out。
    """
    try:
        import toolserver as _ts
        value = float(_ts._setting("agent", "sim_timeout", 900))
        return value if value > 0 else 0.0
    except Exception:  # noqa: BLE001 — 离线脚本没有 toolserver：退回默认预算
        return 900.0


def _spawn_sim_child(cmd, output_file, error_file=None, working_directory=None,
                     extra_env=None, job_key="", ctx=None, outcome=None, **kwargs):
    """复刻 keysight.edatoolbox.util.execute 的语义，但自己 Popen 拿 pid。

    与 SDK 版的差异只有一处：能中途取消。行为必须逐条对齐，否则
    ``run_netlist`` 上层的 LicenseError / 输出解析分支会失效：
      * 输出/错误输出都是**路径**时，用自己的文件句柄写（不是管道 →
        不会因写满而死锁）；
      * 隐藏控制台窗口（Windows）；
      * 非零退出抛 ``ExecutionError(rc, cmd, output, stderr)``，
        与 SDK 完全同形，上层 ``except ExecutionError`` 照旧生效。
    """
    # 刻意不 import keysight.edatoolbox.util：本函数只依赖 subprocess，
    # 离线环境/打桩环境下也必须能跑（测试里 CircuitSimulator 就是假的）。
    kwargs.setdefault("universal_newlines", True)
    env = dict(extra_env or {})
    creationflags = 0
    startupinfo = None
    if os.name == "nt":
        creationflags = _CREATE_NO_WINDOW
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = 0

    def _stream(spec, mode):
        if isinstance(spec, str):
            return io.open(spec, mode, encoding="utf-8", errors="replace"), True
        return spec, False

    stdout_handle, own_out = _stream(output_file, "w")
    stderr_handle, own_err = _stream(error_file if error_file is not None else output_file, "w")
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=stdout_handle,
            stderr=stderr_handle,
            stdin=subprocess.DEVNULL,
            cwd=working_directory,
            env=env or None,
            creationflags=creationflags,
            startupinfo=startupinfo,
        )
    except FileNotFoundError:
        if own_out:
            stdout_handle.close()
        if own_err and stderr_handle is not stdout_handle:
            stderr_handle.close()
        raise RuntimeError(f"File to execute '{cmd[0]}' is not found.") from None

    with _SIM_PROCS_LOCK:
        _SIM_PROCS[job_key] = {"proc": proc, "job_id": job_key,
                              "started": time.time(), "output_file": output_file}
    if ctx is not None:
        _ctx_phase(ctx, "sim:running")
    rc = None
    # 执行预算与取消都在**这里**的等待循环里生效 —— 不依赖 HTTP 层的
    # socket 超时（那个只结束调用方的等待，仿真子进程照样跑到底）。
    budget_s = _sim_budget_s()
    grace_s = _sim_env_grace_s()
    deadline = (time.monotonic() + budget_s) if budget_s > 0 else None
    cancel_requested = False
    timed_out = False
    terminate_outcome = ""
    try:
        while True:
            rc = proc.poll()
            if rc is not None:
                break
            if deadline is not None and time.monotonic() >= deadline:
                timed_out = True
                if ctx is not None:
                    _ctx_phase(ctx, "sim:budget_expired")
                terminate_outcome = _terminate_sim_tree(proc, grace_s=grace_s)
                rc = proc.wait()
                break
            if ctx is not None and not cancel_requested and _ctx_cancelled(ctx):
                cancel_requested = True
                terminate_outcome = _terminate_sim_tree(proc, grace_s=grace_s)
                rc = proc.wait()
                break
            time.sleep(_SIM_POLL_INTERVAL_S)
    finally:
        with _SIM_PROCS_LOCK:
            _SIM_PROCS.pop(job_key, None)
        if own_out:
            try:
                stdout_handle.close()
            except Exception:  # noqa: BLE001
                pass
        if own_err and stderr_handle is not stdout_handle:
            try:
                stderr_handle.close()
            except Exception:  # noqa: BLE001
                pass
    if isinstance(outcome, dict):
        outcome.update({"cancel_requested": cancel_requested,
                        "timed_out": timed_out,
                        "terminate_outcome": terminate_outcome,
                        "budget_s": budget_s,
                        "pid": getattr(proc, "pid", None),
                        "returncode": rc})
    if timed_out or cancel_requested:
        # 由管理器自己终止的：不抛 ExecutionError 让上层当成"仿真失败"，
        # 而是抛一个能区分的信号，让 _simulate 标成 timed_out / cancelled。
        raise _SimStopped(cancel_requested=cancel_requested, timed_out=timed_out,
                          outcome=terminate_outcome, returncode=rc)
    if rc != 0:
        out_text = None
        if isinstance(output_file, str):
            try:
                with io.open(output_file, "r", encoding="utf-8", errors="replace") as fp:
                    out_text = fp.read()
            except OSError:
                out_text = None
        err_text = None
        if isinstance(error_file, str) and error_file != output_file:
            try:
                with io.open(error_file, "r", encoding="utf-8", errors="replace") as fp:
                    err_text = fp.read()
            except OSError:
                err_text = None
        # SDK 的 ExecutionError 是 CalledProcessError 子类，run_netlist 靠
        # except ExecutionError 分辨 license 报错与解析错误。能 import 就用
        # 它；离线/打桩环境没有 SDK 时退化成同形的本地类，语义不丢。
        try:
            from keysight.edatoolbox.errors import ExecutionError
        except Exception:  # noqa: BLE001 — 没有 SDK 也要能把真实输出带出去
            raise RuntimeError(
                f"hpeesofsim 退出码 {rc}\n--- 输出 ---\n{(out_text or '').strip()}"
            ) from None
        raise ExecutionError(rc, cmd, out_text, err_text if err_text is not None else out_text)
    return rc


def _simulate(netlist: str, output_dir: str, dataset_name: str, netlist_path: str,
              audit: dict, note=None, ctx=None) -> dict:
    """耗时的仿真阶段。

    这一阶段**不接触任何 keysight.ads.de 对象**（设计在调用前已经关闭），
    输入只有网表字符串，计算由 hpeesofsim 子进程完成 —— 所以它既可以跑在
    ADS 主线程，也可以跑在后台线程，后者才不会把界面冻住。
    """
    def _note(msg: str) -> None:
        if note is None:
            return
        try:
            note(msg)
        except Exception:  # noqa: BLE001 — 记进度失败不影响仿真
            pass

    # ctx 只按鸭子类型使用（cancelled / set_phase），不 import toolserver：
    # ads_ops 在离线脚本里也要能单独 import。ctx_ref 供内层类闭包引用。
    ctx_ref = ctx
    _ctx_phase(ctx_ref, "sim:prepare")

    _note(f"仿真开始（网表 {len(netlist)} 字符，输出 {output_dir}）")
    _t0 = time.perf_counter()

    from keysight.edatoolbox import ads as eda

    dependencies = audit.get("_vendor_dependencies") or {}
    if dependencies.get("problems"):
        raise RuntimeError("模型依赖未就绪：" + "; ".join(dependencies["problems"]))
    dependency_check = model_ops.check_simulation_netlist(dependencies, netlist)
    if not dependency_check["ok"]:
        raise RuntimeError("原厂模型网表依赖复核失败：" + "; ".join(dependency_check["problems"]))
    mappings = dependencies.get("mappings") or {}
    config_path = ""
    if mappings:
        config_path = os.path.join(output_dir, "ADSlibconfig")
        with open(config_path, "w", encoding="utf-8") as stream:
            for logical, target in sorted(mappings.items()):
                if not os.path.isfile(target):
                    raise RuntimeError(f"本工作区编码模型已不存在：{logical}: {target}")
                stream.write(f"{logical} {target.replace(chr(92), '/')}\n")

    # pdk_dirs in the bundled SDK changes process-wide os.environ. Inject its
    # documented ADSlibconfig search directory only into this simulator child,
    # so simultaneous workspace simulations cannot redirect each other.
    #
    # _execute 从"转发 super()"改成自己 Popen：SDK 的 util.execute 用的是
    # subprocess.check_call —— 同步阻塞、没有 timeout、没有 cancel 参数。
    # 自己 spawn 之后才拿得到 hpeesofsim 的 pid，取消与执行预算才有可能。
    sim_outcome: dict = {}
    job_key = str(getattr(ctx_ref, "job_id", "") or "") if ctx_ref is not None else ""

    class WorkspaceSimulator(eda.CircuitSimulator):
        def _execute(self, *args, extra_env=None, **kwargs):
            # Overriding _execute bypasses ADSEnvironment._execute: the SDK
            # calls this method with extra_env only. Preserve its prepared
            # PATH/HPEESOF_DIR and Python/Qt cleanup before applying overrides.
            base_env = getattr(self, "_env", None)
            child_env = dict(base_env if base_env is not None else os.environ)
            child_env.update(kwargs.pop("env", None) or {})
            child_env.update(extra_env or {})
            if config_path:
                child_env["ADSLIBCONFIG_PATH"] = output_dir.replace("\\", "/")
                child_env["ADSlibconfig_PATH"] = output_dir.replace("\\", "/")
            cmd = args[0] if args else kwargs.get("command")
            if cmd is None:
                # 拿不到命令行（打桩/未来 SDK 换了调用形态）：交回父类。
                # 不能在这里自作聪明地 spawn 一个 None —— 那只会把
                # "我们不认识的调用"变成崩溃。
                return super()._execute(*args, extra_env=child_env, **kwargs)
            spawn_kwargs = dict(kwargs)
            output_file = spawn_kwargs.pop("output_file", None)
            error_file = spawn_kwargs.pop("error_file", None)
            working_directory = spawn_kwargs.pop(
                "working_directory", spawn_kwargs.pop("cwd", None))
            for k in ("stdin", "stdout", "stderr", "creationflags", "startupinfo"):
                spawn_kwargs.pop(k, None)
            return _spawn_sim_child(
                cmd, output_file, error_file=error_file,
                working_directory=working_directory, extra_env=child_env,
                job_key=job_key, ctx=ctx_ref, outcome=sim_outcome,
            )

    simulator = WorkspaceSimulator()
    try:
        simulator.run_netlist(netlist, output_dir=output_dir, dataset_name=dataset_name)
    except _SimStopped as stopped:
        # 自己终止的：如实标 cancelled / timed_out，不谎报成"仿真失败"
        _note(f"仿真被终止（取消={stopped.cancel_requested} "
              f"预算超时={stopped.timed_out}），用时 {time.perf_counter() - _t0:.1f}s")
        return {
            "dataset_path": "",
            "output_dir": output_dir,
            "netlist_path": netlist_path,
            "status": "cancelled" if stopped.cancel_requested else "timed_out",
            "stopped": {
                "cancel_requested": stopped.cancel_requested,
                "timed_out": stopped.timed_out,
                "outcome": stopped.outcome,
                "returncode": stopped.returncode,
                "pid": sim_outcome.get("pid"),
                "budget_s": sim_outcome.get("budget_s"),
            },
            "partial": True,
            "note": str(stopped),
            "elapsed_s": round(time.perf_counter() - _t0, 1),
        }
    except Exception as e:  # noqa: BLE001
        detail = str(e)
        # ExecutionError 里才有 hpeesofsim 的真实输出，不带上就等于瞎猜
        for attr in ("stderr", "output", "stdout"):
            val = getattr(e, attr, None)
            if val:
                text = val.decode("utf-8", "replace") if isinstance(val, bytes) else str(val)
                detail += f"\n--- hpeesofsim {attr} ---\n{text.strip()}"
        _note(f"仿真失败，用时 {time.perf_counter() - _t0:.1f}s")
        raise RuntimeError(
            f"仿真失败：{type(e).__name__}: {detail}\n"
            f"网表已保存到: {netlist_path or '(写入失败)'}\n"
            f"输出目录: {output_dir}"
        )
    _note(f"仿真完成，用时 {time.perf_counter() - _t0:.1f}s")

    dataset_path = os.path.join(output_dir, f"{dataset_name}.ds")
    if not os.path.exists(dataset_path):
        # fall back: scan the output dir for a .ds artifact
        for fn in os.listdir(output_dir):
            if fn.endswith(".ds"):
                dataset_path = os.path.join(output_dir, fn)
                break

    result = {
        "dataset_path": dataset_path,
        "output_dir": output_dir,
        "netlist_path": netlist_path,
        "status": "done",
        "vendor_dependencies": {"config_path": config_path,
                                "mappings": mappings,
                                "netlist_check": dependency_check,
                                "pdk_dirs": dependencies.get("pdk_dirs") or []},
        "audit": {k: audit.get(k) for k in
                  ("n_instances", "controllers", "ports", "n_nets", "warnings")},
    }
    # 工作区与设计版本：结果页跨工作区防误操作、结果复用的版本验证都靠它
    if audit.get("_workspace"):
        result["workspace"] = audit["_workspace"]
    if audit.get("_design_version"):
        result["design_version"] = audit["_design_version"]
    # 模型依赖指纹：阶段二（只做文件读取与分块哈希，不碰 DE 对象，所以
    # 放在这里也完全安全 —— 后台线程仿真时它就在后台算完）。
    if audit.get("_model_dep_plan") is not None:
        try:
            evidence = model_deps.finalize(audit["_model_dep_plan"])
        except Exception as e:  # noqa: BLE001 — 指纹算不出来不能让仿真结果丢失
            evidence = {"state": "incomplete", "fingerprint": "", "n_deps": 0,
                        "deps": [], "unresolved": [{
                            "raw": "(指纹计算失败)", "param": "", "instances": [],
                            "origins": ["finalize"], "master": "", "library": "",
                            "reason": f"finalize_failed:{type(e).__name__}"}],
                        "missing": [], "kits": [], "hierarchy": {},
                        "notes": [f"模型依赖指纹计算失败: {type(e).__name__}: {e}"],
                        "model_fingerprint": {}}
        result["model_deps"] = evidence
        # 兼容字段（旧后端/旧结果页吃这个）：路径 -> 内容哈希
        result["model_fingerprint"] = evidence.get("model_fingerprint") or {}
    if not os.path.exists(dataset_path):
        result["status"] = "no_dataset"
        result["hint"] = (
            "仿真进程没有产出 .ds 数据集。打开 netlist_path 检查是否有仿真控制器与端口，"
            "并查看输出目录下的 log 文件。"
        )
        try:
            result["dir_listing"] = sorted(os.listdir(output_dir))[:40]
        except Exception:  # noqa: BLE001
            pass
    try:
        import keysight.ads.dataset as dataset

        data = dataset.open(dataset_path)
        result["variables"] = [str(k) for k in (data.keys() if hasattr(data, "keys") else data)]
    except Exception as e:
        result["variables_error"] = f"{type(e).__name__}: {e}"
    return result


def _deferred_sim(ctx, netlist, output_dir, dataset_name, netlist_path, audit) -> None:
    """后台线程入口：跑仿真并把结果回填给等待中的请求。

    无论成功失败都必须回填 —— 否则 HTTP 线程会一直等到超时，
    用户看到的是"超时"而不是真正的报错原因。

    取消/预算到期的结果也照原样回填（带 ``status`` = cancelled / timed_out
    与 ``partial`` = True）：调用方拿到的就是真实结局，不会被美化成"完成"。
    """
    try:
        ctx.finish(_simulate(netlist, output_dir, dataset_name, netlist_path,
                             audit, note=ctx.note, ctx=ctx))
    except Exception as e:  # noqa: BLE001
        ctx.fail(str(e) if isinstance(e, RuntimeError) else f"{type(e).__name__}: {e}")


def run_simulation(args: dict, ctx=None) -> dict:
    """主线程阶段：体检 → 生成网表 → 网表落盘，然后决定仿真在哪跑。

    线程要求（ADS 2027 实测 + API 语义）：
      * ``keysight.ads.de`` 的 Workspace/Design 对象必须在 Qt 主线程使用，
        所以打开设计、体检、``generate_netlist()`` 全部留在主线程；
      * ``edatoolbox`` 的 ``run_netlist`` 只接收网表字符串、由 hpeesofsim
        子进程完成计算，此时设计已经关闭、不再触碰 DE 数据库 ——
        因此可以安全地移到后台线程，主线程立刻回到事件循环。

    回退：若某个 ADS 版本在这一点上有差异（例如 run_netlist 内部又回调 DE），
    把 config.ini 的 ``[agent] sim_off_main_thread`` 设为 ``false``，
    仿真会退回主线程串行执行 —— 代价是**界面在这段时间内会无响应**，
    这是 ADS API 的硬限制，不是本插件能绕开的。
    """
    library = args["library"]
    cell = args["cell"]
    view = args.get("view") or "schematic"
    name = f"{library}:{cell}:{view}"

    ws = _require_workspace()
    _check_expected_workspace(ws, args.get("expected_workspace"))
    design = _open_design(library, cell, view, write=False)
    try:
        audit = _design_audit(design)
        audit["_vendor_dependencies"] = model_ops.prepare_design_dependencies(
            design, str(ws.path))

        # 仿真门禁：实例数 / 控制器 / 基板引用 / 端口 全部通过才生成网表。
        # 任何一项不过就停在这里，把缺的东西点名说清楚 —— 不让 hpeesofsim
        # 用一句底层报错把整轮探索烧掉。
        problems = _gate_problems(audit, name)
        if problems:
            raise RuntimeError(
                "仿真前检查未通过，已阻止本次仿真：\n\n- " + "\n\n- ".join(problems)
            )
        audit["warnings"] = _gate_warnings(audit)

        try:
            netlist = design.generate_netlist()
        except Exception as e:
            raise RuntimeError(
                f"网表生成失败：{type(e).__name__}: {e}\n{_audit_hint(audit, name)}"
            )
        # 模型依赖指纹：网表文本相同**不代表模型没变**（同路径换内容是最常见
        # 的原厂模型更新方式，网表一个字都不会变）。这里借"设计还开着"把
        # 依赖解析完（要开层次子图、要读 VAR），哈希留给 _simulate ——
        # 那样后台线程仿真时也不会占用 ADS 主线程去读大文件。
        audit["_model_dep_plan"] = _model_dep_plan(design, netlist, ws, library)
        # 模型包含件复核：有 Include 实例 ≠ 网表里有 #include。空
        # NetlistInclude 的网表一条 #include 都没有，仿真的第一句就会
        # 报 undefined model。宁可在启动 hpeesofsim 前停下并点名。
        _expected_includes = list(
            (audit.get("_vendor_dependencies") or {}).get("include_files") or [])
        if _expected_includes:
            _net_includes = model_ops._netlist_includes(netlist)
            _present = {model_ops._file_key(p) for p in _net_includes}
            _lack = [f for f in _expected_includes
                     if model_ops._file_key(f) not in _present]
            if _lack:
                raise RuntimeError(
                    "仿真前检查未通过，已阻止本次仿真：\n\n- 设计用了原厂模型，"
                    "但网表里没有被 #include 的模型文件：\n  "
                    + "\n  ".join(_lack)
                    + "\n\n 症状会是 undefined model / coded model 加载失败。"
                    "\n 修复：调用 repair_model_includes {library, cell}"
                    "（它会按包内 circuit/models 的真实 .net 就地填写 Include，"
                    "并在保存后核对网表），或删除空的 NetlistInclude 让"
                    "build_schematic 补原厂 Include 元件。")
    finally:
        _close_design(design)

    netlist = netlist if isinstance(netlist, str) else str(netlist)

    # 设计版本 = 网表内容指纹：设计（含 VAR 值）任何变化都会体现在网表里。
    # 结果页跨工作区防误操作、"结果复用"的有效性验证都以它为准。
    audit["_design_version"] = _netlist_version(netlist)
    expected_netlist_sha = args.get("expected_netlist_sha")
    if expected_netlist_sha and audit["_design_version"]["netlist_sha"] != expected_netlist_sha:
        raise RuntimeError("仿真网表与写入候选点不一致，已阻止启动仿真")
    try:
        audit["_workspace"] = {
            "name": str(getattr(ws, "name", "") or ""),
            "path": str(getattr(ws, "path", "") or ""),
        }
    except Exception:  # noqa: BLE001
        audit["_workspace"] = {}

    # 唯一目录（同一秒内重复/并发跑同一设计也不会覆盖上一次的结果）
    output_dir = unique_sim_dir(ws.path, cell)

    # 网表落盘：hpeesofsim 报错时能直接打开看，不用猜
    netlist_path = os.path.join(output_dir, "netlist.ckt")
    try:
        with open(netlist_path, "w", encoding="utf-8") as f:
            f.write(netlist)
    except Exception:  # noqa: BLE001
        netlist_path = ""

    dataset_name = f"{cell}"

    # 到这里设计已关闭、手上只有网表字符串 —— 可以放后台了
    if ctx is not None and getattr(ctx, "sim_off_main_thread", False):
        ctx.defer()          # 告诉 pump：这次作业由后台线程收尾
        threading.Thread(
            target=_deferred_sim,
            args=(ctx, netlist, output_dir, dataset_name, netlist_path, audit),
            daemon=True,
            name="ads-agent-sim",
        ).start()
        ctx.note("已转入后台线程执行（ADS 主线程已释放）")
        return {"status": "running", "note": "仿真已转后台执行"}

    # 直接调用（探测脚本 / 关闭了后台仿真）：主线程串行执行。
    # 仍然把 ctx 传进去 —— 即使不 defer，取消与执行预算也必须生效，
    # 否则"关掉后台仿真"就等于"再也停不下来"。
    return _simulate(netlist, output_dir, dataset_name, netlist_path, audit,
                     note=getattr(ctx, "note", None), ctx=ctx)


def _column_key(text) -> str:
    """列名归一：大小写、空格、圆括号/方括号都视为同一种写法。

    数据块里的 S 参数列名是 ``S[1,1]``，而 historically 文档/提示里写的是
    ``S(1,1)``；两者必须都能命中，否则"读了却读不到"会伪装成数据集坏了。
    """
    raw = str(text or "").strip().lower()
    raw = raw.replace("(", "[").replace(")", "]")
    return re.sub(r"\s+", "", raw)


def _same_column(name, wanted) -> bool:
    if not wanted:
        return False
    return _column_key(name) == _column_key(wanted)


def _resolve_dataset_expr(expr, all_names):
    """把用户/模型给的表达式解析成 (数据块名, 块内列名)。

    数据集顶层变量常常就是数据块（如 S 参数控制器块 ``SP1.SP``），块内列
    才是 ``S[1,1]``。此前这里直接 ``data[expr]``，传 ``SP1.SP.S(1,1)`` 会
    报"变量不存在"，看着像数据集没数据。现在按 "块名[.列名]" 拆一次：
    命中块名就返回列，只给块名则返回空列（列整块统计量）。
    """
    name = str(expr or "").strip()
    if not name:
        return "", ""
    known = {str(n) for n in (all_names or [])}
    if name in known:
        return name, ""
    for sep in (".", ":"):
        if sep in name:
            head, tail = name.rsplit(sep, 1)
            if head in known:
                return head, tail
    parts = name.split(".")
    for i in range(len(parts) - 1, 0, -1):
        head = ".".join(parts[:i])
        if head in known:
            return head, ".".join(parts[i:])
    # 只给列名（如 "S(2,1)"）：数据集只有唯一块时就是它（与 read_traces 的
    # 表达式语义一致）；有多个块则不猜，交给调用方写明块名。
    if "." not in name and ":" not in name and len(known) == 1:
        return next(iter(known)), name
    return "", ""


def _dataset_sidecars(path: str, limit: int = 20) -> dict:
    """扫 .ds 同目录，列出**现在就能取数**的旁路文件。

    2026-11-05 事故里，.ds 被就地覆盖后完全打不开，但同目录还留着上一次
    成功读取时落盘的 ``*.csv``（read_dataset / read_traces 都会写）。
    这里把它们列出来，让"数据集毁了"至少还能拿到数。
    """
    out = {"scanned_dir": "", "csv": [], "data_chunks": [], "data_dirs": [],
           "note": ""}
    try:
        folder = os.path.dirname(os.path.abspath(path))
    except Exception:  # noqa: BLE001
        return out
    out["scanned_dir"] = folder
    if not os.path.isdir(folder):
        out["note"] = f"目录不存在：{folder}"
        return out
    try:
        entries = list(os.scandir(folder))
    except OSError as e:
        out["note"] = f"无法列出目录：{type(e).__name__}: {e}"
        return out

    def _sort_key(entry):
        try:
            return entry.stat().st_mtime
        except OSError:
            return 0.0

    entries.sort(key=_sort_key, reverse=True)
    for entry in entries:
        try:
            if entry.is_file():
                name = entry.name
                if name.lower().endswith(".csv"):
                    if len(out["csv"]) < limit:
                        out["csv"].append({"path": entry.path,
                                           "size": entry.stat().st_size})
                elif name.lower().endswith("_data"):
                    if len(out["data_chunks"]) < limit:
                        out["data_chunks"].append({"path": entry.path,
                                                   "size": entry.stat().st_size})
            elif entry.is_dir() and entry.name.lower().endswith("_data"):
                if len(out["data_dirs"]) < limit:
                    try:
                        n = len(os.listdir(entry.path))
                    except OSError:
                        n = -1
                    out["data_dirs"].append({"path": entry.path, "entries": n})
        except OSError:
            continue
    if not out["csv"] and not out["data_chunks"] and not out["data_dirs"]:
        out["note"] = ("同目录没有 *.csv 旁路文件（说明这份 .ds 从没被 read_dataset / "
                       "read_traces 成功读过），只能用同目录 *_data 分块或重跑仿真")
    return out


def _dataset_open_error(path: str, exc: BaseException, *, reason: str = "dataset_open_failed",
                        diagnosis: str = "") -> dict:
    """把 dataset.open 的失败变成**可诊断、可自救**的结构化结果。

    过去这里是裸调用：RuntimeError 一路冒泡到工具层，模型只看到一行
    "header of the VM file is dirty"，既不知道发生了什么、也不知道同目录
    还有 CSV 能用。现在如实分三块：原始报错、为什么会这样、现在还能怎么取数。

    ``reason`` 区分两种失败：打不开（dataset_open_failed）与"打得开但 0 个
    数据块"（dataset_empty）—— 后者实测同样会发生在被 create_dataset 覆盖过的
    文件上，只是 ADS 不抛错，更必须主动点破。
    """
    text = str(exc)
    low = text.lower()
    dirty = ("dirty" in low) or ("vm file" in low) or ("not saved properly" in low)
    sidecars = _dataset_sidecars(path)
    err = {
        "path": path,
        "ok": False,
        "reason": reason,
        "error": f"{type(exc).__name__}: {text}",
        "file": {},
        "sidecars": sidecars,
        "recoverable": False,
        "correct_usage": ("只读取数用 dataset.open(path)（默认只读）；写新结果请换新路径"
                          "（带时间戳）。create_dataset(已有路径) 和以 'w'/'a' 模式打开 .ds "
                          "都会就地改写，写句柄一中断文件头就停在未闭合状态。"),
    }
    try:
        st = os.stat(path)
        info = {"exists": True, "size": st.st_size,
                "mtime": datetime.datetime.fromtimestamp(st.st_mtime).strftime(
                    "%Y-%m-%d %H:%M:%S")}
        if st.st_size <= 64 * 1024 * 1024:
            import hashlib

            h = hashlib.md5()
            with open(path, "rb") as fh:
                for chunk in iter(lambda: fh.read(1 << 20), b""):
                    h.update(chunk)
            info["md5"] = h.hexdigest()
        err["file"] = info
    except OSError as e:
        err["file"] = {"exists": False, "error": f"{type(e).__name__}: {e}"}

    if diagnosis:
        err["diagnosis"] = diagnosis
    elif not err["file"].get("exists"):
        # 先判"文件没了"：路径不存在时上游给的任何报错文本都不该盖过这个事实。
        err["diagnosis"] = "该 .ds 路径不存在；可能是仿真没落盘、或路径被移动/删除。"
    elif dirty:
        err["diagnosis"] = (
            "该 .ds 的文件头未闭合（dirty），典型原因是 create_dataset(已有路径) 或"
            "以写模式打开的句柄覆盖/中断 —— 原始 .ds 内容已不可恢复。")
    else:
        err["diagnosis"] = ("文件存在但打不开；可能是其他进程仍持有写句柄，"
                            "或 ADS 版本/数据集格式不匹配。")

    usable = sidecars.get("csv") or []
    hint = []
    if usable:
        hint.append("同目录有上次成功读取时落盘的 CSV 副本，可直接读它取数（不需要 .ds）："
                    + "；".join(c["path"] for c in usable[:5]))
    else:
        hint.append("同目录没有 CSV 旁路副本（*.csv）；若报告里已有过该数据集的数值，"
                    "应以已落盘/已报告的结果为准，不要用 .ds 重读。")
    if sidecars.get("data_dirs") or sidecars.get("data_chunks"):
        chunks = [d["path"] for d in sidecars.get("data_dirs", [])]
        chunks += [d["path"] for d in sidecars.get("data_chunks", [])]
        hint.append("同目录还有 *_data 分块：" + "；".join(chunks[:5]))
    hint.append("要重新拿到数据只能重跑仿真（run_simulation）；不要在同一个 .ds 上"
                "调用 create_dataset 或写模式打开。")
    err["hint"] = " ".join(hint)
    err["next_steps"] = ["读同目录 CSV 旁路（见 sidecars.csv）",
                         "或重跑仿真生成新数据集",
                         "不要对同一 .ds 用 create_dataset / open(...,'w')"]
    return err


def _dataset_empty_error(path: str) -> dict:
    """``open()`` 成功但数据块为空：同样是"这份数据集已经不是原来的内容了"。

    2026-11-05 实机确认：被 create_dataset 覆盖的 82432 字节 .ds，ADS 的
    ``open(path)`` **不抛错**，只是安静返回 keys()==[]（open 和 create_dataset
    在同一进程/不同进程都是这个表现）。所以不能只兜住异常分支，否则模型会
    把"空数据集"当成"这份结果本来就没数据"。
    """
    try:
        size = os.path.getsize(path)
    except OSError:
        size = -1
    # 典型损坏形态：被截短到 82432 字节（正常单块 S 参数数据集约 96768 字节）。
    return _dataset_open_error(
        path, RuntimeError("dataset.open() 成功但数据块为空（0 个变量）"),
        reason="dataset_empty",
        diagnosis=(
            "该 .ds 能打开但是空数据集（0 个数据块）。实测这正是被 "
            "create_dataset(已有路径) 覆盖后的状态：文件头还在，内容表被清空，"
            f"现场文件 {size} 字节；原始数据不可恢复。"))


def read_dataset(args: dict, ctx=None) -> dict:
    path = args["path"]
    expressions = args.get("expressions") or []
    max_rows = int(args.get("max_rows") or 5)

    import keysight.ads.dataset as dataset

    try:
        data = dataset.open(path)
    except Exception as e:  # noqa: BLE001 — 打开失败要变成可诊断结果，不能只冒泡
        return _dataset_open_error(path, e)
    try:
        all_names = [str(k) for k in (data.keys() if hasattr(data, "keys") else data)]
    except Exception:
        all_names = []

    # 实测（2026-11-05）：被 create_dataset 覆盖过的 .ds，ADS 不一定抛错 ——
    # open() 会安静地返回一个 keys() == [] 的数据集。这种"打得开但是空的"
    # 比抛错更容易骗人（过去它就安静地返回 variables=[]），必须同样点破。
    if not all_names:
        return _dataset_empty_error(path)

    if not expressions:
        return {"path": path, "variables": all_names, "note": "未指定 expressions，仅列出变量名"}

    out = {"path": path, "expressions": {}}
    csv_dir = os.path.dirname(path)
    # 同一表达式被重复列出、或同一数据块被多个表达式命中时，to_dataframe()
    # 会把整个块重新物化成 DataFrame —— 那是这条路径上最贵的一步（read_traces
    # 早已按块缓存，这里此前没有）。按"块名"缓存，块内复用同一份表。
    _df_cache: dict[str, object] = {}
    for expr in expressions:
        entry = {}
        try:
            block_name, column = _resolve_dataset_expr(expr, all_names)
            if not block_name:
                raise KeyError(expr)
            block = data[block_name]
            _block_key = str(block_name)
            if block_name != expr:
                entry["block"] = block_name
                if column:
                    entry["column"] = column
            try:
                if _block_key in _df_cache:
                    df = _df_cache[_block_key]
                else:
                    df = block.to_dataframe().reset_index()
                    _df_cache[_block_key] = df
            except Exception:
                df = None

            if df is not None:
                cols = [str(c) for c in df.columns]
                want = [c for c in cols if _same_column(c, column)] if column else []
                if column and not want:
                    raise KeyError(f"{block_name}:{column}")
                freq_col = next((c for c in cols if _column_key(c) == "freq"), "")
                # 指定列时统计量连频率一起给（否则读到的 S 曲线没有横轴），
                # 但 columns 只报命中的那一列，避免调用方以为整块都读了。
                shown = ([freq_col] if freq_col else []) + want if column else cols
                entry["columns"] = cols if not column else want
                stats = {}
                for col in shown:
                    try:
                        series = df[col]
                        if hasattr(series, "min"):
                            stats[col] = {
                                "min": _num(series.min()),
                                "max": _num(series.max()),
                                "first": _num(series.iloc[0]) if len(series) else None,
                                "last": _num(series.iloc[-1]) if len(series) else None,
                            }
                    except Exception:
                        continue
                entry["stats"] = stats
                entry["n_rows"] = int(len(df))
                sample = df.head(max_rows)
                if column:
                    keys = shown
                    rows = [{str(c): _num(sample.iloc[i][c]) for c in keys}
                            for i in range(len(sample))]
                else:
                    rows = [{str(c): _num(sample.iloc[i][c]) for c in sample.columns}
                            for i in range(len(sample))]
                entry["sample_rows"] = rows
                csv_path = os.path.join(
                    csv_dir, f"{expr.replace(',', '_').replace('(', '_').replace(')', '_').replace(' ', '')}.csv"
                )
                try:
                    df.to_csv(csv_path, index=False)
                    entry["csv_path"] = csv_path
                except Exception:
                    pass
            else:
                raw = getattr(block, "data", None)
                if raw is None:
                    raise RuntimeError("该变量既不支持 to_dataframe 也无 data 属性")
                entry["values_head"] = [_num(v) for v in list(raw)[:max_rows]]
        except KeyError:
            entry["error"] = f"数据集中不存在变量 {expr}；可用: {all_names}"
            if all_names:
                entry["hint"] = (f"顶层变量是数据块名，块内列（如 S 参数的 S[1,1]）"
                                 f"可写成 {all_names[0]}.S[1,1]；只写块名则列出整块统计量")
        except Exception as e:
            entry["error"] = f"{type(e).__name__}: {e}"
        out["expressions"][expr] = entry
    return out


# ---------------------------------------------------------------------------
# 打开原理图（结果页的"在 ADS 中打开原理图"）
# ---------------------------------------------------------------------------

def open_schematic(args: dict, ctx=None) -> dict:
    """核对磁盘设计，并尽力激活已有的 ADS 原理图窗口（主线程）。

    ``db_uu.open_design`` 仅打开数据库句柄，不会创建或刷新 GUI 原理图窗口。
    读取实例数后要立即关闭句柄，避免妨碍之后的写入。

    至于"把原理图窗口置到最前"：那是 GUI 层的事，本机**没有验证过**
    Keysight 是否提供对应的 Python API，所以这里只用 Qt 自己的接口做一次
    尽力而为的查找（按窗口标题匹配 cell 名），并把结果如实写在
    ``activated`` / ``note`` 里 —— 不假装窗口一定会弹到最前，也不猜 API 名。
    """
    library = args["library"]
    cell = args["cell"]
    view = args.get("view") or "schematic"
    ref = f"{library}:{cell}:{view}"

    ws = _require_workspace()
    design = _open_design(library, cell, view, write=False)
    try:
        n_instances = len(list(design.instances or []))
    finally:
        _close_design(design)

    info = {
        "opened": False,
        "design_ref": ref,
        "workspace": str(ws.path),
        "activated": False,
        "n_instances": n_instances,
        "note": "",
    }

    activated = _activate_window(cell)
    if activated:
        info["activated"] = True
        info["activated_window"] = activated
        info["note"] = (
            f"已找到 {ref} 的窗口并置前；磁盘上有 {n_instances} 个实例。"
            "如果窗口里仍是旧图，请关闭该原理图窗口，再从 Library 树重新打开。"
        )
    else:
        info["note"] = (
            f"磁盘上 {ref} 有 {n_instances} 个实例，但没有找到已打开的原理图窗口。"
            f"请在 ADS 的 Library 树里双击 {cell} 的 schematic 查看。"
        )
    return info


def _activate_window(cell: str):
    """尽力把标题含 cell 名的已打开窗口置前（只用 Qt 接口，纯 GUI 操作）。

    这是**尽力而为**：ADS 的窗口结构没有公开契约，找不到就返回 None，
    由调用方如实告诉用户"请手动打开"。绝不因此报错。
    """
    try:
        import qtcompat
        QtWidgets = qtcompat.QtWidgets()

        QApplication = QtWidgets.QApplication

        app = QApplication.instance()
        if app is None:
            return None
        wanted = str(cell or "").lower()
        if not wanted:
            return None
        for widget in app.topLevelWidgets() + app.allWidgets():
            try:
                title = widget.windowTitle() or ""
            except Exception:  # noqa: BLE001
                continue
            if wanted in title.lower():
                try:
                    widget.raise_()
                    widget.activateWindow()
                except Exception:  # noqa: BLE001
                    return None
                return title
    except Exception:  # noqa: BLE001
        return None
    return None


# ---------------------------------------------------------------------------
# 曲线读取（结果页画图 + 指标判定）
# ---------------------------------------------------------------------------

# 由表达式语法直接推出来的纵轴单位 —— 这是**确定性的字符串规则**，
# 不是对 ADS API 的猜测。数据集自己给出单位时以数据集为准。
_UNIT_BY_PREFIX = (
    ("dbm(", "dBm"),
    ("db(", "dB"),
    ("phase(", "deg"),
    ("mag(", ""),
    ("abs(", ""),
    ("real(", ""),
    ("imag(", ""),
    ("nmse(", ""),
    ("v(", "V"),
    ("i(", "A"),
)


def _expr_unit(name: str) -> str:
    low = str(name or "").strip().lower()
    for prefix, unit in _UNIT_BY_PREFIX:
        if low.startswith(prefix):
            return unit
    return ""


def _series_unit(df, col: str) -> str:
    """尝试从数据本身拿到单位。

    只用**通用**属性（pandas Series.attrs / dtype 上的 unit 属性），
    不去猜 ADS 的私有 API；拿不到就返回空串，由上层如实标注"单位未声明"。
    """
    try:
        series = df[col]
    except Exception:  # noqa: BLE001
        return ""
    for getter in (
        lambda s: (s.attrs or {}).get("unit"),
        lambda s: (s.attrs or {}).get("units"),
        lambda s: getattr(s, "unit", None),
        lambda s: getattr(s.dtype, "unit", None),
    ):
        try:
            value = getter(series)
        except Exception:  # noqa: BLE001
            continue
        if value:
            return str(value)
    return ""


def _downsample_minmax(x: list, y: list, max_points: int):
    """保极值的等宽分桶降采样（画图用；极值可靠、频点定位有桶分辨率误差）。

    与 backend/design_metrics.downsample 是同一套规则 —— ADS 进程里不能
    import backend 的模块，所以这里保留一份等价实现（有测试对照两者一致）。
    """
    n = len(x)
    if max_points <= 0 or n <= max_points:
        return list(x), list(y)
    buckets = max(1, max_points // 2)
    width = n / buckets
    ox, oy = [], []
    y_at = y.__getitem__
    for b in range(buckets):
        lo = int(b * width)
        hi = int((b + 1) * width)
        if hi <= lo:
            hi = min(lo + 1, n)
        if lo >= n:
            break
        chunk = range(lo, min(hi, n))
        if not chunk:
            continue
        i_min = min(chunk, key=y_at)
        i_max = max(chunk, key=y_at)
        for i in (i_min, i_max) if i_min <= i_max else (i_max, i_min):
            if not ox or ox[-1] != x[i]:
                ox.append(x[i])
                oy.append(y[i])
    return ox, oy


def _trace_expression(expr: str, names: list[str]) -> tuple[str, str, str]:
    """将常用 ADS S 参数表达式映射到数据块及其复数列。"""
    text = str(expr or "").strip()
    match = re.fullmatch(
        r"(?:(?P<block>[\w.]+)\.)?(?P<op>dB|mag|abs|real|imag)"
        r"\(S\((?P<row>\d+)\s*,\s*(?P<col>\d+)\)\)",
        text, re.IGNORECASE)
    if not match:
        match = re.fullmatch(
            r"(?:(?P<block>[\w.]+)\.)?S\((?P<row>\d+)\s*,\s*(?P<col>\d+)\)",
            text, re.IGNORECASE)
    if not match:
        return text, "", ""
    block = match.group("block")
    if not block:
        candidates = [name for name in names if name.endswith(".SP")]
        if len(candidates) != 1:
            raise KeyError(f"无法唯一确定 S 参数数据块；可用: {names}")
        block = candidates[0]
    op = (match.groupdict().get("op") or "mag").lower()
    return block, f"S[{int(match.group('row'))},{int(match.group('col'))}]", op


def _trace_number(value, transform: str):
    if transform:
        try:
            v = complex(value)
            if transform == "db":
                magnitude = abs(v)
                return 20 * math.log10(magnitude) if magnitude > 0 else float("-inf")
            if transform in ("mag", "abs"):
                return abs(v)
            if transform == "real":
                return v.real
            if transform == "imag":
                return v.imag
        except (TypeError, ValueError, OverflowError):
            return str(value)
    return _num(value)


def _trace_values(values: list, transform: str) -> list:
    """Dispatch once for numeric S columns, with scalar errors kept per row."""
    try:
        if transform == "db":
            negative_infinity = float("-inf")
            return [20 * math.log10(v) if v > 0 else negative_infinity
                    for v in map(abs, map(complex, values))]
        if transform in ("mag", "abs"):
            return list(map(abs, map(complex, values)))
        if transform == "real":
            return [v.real for v in map(complex, values)]
        if transform == "imag":
            return [v.imag for v in map(complex, values)]
    except (TypeError, ValueError, OverflowError):
        return [_trace_number(v, transform) for v in values]
    return [_num(v) for v in values]


def read_traces(args: dict, ctx=None) -> dict:
    """读取 .ds 数据集里的**完整曲线**：x/y 数组 + 单位 + 数据来源。

    与 read_dataset 的区别：read_dataset 给的是统计量和样例行（给人看的摘要），
    这里给的是能画图、能算指标的完整序列。判定用的指标一律基于本工具返回的
    真实数组计算，模型不得改写。

    ``max_points`` 超过时做保极值降采样并标 ``truncated``；传 0 读取完整曲线。
    调用方必须据此
    把"判定是否精确"标出来，不能拿降采样数据当完整数据宣称精确。
    """
    path = args["path"]
    expressions = args.get("expressions") or []
    requested_max = args.get("max_points")
    max_points = 50000 if requested_max is None else int(requested_max)
    if max_points < 0:
        raise ValueError("max_points 不能小于 0")

    import keysight.ads.dataset as dataset

    try:
        data = dataset.open(path)
    except Exception as e:  # noqa: BLE001 — 打开失败要变成可诊断结果，不能只冒泡
        return _dataset_open_error(path, e)
    try:
        all_names = [str(k) for k in (data.keys() if hasattr(data, "keys") else data)]
    except Exception:  # noqa: BLE001
        all_names = []

    # 同 read_dataset：被覆盖过的 .ds 会"打得开但 0 个数据块"，不能静默返回空 traces。
    if not all_names:
        return _dataset_empty_error(path)

    out = {"path": path, "variables": all_names, "traces": {}}
    # 同一数据块常被多个表达式命中（S21/S11/S22 都来自同一个 SP 块）。
    # to_dataframe() 要把整个块物化成 pandas DataFrame，是这条路径上最贵的
    # 一步 —— 每个表达式重转一次会在多曲线场景里成倍放大主线程占用。
    # 这里按块名缓存，块内复用同一份 DataFrame。
    _df_cache: dict[str, object] = {}
    axes = {}
    for expr in expressions:
        entry = {"source": path, "expr": expr}
        try:
            block_name, component, transform = _trace_expression(expr, all_names)
            df = _df_cache.get(block_name)
            if df is None:
                block = data[block_name]
        except KeyError as e:
            entry["error"] = f"无法读取表达式 {expr}: {e}；可用数据块: {all_names}"
            out["traces"][expr] = entry
            continue
        except Exception as e:  # noqa: BLE001
            entry["error"] = f"{type(e).__name__}: {e}"
            out["traces"][expr] = entry
            continue

        try:
            if df is None:
                df = block.to_dataframe().reset_index()
                _df_cache[block_name] = df
        except Exception as e:  # noqa: BLE001
            entry["error"] = (f"该变量无法转成表格（to_dataframe 失败）: "
                              f"{type(e).__name__}: {e}")
            out["traces"][expr] = entry
            continue

        try:
            cols = [str(c) for c in df.columns]
        except Exception as e:  # noqa: BLE001
            entry["error"] = f"读取列名失败: {type(e).__name__}: {e}"
            out["traces"][expr] = entry
            continue
        if not cols:
            entry["error"] = "数据集为空（没有列）"
            out["traces"][expr] = entry
            continue

        # reset_index() 之后扫频变量在第一列；纵轴优先取与表达式同名的列
        x_col = cols[0]
        y_col = component or next((c for c in cols[1:] if c == expr), None) or cols[-1]
        if y_col not in cols:
            entry["error"] = f"数据块 {block_name} 没有列 {y_col}；可用列: {cols}"
            out["traces"][expr] = entry
            continue

        try:
            if block_name not in axes:
                axis = [_num(v) for v in df[x_col].tolist()]
                axes[block_name] = (axis, all(isinstance(v, float) for v in axis),
                                    _series_unit(df, x_col))
            axis, axis_is_numeric, x_unit = axes[block_name]
            y = _trace_values(df[y_col].tolist(), transform)
        except Exception as e:  # noqa: BLE001
            entry["error"] = f"读取数值失败: {type(e).__name__}: {e}"
            out["traces"][expr] = entry
            continue

        if axis_is_numeric and len(axis) == len(y) and all(isinstance(v, float) for v in y):
            x = axis.copy()
        else:
            x, filtered_y = [], []
            for a, b in zip(axis, y):
                if isinstance(a, float) and isinstance(b, float):
                    x.append(a)
                    filtered_y.append(b)
            y = filtered_y
        if not x:
            entry["error"] = "该曲线没有可用的数值点（可能全是 NaN）"
            out["traces"][expr] = entry
            continue
        entry.update({
            "x_name": x_col,
            "y_name": y_col,
            "x": x,
            "y": y,
            "n_points": len(x),
            "columns": cols,
            "x_unit": x_unit,
            "y_unit": "dB" if transform == "db" else (_series_unit(df, y_col) or _expr_unit(expr)),
        })
        # 旁路留存：把**完整**曲线（降采样前）落盘成 CSV，就放在 .ds 同目录。
        # 2026-11-05 事故里 .ds 被覆盖后只剩 read_dataset 落过的 CSV 能救急；
        # read_traces 是取完整曲线的主入口，却没有落盘 —— 这里补上，让"数据集
        # 被毁仍能取数"成为默认能力，而不是靠上一次恰好读过 read_dataset。
        try:
            csv_path, rows = _write_trace_csv(path, expr, x_col, y_col, x, y,
                                              entry["x_unit"], entry["y_unit"])
            entry["csv_path"] = csv_path
            entry["csv_rows"] = rows
        except Exception as e:  # noqa: BLE001 — 落盘失败不能连累曲线返回，但要如实说
            entry["csv_error"] = f"{type(e).__name__}: {e}"
        if max_points > 0 and len(x) > max_points:
            xs, ys = _downsample_minmax(x, y, max_points)
            entry["x"], entry["y"] = xs, ys
            entry["truncated"] = True
            if entry.get("csv_path"):
                entry["note"] = (f"返回的 x/y 已保极值降采样到 {len(xs)} 点（truncated）；"
                                 f"完整 {entry['n_points']} 点已在 csv_path 里")
        out["traces"][expr] = entry
    return out


def _safe_trace_name(expr: str) -> str:
    """表达式 -> 文件名安全片段（SP1.SP.S(2,1) -> SP1.SP.S_2_1_）。

    与 read_dataset 已有的清洗规则保持一致，这样两条路径写出的 CSV 同名同形。
    """
    name = str(expr or "")
    for ch in (",", "(", ")", " ", "/", "\\", ":", "*", "?", '"', "<", ">", "|"):
        name = name.replace(ch, "_")
    return name


def _write_trace_csv(path, expr, x_col, y_col, x, y, x_unit, y_unit):
    """把一条完整曲线写成 ``<ds目录>/<表达式>.csv``，返回 (csv_path, 行数)。

    表头带单位（``freq[GHz]`` / ``S[2,1][dB]``），数据行是完整精度数值。
    .ds 本身不存在时（比如调用方给了个占位路径）不落盘 —— 免得往当前目录
    或别的地方丢一个无主的 CSV。
    """
    if not os.path.isfile(path):
        raise FileNotFoundError(f"数据集文件不存在，未落盘旁路 CSV: {path}")
    folder = os.path.dirname(os.path.abspath(path))
    csv_path = os.path.join(folder, f"{_safe_trace_name(expr)}.csv")

    def _unit(col, unit):
        text = f"{col}[{unit}]" if unit else str(col)
        return text.replace('"', '""')

    lines = [f'"{_unit(x_col, x_unit)}","{_unit(y_col, y_unit)}"']
    for a, b in zip(x, y):
        lines.append(f"{a!r},{b!r}")
    with open(csv_path, "w", encoding="utf-8", newline="") as fh:
        fh.write("\n".join(lines) + "\n")
    return csv_path, len(lines) - 1


def _num(v):
    try:
        f = float(v)
        if not math.isfinite(f):
            return str(v)
        return f
    except (TypeError, ValueError):
        return str(v)


# ---------------------------------------------------------------------------
# escape hatch
# ---------------------------------------------------------------------------

# 跨调用共享的执行环境（见 _python_env 注释）
_PY_ENV: dict | None = None


def _trim_traceback(tb_text: str) -> str:
    """只保留用户代码那几帧，去掉 exec/服务端自己的调用栈噪声。"""
    lines = tb_text.strip().splitlines()
    for i, line in enumerate(lines):
        # 注意要匹配 `File "<ads_agent>"`，只匹配 `<ads_agent>` 会命中外层
        # exec(...) 的源码行，多带两行噪声进来
        if 'File "<ads_agent>"' in line:
            return "[调用栈]\n" + "\n".join(lines[i:])
    return "\n".join(lines[-12:])


def install_env_helpers(env: dict) -> None:
    """把 run_python 的辅助函数（重新）绑定进执行环境。

    独立成模块级函数的原因：toolserver 热重载 ads_ops 时会**原样保留**
    _PY_ENV（用户的变量、import 都在里面），但旧环境里的闭包还是旧代码 ——
    实测（2026-09-28）旧 connect/wire 绕过新门禁照画斜线。重载后调本函数
    重绑全部助手：用户变量不丢，助手永远与磁盘上的 ads_ops 一致。
    """
    import inspect

    # 每次重绑都重取真实模块：执行环境里的 de/db_uu 可能被脚本里的
    # `import de` 污染（ADS 安装根目录下的 de 会被解析成同名命名空间
    # 包，实测发生过），重绑即自愈。
    try:
        import keysight.ads.de as de

        env["de"] = de
    except Exception as e:  # noqa: BLE001
        env.setdefault("de", None)
        env.setdefault("ADS_IMPORT_ERROR", f"{type(e).__name__}: {e}")
    try:
        import keysight.ads.de.db_uu as db_uu

        env["db_uu"] = db_uu
    except Exception:  # noqa: BLE001
        env.setdefault("db_uu", None)

    def ws():
        """当前工作区对象（未打开则返回 None；恢复用 open_workspace()）。"""
        de = env.get("de")
        if de is None:
            return None
        if not de.workspace_is_open():
            return None
        return de.active_workspace()

    def open_workspace(path=None):
        """恢复现场第一步：打开（或重新打开）工作区。

        path 省略时用最近一次成功使用的工作区；成功后返回工作区对象并
        print 挂载结果。这就是“ADS 重启后没有工作区”的标准出路，不要
        全盘扫描文件系统去找 lib.defs。
        """
        res = _module_open_workspace({"path": path} if path else {})
        print(f"[workspace] path: {res.get('path')}")
        print(f"[workspace] libraries: {res.get('libraries')}")
        if res.get("already_open"):
            print("[workspace] 该工作区原本就处于打开状态")
        return ws()

    def mkws(name, root=None, library=None):
        """新建并打开工作区：mkws("Demo") / mkws("Demo", root=r"D:/ws")。

        这是聊天里“新建工作区”的推荐入口，不要用 os.makedirs 手工造目录；
        成功后打印 path / libraries，失败按 reason 打印原因。
        """
        args = {"name": name, "open": True}
        if root:
            args["root"] = root
        if library:
            args["library"] = library
        res = create_workspace(args)
        if not res.get("created"):
            print(f"[workspace] 新建失败({res.get('reason')}): {res.get('message')}")
            return res
        print(f"[workspace] created: {res.get('path')}")
        print(f"[workspace] libraries: {res.get('libraries')}")
        if not res.get("workspace_open"):
            print("[workspace] 已创建但未打开："
                  + "；".join(res.get("notes") or ["未知原因"]))
        return res

    def lsws(query=None):
        """有界列出已有工作区：lsws() / lsws("Demo")。不做全盘扫描。"""
        res = list_workspaces({"query": query} if query else {})
        for it in res.get("workspaces") or []:
            mark = "" if it.get("valid") else "  [无效]"
            print(f"[workspace] {it.get('name')}  {it.get('path')}{mark}")
        if not res.get("workspaces"):
            print("[workspace] 未找到工作区；可用 mkws(name) 新建，"
                  "或 lsws() 查看已扫描的根目录")
        if res.get("truncated"):
            print(f"[workspace] 结果已截断，实际检查 {res.get('scanned')} 个目录")
        return res

    def ls(obj=None, only_callable: bool = False, limit: int = 80):
        """不传参 -> 环境速览（工作区/库）；传对象 -> 列出成员名。"""
        if obj is None:
            w = ws()
            if w is None:
                return {"error": _no_workspace_hint()}
            try:
                return {
                    "workspace": str(w.path),
                    "libraries": list(w.library_names or []),
                    "writable": list(w.writable_library_names or []),
                }
            except Exception as e:  # noqa: BLE001
                return {"error": f"{type(e).__name__}: {e}"}
        names = [n for n in dir(obj) if not n.startswith("_")]
        if only_callable:
            names = [n for n in names if callable(getattr(obj, n, None))]
        return sorted(names)[:limit]

    def sig(obj=None, name: str | None = None) -> str:
        """sig(f) 或 sig(cell, "create_view") —— 直接拿到方法签名，别再靠试。"""
        target = getattr(obj, name) if (name and obj is not None) else obj
        try:
            return f"{name or getattr(target, '__name__', '')}{inspect.signature(target)}"
        except Exception as e:  # noqa: BLE001
            return f"<无法取签名: {type(e).__name__}: {e}>"

    # ---- 以下 helper 全部按 ADS 2027 实测 API 编写，见 tests/probes/ ----
    def dm(write: bool = False):
        return _design_mode(write)

    def odesign(lib, cell, view="schematic", write=False):
        """按正确方式打开设计（open_design 的 mode 必须给 DesignMode 枚举）。

        write=True 走 APPEND（追加），并且**先自动把该 cell 的磁盘目录备份**到
        <workspace>/ads_agent_backups/ —— 备份路径会 print 出来。
        如果要「从零重建」一个已有设计，显式传 recreate(lib, cell)。
        """
        # 无工作区时先给统一指引再退出：直接透传 open_design 会得到
        # "The library is not open" 这类底层英文错，模型看不出根因是没开工作区
        # （2026-10-12 实机日志：它因此花了十几轮探索 + 全盘扫描才自救）。
        de_mod = env.get("de")
        if de_mod is None or not de_mod.workspace_is_open():
            raise RuntimeError(_no_workspace_hint())
        if write:
            w = ws()
            if w is not None:
                info = _backup_design(w, str(lib), str(cell))
                if info.get("backed_up"):
                    print(f"[backup] 写入前已留存副本: {info['path']}")
                elif info.get("note"):
                    print(f"[backup] {info['note']}")
        db_uu = env.get("db_uu") or importlib.import_module("keysight.ads.de.db_uu")
        return db_uu.open_design(f"{lib}:{cell}:{view}", mode=_design_mode(write))

    def recreate(lib, cell, view="schematic"):
        """从零重建：拿到一个空白可写设计，save() 后原内容被替换。

        只在明确要「推倒重来」时用。误用会静默清空设计 —— 所以这里先强制
        备份，备份失败（磁盘上有内容却备不走）就拒绝，绝不裸跑。
        """
        w = ws()
        info = _backup_design(w, str(lib), str(cell)) if w is not None else {
            "backed_up": False, "path": "", "note": "没有打开的工作区"}
        if info.get("backed_up"):
            print(f"[backup] 重建前已留存副本: {info['path']}")
        elif "没有可备份" not in (info.get("note") or ""):
            raise RuntimeError(
                f"recreate 会清空 {lib}:{cell}，但写入前备份失败：{info.get('note')}\n"
                f"已拒绝重建。请先手动备份，或改用 odesign(lib, cell, write=True) 追加。"
            )
        db_uu = env.get("db_uu") or importlib.import_module("keysight.ads.de.db_uu")
        import keysight.ads.de._pde.db as pdb

        return db_uu.open_design(f"{lib}:{cell}:{view}", mode=pdb.DesignMode.WRITE)

    def backup(lib, cell):
        """手动给 cell 留一份副本，返回备份报告（path 在 backed_up=True 时有效）。"""
        w = ws()
        if w is None:
            return {"backed_up": False, "path": "", "note": "没有打开的工作区"}
        info = _backup_design(w, str(lib), str(cell))
        if info.get("backed_up"):
            print(f"[backup] 已留存副本: {info['path']}")
        else:
            print(f"[backup] 未备份: {info.get('note', '')}")
        return info

    def save_verify(lib, cell, view="schematic", expect_instances=None):
        """保存后的只读复核（**先 close 写句柄再调用**，两个句柄不能并用）。

        重开只读检查：设计非空、实例数与期望一致、导线几何（斜段/穿符号/
        交叉/重叠，读不到的项如实标"未验证"）；缺基板引用 / 悬空引脚等
        疑点会打印出来。复核不过就抛错 —— 此时不要继续画图，先修。
        """
        d = odesign(lib, cell, view, write=False)
        try:
            a = _design_audit(d)
            geo = _geometry_report(d)
        finally:
            d.close_design()
        n = a.get("n_instances", 0)
        problems = []
        if a.get("error"):
            problems.append(f"只读打开审计失败: {a['error']}")
        elif n == 0:
            problems.append("磁盘上的设计是空的（0 个实例）—— 修改没有落盘")
        if expect_instances is not None and n != int(expect_instances):
            problems.append(f"实例数不符：磁盘 {n}，期望 {expect_instances}")
        problems.extend(geo["problems"])
        for w in geo["warnings"]:
            print("[geometry] 疑点:", w)
        for u in geo["unverified"]:
            print("[geometry] 未验证:", u)
        for w in _gate_warnings(a):
            print("[verify] 疑点:", w)
        if problems:
            raise RuntimeError("保存后复核未通过：\n- " + "\n- ".join(problems))
        print(f"[verify] {lib}:{cell}:{view} 落盘正常：{n} 实例，"
              f"控制器 {[c['name'] for c in a.get('controllers', [])]}，"
              f"端口 {len(a.get('ports', []))}，网络 {a.get('n_nets', 0)}，"
              f"导线 {geo['n_segments']} 段（几何复核通过）")
        return a

    def put(design, master, x, y, name=None, angle=None, mirror=None):
        """放元件。master 用 '库:cell' / '库:cell:view'；原点用普通元组即可。"""
        kw = {}
        if name:
            kw["name"] = name
        if angle is not None:
            kw["angle"] = angle
        if mirror:
            kw["mirror"] = mirror
        return design.add_instance(master, (float(x), float(y)), **kw)

    def wire(design, points):
        """连线：wire(d, [(x1,y1), (x2,y2), ...])，坐标用元组。

        逐段硬门禁：斜段、穿符号、与已有导线交叉/重叠都会直接报错
        （原设计未动）——实测 add_wire 端点不共轴会画斜线，这里不再放行。
        实现委托给模块级 wire_impl：ads_ops 热重载后本闭包仍调到新实现
        （_PY_ENV 会被 toolserver 原样保留，闭包里的函数引用不能固化）。
        """
        import ads_ops
        return ads_ops.wire_impl(design, points)

    def connect(design, inst_a, pin_a, inst_b, pin_b):
        """连接两个实例的指定引脚：正交寻径 + 画线 + 显式绑定网络（缺一不可）。

        端点不共轴自动加 90° 拐点；找不到不穿元件、不与已有导线交叉的
        正交路径就报错 —— 绝不退化为斜线（Wilkinson_1G7_ML 的 Riso 斜线
        就是旧版 connect 直连两个不共轴引脚画出来的，2026-09-28 用户截图
        点名）。引脚可用编号（1、2）或名字（'P1'）。委托 connect_impl，
        热重载安全（同 wire）。
        """
        import ads_ops
        return ads_ops.connect_impl(design, inst_a, pin_a, inst_b, pin_b)

    def save(design):
        """保存：先过导线几何硬门禁（斜线/穿符号/异网交叉在落盘前拦截，
        磁盘原设计不受影响），再 save_design()。注意是 save_design()，
        Design 没有 .save()。

        只读设计上保存会抛 "Attempt to save a read-only design"，此时之前放的
        元件全部作废——这里把话说清楚，免得模型以为保存成功了。
        保存后请 close 写句柄，再调 save_verify(lib, cell) 复核真的落盘了。
        实现委托给模块级 save_impl：ads_ops 热重载后本闭包仍调到新实现。
        """
        import ads_ops
        return ads_ops.save_impl(design)

    def audit(lib, cell, view="schematic"):
        """仿真前自检：实例数 / 仿真控制器 / 端口。缺什么一眼看到。"""
        d = odesign(lib, cell, view, write=False)
        try:
            return _design_audit(d)
        finally:
            try:
                d.close_design()
            except Exception:  # noqa: BLE001
                pass

    def mkcell(lib, cell, view="schematic"):
        """新建 cell + schematic 视图，返回 (cell, view)。

        Library 是 create_cell(name)，Cell 是 create_view(view_name, view_type_name)。
        """
        de = env.get("de")
        L = de.get_open_library(lib)
        c = L.create_cell(cell)
        v = c.create_view(view, view)
        return c, v

    def setp(inst, name, value):
        """设置实例参数（详见 _set_param；自动给字符串型参数补双引号）。"""
        return _set_param(inst, name, value)

    def params(inst):
        """列出实例全部参数：[(名字, 当前值), ...]。不确定参数名就先调这个。"""
        out = []
        for p in list(inst.parameters):
            try:
                out.append((str(getattr(p, "name", "")), str(getattr(p, "value", ""))))
            except Exception as e:  # noqa: BLE001
                out.append((str(getattr(p, "name", "")), f"<{type(e).__name__}>"))
        return out

    def pins(inst):
        """列引脚。InstPin 没有 .name —— 名字要从 inst_term 的
        term_name（具名）或 term_number（编号）取；编号引脚读 term_name 会抛异常。"""
        out = []
        for p in list(inst.inst_pins):
            term = getattr(p, "inst_term", None)
            label = _pin_label(p)
            snap = getattr(p, "snap_point", None)
            try:
                xy = _xy_point(snap) if snap is not None else None
            except Exception:  # noqa: BLE001
                xy = None
            out.append({"label": label, "master_pin": str(getattr(p, "master_pin", "")),
                        "net": _net_label(getattr(p, "net", None)), "xy": xy})
        return out

    def libs():
        w = ws()
        if w is None:
            return {"error": _no_workspace_hint()}
        return {str(l.name): len(list(l.cells or [])) for l in (w.libraries or [])}

    def cells(lib, contains=None):
        w = ws()
        if w is None:
            return {"error": _no_workspace_hint()}
        for l in w.libraries or []:
            if str(l.name) == str(lib):
                names = [str(c.name) for c in (l.cells or [])]
                if contains:
                    return [n for n in names if str(contains).lower() in n.lower()]
                return names
        return {"error": f"工作区里没有库 {lib}", "已挂载": list(w.library_names or [])}

    # 常用类型：PointF 在 keysight.ads.de._points（不是 db_uu）
    try:
        env["PointF"] = importlib.import_module("keysight.ads.de._points").PointF
    except Exception:  # noqa: BLE001
        pass
    try:
        env["Orientation"] = importlib.import_module("keysight.ads.de._pde.db").Orientation
    except Exception:  # noqa: BLE001
        pass

    env.update({"ws": ws, "open_workspace": open_workspace, "ls": ls, "sig": sig, "dm": dm,
                "mkws": mkws, "lsws": lsws,
                "odesign": odesign,
                "put": put, "wire": wire, "save": save, "pins": pins,
                "connect": connect, "libs": libs, "cells": cells,
                "audit": audit, "mkcell": mkcell, "setp": setp,
                "params": params, "recreate": recreate,
                "save_verify": save_verify, "backup": backup})


def _python_env() -> dict:
    """跨调用共享的 run_python 执行环境。

    之前每次调用都是全新的 globals：模型上一次查到的对象、导入的模块全丢，
    被迫在每一次调用里重复 `import` 和重新查找——这正是它把有限的步数消耗在
    「一个 dir() 一次调用」上的根本原因。这里保留一个常驻环境，并预置
    常用 ADS API 与辅助函数（见 install_env_helpers；ads_ops 热重载后
    toolserver 会对保留的环境重绑助手，见该函数的注释）。
    """
    global _PY_ENV
    if _PY_ENV is not None:
        return _PY_ENV

    import json as _json
    import math
    import traceback as _tb

    env = {
        "__name__": "__ads_agent__",
        "os": os,
        "json": _json,
        "math": math,
        "inspect": __import__("inspect"),
        "traceback": _tb,
    }

    # 预置常用 ADS API；导入失败也不影响其它能力（把原因留在变量里）
    try:
        import keysight.ads.de as de

        env["de"] = de
    except Exception as e:  # noqa: BLE001
        env["de"] = None
        env["ADS_IMPORT_ERROR"] = f"{type(e).__name__}: {e}"
    try:
        import keysight.ads.de.db_uu as db_uu

        env["db_uu"] = db_uu
    except Exception as e:  # noqa: BLE001
        env["db_uu"] = None

    install_env_helpers(env)
    _PY_ENV = env
    return env


# run_python 在主线程执行超过这个秒数时，在结果里如实提示"界面被占用"。
# 这是**告知**不是拦截：真正拦截不了（exec 已进去，跨线程注入异常会留下
# 半写的 ADS design，见 run_python 的取消边界说明）。
_RUN_PYTHON_SLOW_HINT_S = 5.0


def _ctx_cancelled(ctx) -> bool:
    """安全地询问作业是否已被请求取消（ctx 可能是 None 或旧实现）。"""
    if ctx is None:
        return False
    fn = getattr(ctx, "cancelled", None)
    if not callable(fn):
        return False
    try:
        return bool(fn())
    except Exception:  # noqa: BLE001 — 取消状态的查询失败不能影响工具本身
        return False


def _ctx_phase(ctx, phase: str) -> None:
    """安全地上报作业阶段（/health jobs[].phase 可见）。"""
    if ctx is None:
        return
    fn = getattr(ctx, "set_phase", None)
    if not callable(fn):
        return
    try:
        fn(phase)
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------------------
# 数据集破坏性写入拦截（run_python 执行前的**静态**检查）
# ---------------------------------------------------------------------------
#
# 2026-11-05 事故：模型在 run_python 里对一份正常的 96768 字节 .ds 调用了
# keysight.ads.dataset.create_dataset(同一路径)。该函数不检查目标是否存在、
# 也不 os.remove，直接把既有文件的头覆盖掉 —— 文件当场截成 82432 字节，之后
# 再 dataset.open() 只得到：
#   RuntimeError: Failed to create a new local control file for "...":
#   The header of the VM file is dirty.  It is possible the file was not saved
#   properly.
# 原始数据不可恢复（覆盖即破坏，没有可回滚的尾部记录），用户只能重跑仿真。
#
# 下面这层在 exec 之前扫一遍脚本文本（AST），对"会就地破坏 .ds 的写操作"默认
# 拒绝。**这不是沙箱**：只认清字面量路径和静态可判的写法，动态拼出来的路径、
# 变量间接传参、getattr/eval/exec、从文件读入的代码、以及库内部完成的覆盖都
# 拦不住（见 _DATASET_GUARD_HINT）。

_DATASET_GUARD_HINT = (
    "说明：这是对脚本文本的静态检查（AST），不是沙箱。它只认识字面量路径和静态"
    "可判的写法；通过变量间接传参、动态 getattr/eval/exec、从文件读入代码、或任何"
    "库内部完成的覆盖都拦不住。"
)

# 打开模式里含这些字符的视为"写"（只读的 r / rb 不含）。
_DS_WRITE_MODE_CHARS = ("w", "a", "x", "+")

_DATASET_GUARD_FIX_CREATE = (
    "写新路径（带时间戳，例如 f\"..._{time.strftime('%Y%m%d_%H%M%S')}.ds\"）；"
    "确实要整体重建同一个文件用 dataset.open(path, \"w\")——它会先 os.remove 再 create，"
    "不是在既有文件上就地覆盖文件头"
)

_DATASET_GUARD_FIX_READ = (
    "只读取数请用 dataset.open(path)（只读）或 open_dataset_for_reading(path)，"
    "再 block.to_dataframe()"
)


def _node_text(node) -> str:
    """表达式节点 -> 最接近源码的文本（只做文本判定，绝不执行任何代码）。"""
    import ast

    if node is None:
        return ""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        parts = []
        for value in node.values:
            literal = getattr(value, "value", None)
            parts.append(literal if isinstance(literal, str) else "\x00")
        return "".join(parts)
    try:
        return ast.unparse(node)
    except Exception:  # noqa: BLE001 — unparse 失败就退回空串：既不误判也不放行
        return ""


def _mentions_dataset(text: str) -> bool:
    """文本里出现 .ds 就视为疑似数据集路径（宁可误报，见模块注释）。"""
    return ".ds" in (text or "").lower()


#: 变量名里出现这些词就当成"可能指向数据集"，即使看不到字面量路径。
#: 代价是极少数叫 ds / dataset 的普通变量会被误报一次 —— 这个方向上
#: 误报（让用户显式允许一次）远便宜于静默覆盖掉一份仿真结果。
_DATASET_NAME_HINTS = ("dataset", "kds", "_ds", "ds_", "dset")


def _looks_like_dataset_name(text: str) -> bool:
    """变量/属性名像数据集就保守拒绝（``os.remove(ds_path)`` 这种写法）。"""
    low = (text or "").strip().lower()
    if not low:
        return False
    if low.endswith(".ds"):
        return True
    return any(hint in low for hint in _DATASET_NAME_HINTS)


def _call_dotted(func) -> str:
    """把调用目标还原成点号形式（dataset.create_dataset / os.remove / open）。"""
    import ast

    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        base = _call_dotted(func.value)
        return f"{base}.{func.attr}" if base else func.attr
    return ""


def _str_literal(node):
    """字面量字符串直接返回，其它（含变量、f-string）返回 None。"""
    import ast

    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def dataset_write_guard(code: str) -> dict:
    """静态扫描脚本里会就地破坏 .ds 的写操作（不执行代码、不碰文件系统）。

    返回 ``{"violations": [...], "parsed": bool, "fallback": str}``，每个
    violation 是 ``{"line", "code", "kind", "why", "fix"}``。

    判定策略：AST 优先（``compile(..., ast.PyCF_ONLY_AST)``）。语法错误的脚本
    本来也进不了 exec（无副作用可言），但仍用正则粗扫 create_dataset /
    open_dataset_for_read_write 这两个最危险的名字，避免"把语法改坏就绕过检查"
    －－方向是宁可误报。
    """
    import ast

    violations: list[dict] = []

    def add(node, kind, why, fix):
        try:
            text = ast.unparse(node)
        except Exception:  # noqa: BLE001
            text = ""
        violations.append({
            "line": int(getattr(node, "lineno", 0) or 0),
            "code": text[:240],
            "kind": kind,
            "why": why,
            "fix": fix,
        })

    try:
        tree = compile(code, "<ads_agent-guard>", "exec", ast.PyCF_ONLY_AST)
    except SyntaxError as e:
        flat = re.sub(r"\s+", "", str(code))
        for token, kind in (("create_dataset(", "create_dataset"),
                            ("open_dataset_for_read_write(", "read_write")):
            if token in flat:
                violations.append({
                    "line": 0, "code": token, "kind": kind,
                    "why": "脚本无法解析（语法错误），但命中了高危写法，按最保守方式拒绝",
                    "fix": "先修好语法；确需覆盖 .ds 时显式加 allow_dataset_overwrite=True",
                })
        return {"violations": violations, "parsed": False,
                "fallback": f"SyntaxError: {e.msg}"}

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        dotted = _call_dotted(node.func)
        if not dotted:
            continue
        last = dotted.rsplit(".", 1)[-1]
        args = list(node.args)
        kwargs = {k.arg: k.value for k in node.keywords if k.arg}
        receiver = node.func.value if isinstance(node.func, ast.Attribute) else None

        if last == "create_dataset":
            add(node, "create_dataset",
                "create_dataset 不检查目标是否已存在，直接把既有 .ds 的文件头覆盖掉"
                "（实测：96768 字节的数据集被截成 82432 字节，之后再也打不开）",
                _DATASET_GUARD_FIX_CREATE)
            continue

        if last in ("open_dataset_for_read_write", "open_dataset_for_write"):
            add(node, "read_write",
                "以读写方式打开 .ds 会就地改写文件；写句柄没关就退出，文件头会停在"
                "未闭合状态（再打开报 The header of the VM file is dirty）",
                "读数用只读的 dataset.open(path)；确需写就在副本上做，写完显式 close")
            continue

        # 复制/移动文件到 .ds 上：不经过 create_dataset，但同样把目标就地换掉。
        if last in ("copy", "copy2", "copyfile", "copytree"):
            dst = args[1] if len(args) >= 2 else kwargs.get("dst")
            if _mentions_dataset(_node_text(dst)) or _looks_like_dataset_name(
                    _node_text(dst)):
                add(node, "copy_over",
                    f"shutil.{last} 会把目标文件整体替换；若目标是 .ds，等于用别的"
                    "文件覆盖掉一份仿真结果（同样不可恢复）",
                    "复制到新路径（带时间戳），不要以既有 .ds 为目标")
                continue

        if last in ("rmtree", "rmdir", "removedirs"):
            add(node, "rmtree",
                f"{last} 会删掉整棵目录，目录里的 .ds 与 *_data 一并消失且不进回收站",
                "只删自己刚建的临时目录；确需删除既有结果目录时显式加 allow_dataset_overwrite=True")
            continue

        # pathlib / numpy / io.FileIO / os.open 这些"不叫 open 的写入口"，
        # 只要目标是字面量 .ds 就拦（它们都能把文件头截断）。
        if last in ("write_bytes", "write_text"):
            if (_mentions_dataset(_node_text(receiver))
                    or _looks_like_dataset_name(_node_text(receiver))):
                add(node, "write_file",
                    f"Path.{last} 会清空并重写整个文件；对 .ds 来说等于毁掉数据集",
                    "写新路径；要重建数据集用 dataset.open(path, 'w')")
            continue

        if last in ("save", "savez", "savez_compressed", "savetxt", "tofile"):
            target = args[0] if args else kwargs.get("file") or kwargs.get("fname")
            if _mentions_dataset(_node_text(target)):
                add(node, "write_file",
                    f"{last} 会把数组直接写到目标路径，覆盖同名 .ds",
                    "换 .npy/.txt 扩展名或新路径，不要写进 .ds")
            continue

        if last == "FileIO":
            target = args[0] if args else kwargs.get("file")
            mode = _str_literal(args[1] if len(args) >= 2 else kwargs.get("mode"))
            if _mentions_dataset(_node_text(target)) and mode and any(
                    c in mode for c in _DS_WRITE_MODE_CHARS):
                add(node, "open_write",
                    f"io.FileIO 以 {mode!r} 打开会就地截断/改写 .ds",
                    _DATASET_GUARD_FIX_READ)
            continue

        if dotted in ("os.open", "os.openat"):
            # os.open 的第二个参数是旗标位掩码，没有 mode 字符串可读。
            flags = args[1] if len(args) >= 2 else kwargs.get("flags")
            flag_text = _node_text(flags).upper()
            if _mentions_dataset(_node_text(args[0] if args else None)) and any(
                    name in flag_text for name in
                    ("O_WRONLY", "O_RDWR", "O_TRUNC", "O_CREAT", "O_APPEND")):
                add(node, "open_write",
                    "os.open 带写/截断旗标会就地改写 .ds（且不经过 create_dataset）",
                    _DATASET_GUARD_FIX_READ)
            continue

        if last in ("exec", "eval"):
            # 代码藏在字符串里：AST 看不进去，只能按文本粗判，宁可误报。
            payload = " ".join(_node_text(t) for t in args)
            if "create_dataset" in payload:
                add(node, "exec_string",
                    "把 create_dataset 藏进 exec/eval 的字符串里，静态检查看不到调用点；"
                    "但这段字符串确实会覆盖 .ds",
                    "直接写清楚调用（只读用 dataset.open）；确需覆盖时显式允许一次")
            continue

        if last == "getattr":
            name = _str_literal(args[1] if len(args) >= 2 else kwargs.get("name"))
            if name in ("create_dataset", "open_dataset_for_read_write",
                        "open_dataset_for_write"):
                add(node, "getattr_dynamic",
                    f"用 getattr 取 {name} 再调用，等于绕过写死的拦截规则；"
                    "该函数会就地覆盖 .ds",
                    "直接调用并改成只读/新路径写法")
            continue

        if last in ("remove", "unlink", "replace", "rename", "move"):
            targets = list(args)
            if receiver is not None:
                targets.append(receiver)
            texts = [_node_text(t) for t in targets]
            literal_hit = any(_mentions_dataset(t) for t in texts)
            # 路径来自变量时字面量看不出 .ds，但变量名往往就写着：宁可误报。
            named_hit = any(_looks_like_dataset_name(t) for t in texts)
            if literal_hit or named_hit:
                add(node, "remove",
                    f"{last} 会删除或移走已有文件；对 .ds 来说等于整份仿真结果丢失",
                    "改用新路径命名（带时间戳），不要移动/删除既有 .ds")
            continue

        if last != "open":
            continue

        # 三种真实写法都要覆盖：dataset.open(path, "w")、open(p, "wb")、
        # Path("x.ds").open("w")（唯一的位置参数其实是模式，路径在接收者上）。
        mode_node = kwargs.get("mode")
        path_node = args[0] if args else kwargs.get("path") or kwargs.get("file")
        if mode_node is None and len(args) >= 2:
            mode_node = args[1]
        mode = _str_literal(mode_node)
        if mode is None and len(args) == 1 and receiver is not None:
            maybe = _str_literal(args[0])
            if maybe and maybe.replace("b", "").replace("t", "") in (
                    "r", "w", "a", "x", "r+", "w+", "a+",
                    "rb", "wb", "ab", "xb", "rb+", "wb+", "ab+"):
                mode, path_node = maybe, receiver

        target_text = " ".join((_node_text(path_node), _node_text(receiver), dotted))
        if mode is None:
            # 模式来自变量：只对 dataset.open / *.ds.open 这种明确的写入口保守拒绝。
            if len(args) >= 2 and _str_literal(args[1]) is None and (
                    "dataset" in target_text.lower() or "kds" in target_text.lower()):
                add(node, "open_mode_unknown",
                    "dataset.open 的 mode 不是字面量，无法确认是只读还是写；"
                    "写模式会就地改写 .ds",
                    _DATASET_GUARD_FIX_READ)
            continue
        if not any(ch in mode for ch in _DS_WRITE_MODE_CHARS):
            continue  # 只读（r / rb）：一律放行
        if _mentions_dataset(target_text):
            add(node, "open_write",
                f"以 \"{mode}\" 模式打开疑似 .ds 的路径：写模式会截断/就地改写数据集",
                _DATASET_GUARD_FIX_READ)
        elif "dataset" in target_text.lower() or "kds" in target_text.lower():
            add(node, "open_write",
                f"以 \"{mode}\" 模式打开数据集（路径不是字面量 .ds，但对象是数据集模块）："
                "写模式会截断/就地改写数据集",
                _DATASET_GUARD_FIX_READ)

    return {"violations": violations, "parsed": True, "fallback": ""}


def _dataset_guard_message(guard: dict) -> str:
    """把拦截结果写成模型/用户都能直接照做的说明。"""
    lines = [f"[数据集写入拦截] 脚本里有 {len(guard['violations'])} 处会就地破坏 .ds 的"
             "写操作，已拒绝执行（本次一行代码都没跑，文件未被触碰）。"]
    for v in guard["violations"][:8]:
        where = f"第 {v['line']} 行" if v["line"] else "疑似写法"
        lines.append(f"  {where}: {v['code']}")
        lines.append(f"    为什么不行: {v['why']}")
        lines.append(f"    正确写法: {v['fix']}")
    if len(guard["violations"]) > 8:
        lines.append(f"  ……另有 {len(guard['violations']) - 8} 处同类写法")
    lines.append("事故原文（真实报错）：RuntimeError: Failed to create a new local control "
                 "file for \"...\": The header of the VM file is dirty.  It is possible "
                 "the file was not saved properly.")
    lines.append("正确做法（任选其一）：1) 只读取数 dataset.open(path) + block.to_dataframe()；"
                 "2) 写到新路径（带时间戳）；3) 确实要整体重建同一文件用 "
                 "dataset.open(path, \"w\")（先 os.remove 再 create，不是就地覆盖文件头）；"
                 "4) 已确认风险：本次调用带参数 allow_dataset_overwrite=True"
                 "（执行前会自动备份同名 .ds）。")
    lines.append(_DATASET_GUARD_HINT)
    return "\n".join(lines)


def _dataset_guard_backups(code: str) -> list[dict]:
    """放行前给脚本里出现的、真实存在的 .ds 字面量路径各做一份时间戳备份。

    只认字面量（含 f-string 里的常量片段），因此拼出来的路径不会被备份 ——
    这是已知局限，结果里会如实返回 ``backed_up`` 列表，不做无声保证。
    """
    import ast

    out: list[dict] = []
    try:
        tree = compile(code, "<ads_agent-guard>", "exec", ast.PyCF_ONLY_AST)
    except SyntaxError:
        return out
    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    seen = set()
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Constant) and isinstance(node.value, str)):
            continue
        text = node.value.strip()
        if not text.lower().endswith(".ds") or any(ch in text for ch in "*?"):
            continue
        path = os.path.abspath(text)
        if path in seen:
            continue
        seen.add(path)
        if not os.path.isfile(path):
            continue
        backup = f"{path}.bak-{stamp}"
        try:
            shutil.copy2(path, backup)
            out.append({"path": path, "backup": backup})
        except Exception as e:  # noqa: BLE001 — 备份失败也要如实说，不能静默
            out.append({"path": path, "error": f"{type(e).__name__}: {e}"})
    return out


_SCRIPT_ERR_PREVIEW_CAP = 100    # 单个变量 repr 截断
_SCRIPT_ERR_MAX_VARS = 5         # 最多预览几个变量（ADS 主线程少干活）
_SCRIPT_ERR_BLOCK_CAP = 900      # 局部变量整块字符预算
_SCRIPT_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _script_syntax_error_context(code: str, exc: BaseException) -> str:
    """compile 阶段的语法错误：用户代码一行没跑，tb 里没有 <ads_agent> 帧。

    与 backend/compute_worker._syntax_error_context 同一套：用
    SyntaxError 自带的 lineno/offset/end_lineno 直接翻出错行（>>> 标出错
    行，^ 对齐出错列）。诊断自身必须零抛出。
    """
    if not isinstance(exc, SyntaxError):
        return ""
    try:
        filename = str(getattr(exc, "filename", None) or "")
        if not filename.startswith("<ads_agent"):
            return ""
        lines = code.splitlines()
        lineno = getattr(exc, "lineno", None)
        if not isinstance(lineno, int) or not 1 <= lineno <= len(lines):
            return ""
        end_lineno = getattr(exc, "end_lineno", None)
        if not isinstance(end_lineno, int) or not lineno <= end_lineno <= len(lines):
            end_lineno = lineno
        want = sorted({n for n in (lineno - 2, lineno - 1, lineno, lineno + 1, lineno + 2,
                                   end_lineno - 2, end_lineno - 1, end_lineno,
                                   end_lineno + 1, end_lineno + 2)
                       if 1 <= n <= len(lines)})
        out = ["[出错位置源码]（>>> 为语法错误行，^ 指向出错列）"]
        prefix_len = len(f">>> {lineno}: ")
        offset = getattr(exc, "offset", None)
        caret_ok = (isinstance(offset, int)
                    and 1 <= offset <= len(lines[lineno - 1]) + 2)
        for n in want[:24]:
            mark = ">>>" if n == lineno else "   "
            out.append(f"{mark} {n}: {lines[n - 1][:200]}")
            if n == lineno and caret_ok:
                out.append(" " * prefix_len + " " * max(0, offset - 1) + "^")
        if end_lineno != lineno:
            out.append(f"（语法块从第 {lineno} 行延续到第 {end_lineno} 行仍未闭合）")
        return "\n".join(out)
    except BaseException:
        return ""


def _script_error_source_context(code: str, exc: BaseException) -> str:
    """<ads_agent> 帧的出错行 ±2 行源码 + 出错行局部变量长度/形状预览。

    与 backend/compute_worker._error_source_context 同一套思路：[调用栈]
    只给 `File "<ads_agent>", line 33`，模型还得自己数行；直接贴出错行
    （>>> 标最内层），并把帧变量的 len/shape 亮出来 —— "not enough values
    to unpack" 这类错一眼看出是序列只有 1 个元素。诊断代码自身必须零抛出。
    """
    # compile 阶段的语法错误：tb 里没有 <ads_agent> 帧，单独用
    # SyntaxError 自带属性定位（见 _script_syntax_error_context）。
    syn = _script_syntax_error_context(code, exc)
    if syn:
        return syn
    tb = getattr(exc, "__traceback__", None)
    frames = []
    while tb is not None:
        if str(tb.tb_frame.f_code.co_filename).startswith("<ads_agent"):
            frames.append((tb.tb_lineno, tb))
        tb = tb.tb_next
    if not frames:
        return ""
    lines = code.splitlines()
    if not lines:
        return ""
    primary_lineno, primary_tb = frames[-1]
    want = sorted({n for ln, _ in frames
                   for n in (ln - 2, ln - 1, ln, ln + 1, ln + 2)
                   if 1 <= n <= len(lines)})
    out = ["[出错位置源码]（>>> 为最内层出错行）"]
    for n in want[:24]:
        mark = ">>>" if n == primary_lineno else "   "
        out.append(f"{mark} {n}: {lines[n - 1][:200]}")
    try:
        frame_locals = dict(primary_tb.tb_frame.f_locals)
    except Exception:  # noqa: BLE001
        frame_locals = {}
    if frame_locals:
        try:
            names = _SCRIPT_IDENT_RE.findall(lines[primary_lineno - 1][:300])
        except Exception:  # noqa: BLE001
            names = []
        picked = []
        for n in names:
            if n in picked or n.startswith("__"):
                continue
            if n in frame_locals:
                picked.append(n)
            if len(picked) >= _SCRIPT_ERR_MAX_VARS:
                break
        if picked:
            out.append("[出错行局部变量]（核对长度/形状）")
            used = 0
            for n in picked:
                v = frame_locals[n]
                parts = []
                try:
                    shape = getattr(v, "shape", None)
                    if shape is not None:
                        parts.append("shape=" + str(tuple(int(d) for d in shape)))
                except BaseException:
                    pass
                try:
                    parts.append(f"len={len(v)}")
                except Exception:  # noqa: BLE001
                    pass
                try:
                    r = repr(v).replace("\n", " ")
                except Exception as e:  # noqa: BLE001
                    r = f"<repr 失败: {type(e).__name__}>"
                if len(r) > _SCRIPT_ERR_PREVIEW_CAP:
                    r = r[:_SCRIPT_ERR_PREVIEW_CAP] + "…"
                tag = f"  [{type(v).__name__}; {'; '.join(parts)}]" if parts \
                    else f"  [{type(v).__name__}]"
                item = (f"{n} = {r}{tag}")[:240]
                if used + len(item) > _SCRIPT_ERR_BLOCK_CAP:
                    out.append("    …（其余变量省略）")
                    break
                out.append("    " + item)
                used += len(item)
    return "\n".join(out)


def run_python(args: dict, ctx=None) -> dict:
    """在 ADS 主线程里执行短 Python 脚本（**无法中途安全中断**）。

    取消边界（如实说明，不做假承诺）：
      1. 还没开始执行时收到取消请求 —— 一行用户代码都不跑，直接返回
         ``cancel_boundary="before_exec"``。
      2. 已经进入 ``exec`` 之后**无法安全停止**：脚本可能正握着 ADS 数据库
         的写句柄，跨线程强制注入异常会留下半写的 design/网表。所以这里
         绝不强杀，只在安全边界上如实标注：结果里回 ``cancelled=True`` 且
         ``cancel_boundary="after_exec"``，告诉调用方"取消请求已到，但脚本
         是跑完之后才停的"。
      3. 因此长计算（数值优化、拟合、大规模搜索）必须走 run_compute ——
         那是独立子进程，可以按预算回收。本函数执行超过
         ``_RUN_PYTHON_SLOW_HINT_S`` 秒会在结果里提示本次占用主线程多久。
    """
    import io
    import traceback as _tb
    from contextlib import redirect_stdout

    code = args.get("code")
    if not isinstance(code, str) or not code.strip():
        return {"ok": False, "error": "code 必须是非空 Python 代码字符串"}

    if _ctx_cancelled(ctx):
        # 排队/派发窗口里已经收到取消：绝不动 ADS 数据库。
        return {"stdout": "(未执行：本轮已请求停止，脚本未开始运行)\n",
                "ok": False, "cancelled": True, "cancel_boundary": "before_exec",
                "error": "本轮已请求停止，脚本未开始执行（未触碰 ADS 数据库）。"}

    # 破坏性数据集写操作：exec 之前静态过一遍。放在这里（而不是 env 建好之后）
    # 是为了确保被拒绝的脚本连 _PY_ENV 都不碰 —— 零副作用。
    allow_overwrite = args.get("allow_dataset_overwrite") is True
    guard = dataset_write_guard(code)
    backups: list[dict] = []
    if guard["violations"]:
        if not allow_overwrite:
            return {
                "stdout": "",
                "ok": False,
                "blocked": "dataset_write_guard",
                "error": _dataset_guard_message(guard),
                "violations": guard["violations"],
                "guard": {"parsed": guard["parsed"],
                          "fallback": guard.get("fallback", ""),
                          "note": _DATASET_GUARD_HINT},
                "hint": "确认要覆盖时，带参数 allow_dataset_overwrite=True 重发本次调用；"
                        "执行前会自动备份脚本里出现的 .ds 字面量路径。",
            }
        backups = _dataset_guard_backups(code)

    buf = io.StringIO()
    env = _python_env()
    # Scripts share globals, so a local result such as `cells = [...]` can
    # shadow a helper for every later request. Helpers are reserved names;
    # restore them while retaining the script's other variables and imports.
    install_env_helpers(env)
    env["print"] = _make_print(buf)  # 每次指向新的缓冲
    _ctx_phase(ctx, "run_python:exec")
    started_at = time.monotonic()
    failure = None
    try:
        with redirect_stdout(buf):
            exec(compile(code, "<ads_agent>", "exec"), env)  # noqa: S102 — by design
    except BaseException as e:  # 用户脚本的 SystemExit 也必须变成工具结果
        # 之前只回一句 "TypeError: ..."，模型看不到是哪一行、哪个参数，
        # 只能换写法重试；现在把用户代码的调用栈一起给它。
        try:
            detail = str(e)
        except BaseException:
            detail = "异常消息无法格式化"
        buf.write(f"\n[异常] {type(e).__name__}: {detail}\n")
        try:
            buf.write(_trim_traceback(_tb.format_exc()))
        except BaseException:
            pass
        # 2026-11-06：再贴出错行 ±2 行源码（>>> 标最内层）+ 出错行局部变量
        # 的长度/形状预览，与 run_compute 的报错格式对齐。
        try:
            src_ctx = _script_error_source_context(code, e)
        except BaseException:  # 诊断自身绝不能盖住用户脚本异常
            src_ctx = ""
        if src_ctx:
            buf.write(src_ctx + "\n")
        # 2026-11-06 事故修复：下游 backend 的失败面板备注/ok 判定优先读
        # result["error"]，之前脚本异常只把诊断写进 stdout 的 [异常] 行，
        # 面板就只能显示"失败：工具返回失败"。这里补一行顶层简报（全文
        # 诊断仍走 stdout），并附最内层 <ads_agent> 帧的行号。
        err_brief = f"{type(e).__name__}: {detail}"
        try:
            _t = e.__traceback__
            _ln = None
            while _t is not None:
                if _t.tb_frame.f_code.co_filename == "<ads_agent>":
                    _ln = _t.tb_lineno  # 一直走到最内层 <ads_agent> 帧
                _t = _t.tb_next
            if _ln is not None:
                err_brief += f' @ File "<ads_agent>", line {_ln}'
            elif isinstance(e, SyntaxError):
                # compile 阶段语法错误：tb 里没有 <ads_agent> 帧，
                # 用异常自带的 lineno 兜底（面板备注靠这个行号定位）。
                _se_ln = getattr(e, "lineno", None)
                if isinstance(_se_ln, int):
                    err_brief += f' @ File "<ads_agent>", line {_se_ln}'
        except BaseException:  # 简报拼装失败不能盖住用户脚本异常
            pass
        failure = True
    elapsed_s = time.monotonic() - started_at
    _ctx_phase(ctx, "run_python:done")

    cancelled_during = _ctx_cancelled(ctx)
    out = buf.getvalue()
    if cancelled_during:
        # 如实告知边界：脚本已经跑完/跑挂了才看到取消请求。
        out += ("\n[取消边界] 收到停止请求时脚本已在 ADS 主线程执行中；"
                f"无法中断，直到本次调用结束（{elapsed_s:.1f}s）才停止。"
                "此前的写入已发生，请以设计实际状态为准。\n")
    if elapsed_s >= _RUN_PYTHON_SLOW_HINT_S:
        out += (f"[主线程占用] 本次 run_python 在 ADS 主线程执行了 {elapsed_s:.1f}s，"
                "界面在此期间无法响应。数值优化/拟合/大规模搜索/大数据处理请改用 "
                "run_compute（独立计算进程，可取消、可超时回收）。\n")
    result = {"stdout": out, "ok": False if failure else True,
              "elapsed_s": round(elapsed_s, 3)}
    if failure:
        # 契约：所有 ok=False 的返回都必须有顶层 "error"（guard 拦截、
        # before_exec 取消路径都有，脚本异常此前漏了）。截 300 字符，
        # stdout 里的完整诊断不受影响。
        result["error"] = err_brief[:300]
    if backups:
        # 放行前做了备份：如实回报路径（备份失败也报 error，不静默）。
        result["dataset_backups"] = backups
        done = [b["backup"] for b in backups if "backup" in b]
        if done:
            out += "\n[数据集备份] 覆盖前已备份：" + "；".join(done) + "\n"
            result["stdout"] = out
    if cancelled_during:
        result["cancelled"] = True
        result["cancel_boundary"] = "after_exec"
    if failure:
        return result
    if not result["stdout"].strip():
        result["stdout"] = "(无输出；若需查看结果请 print 出来)"
    return result


def _make_print(buf):
    import builtins

    def print(*a, **kw):  # noqa: A001 — shadow inside exec globals only
        builtins.print(*a, file=buf, **kw)

    return print


# ---------------------------------------------------------------------------
# RF 物理审查（需求→原理图→Layout→验证 闭环的检查入口）
#
# 两种布局的边界（系统提示与 docs/rules/原理图建图与射频仿真规范.md 同文）：
#   原理图布局 = 信号流/可读性/引脚方向/接地位置；导线长度只是绘图坐标。
#   ADS Layout = 实际铜皮的宽度/间隙/长度/拐角/接地回流/制造约束。
# 纯计算逻辑在 rf_audit.py（可离线测试）；这里只做 ADS 对象的读取适配。
# ---------------------------------------------------------------------------

def _inst_params(inst) -> dict:
    params = {}
    try:
        for p in list(inst.parameters):
            nm = str(getattr(p, "name", ""))
            if nm:
                params[nm] = str(getattr(p, "value", ""))
    except Exception:  # noqa: BLE001
        pass
    return params


def _rf_pin_entries(inst) -> list:
    out = []
    try:
        plist = list(inst.inst_pins)
    except Exception:  # noqa: BLE001
        return out
    for p in plist:
        try:
            net = _net_label(getattr(p, "net", None))
        except Exception:  # noqa: BLE001
            net = ""
        xy = None
        snap = getattr(p, "snap_point", None)
        if snap is not None:
            try:
                xy = _xy_point(snap)
            except Exception:  # noqa: BLE001
                xy = None
        out.append({"label": _pin_label(p), "net": net, "xy": xy})
    return out


def _rf_origin(inst):
    try:
        o = getattr(inst, "origin", None)
        return _xy_point(o) if o is not None else None
    except Exception:  # noqa: BLE001
        return None


def _rf_freq(entries: list) -> dict:
    """从控制器实例参数解析工作频率（S_Param 取 Start/Stop，AC 取 Freq）。"""
    start = stop = None
    notes = []
    for e in entries:
        if e["master"] not in _SIM_CONTROLLERS:
            continue
        p = e["params"]
        if "S_Param" in e["master"] or e["master"] in {"SP", "SP_NWA"}:
            f1, n1 = rf_audit.parse_freq_hz(p.get("Start"))
            f2, n2 = rf_audit.parse_freq_hz(p.get("Stop"))
            if f1 and f2:
                start, stop = min(f1, f2), max(f1, f2)
            notes += [n for n in (n1, n2) if n]
        elif e["master"] in {"AC", "HB", "HarmonicBalance"}:
            f1, n1 = rf_audit.parse_freq_hz(p.get("Freq"))
            if f1:
                start = stop = f1
            if n1:
                notes.append(n1)
    if start is None:
        notes = ["设计里没有找到可读的频率控制器，电长度无法计算"]
    out = {}
    if start is not None:
        out["start_hz"] = start
        out["stop_hz"] = stop
        out["center_hz"] = (start + stop) / 2
    if notes:
        out["notes"] = notes
    return out


def _rf_reference_ohm(entries: list):
    """端口参考阻抗：取第一个 Term 的 Z 参数数值（缺省视为 50）。"""
    for e in entries:
        if e["master"] in _PORT_CELLS:
            raw = (e.get("params") or {}).get("Z")
            if raw is None:
                continue
            m = re.search(r"[-+]?[0-9]*\.?[0-9]+", str(raw))
            if m:
                return float(m.group(0))
    return None


def _rf_inventory(design, library: str, cell: str) -> dict:
    """从原理图设计对象抽取审查所需的普通数据（纯 dict，喂给 rf_audit）。"""
    insts = []
    substrates = {}
    vars_table = {}
    for inst in list(design.instances or []):
        entry = {
            "name": _inst_name(inst),
            "master": _inst_master(inst),
            "params": _inst_params(inst),
            "pins": _rf_pin_entries(inst),
            "origin": _rf_origin(inst),
        }
        if entry["master"] in rf_audit._SUBSTRATE_MASTERS:
            substrates[entry["name"]] = {
                k: entry["params"].get(k)
                for k in ("H", "Er", "T", "TanD", "Rho", "Cond") if k in entry["params"]
            }
        try:
            if getattr(inst, "is_var_instance", False):
                for k, v in dict(getattr(inst, "vars", {}) or {}).items():
                    vars_table[str(k)] = str(v)
        except Exception:  # noqa: BLE001
            pass
        insts.append(entry)
    return {
        "design": f"{library}:{cell}:schematic",
        "instances": insts,
        "substrates": substrates,
        "vars": vars_table,
        "freq": _rf_freq(insts),
        "reference_ohm": _rf_reference_ohm(insts),
    }


def _outline_points(ol) -> list:
    """Outline → [(x, y), ...]。暴露方式在不同构建里不统一，逐个尝试。"""
    for attr in ("points", "vertices", "corners"):
        v = getattr(ol, attr, None)
        if v is not None:
            try:
                return [_xy_point(p) for p in list(v)]
            except Exception:  # noqa: BLE001
                pass
    try:
        return [_xy_point(p) for p in list(ol)]
    except Exception:  # noqa: BLE001
        return []


_LAYOUT_KIND = {"Polygon": "path", "Rect": "rect", "Dot": "dot"}


def _extract_layout(library: str, cell: str) -> dict:
    """读真实 Layout 图形。视图不存在/为空时如实返回，绝不编造几何。"""
    try:
        d = _open_design(library, cell, "layout", write=False)
    except Exception as e:  # noqa: BLE001
        return {"available": False,
                "reason": f"没有 layout 视图或打开失败（{type(e).__name__}: {e}）"}
    try:
        shapes = []
        for s in list(d.shapes):
            kind = _LAYOUT_KIND.get(type(s).__name__, "other")
            bbox = None
            try:
                b = s.bbox
                ll, ur = _xy_point(b.lower_left), _xy_point(b.upper_right)
                bbox = [ll[0], ll[1], ur[0], ur[1]]
            except Exception:  # noqa: BLE001
                pass
            outline = None
            if kind != "dot":
                try:
                    pts = _outline_points(s.get_outline())
                    outline = [[round(x, 4), round(y, 4)] for x, y in pts]
                except Exception:  # noqa: BLE001
                    outline = None
            width = None
            try:
                width = float(getattr(s, "width", None) or 0.0)
            except Exception:  # noqa: BLE001
                pass
            layer = str(getattr(s, "layer_id", "?"))
            shapes.append({"kind": kind, "layer": layer, "bbox": bbox,
                           "outline": outline, "width": width})
        try:
            insts = [{"name": _inst_name(i), "master": _inst_master(i)}
                     for i in list(d.instances or [])]
        except Exception:  # noqa: BLE001
            insts = []
        try:
            terms = [str(getattr(t, "name", "")) for t in (d.terms or [])]
        except Exception:  # noqa: BLE001
            terms = []
        return {"available": True,
                "empty": not shapes and not insts,
                "shapes": shapes, "instances": insts, "terms": terms}
    finally:
        _close_design(d)


def audit_rf(args: dict, ctx=None) -> dict:
    """射频物理审查入口：原理图级（传输线/MTEE/直角连接）+ Layout 级。

    返回的每条 finding 都带「验证状态」；Layout 拿不到时如实标注
    「未完成 Layout 验证」，LineCalc 不可程序化调用时绝不出示臆造的 W/G/L。
    """
    library = args["library"]
    cell = args["cell"]
    _require_workspace()

    d = _open_design(library, cell, "schematic", write=False)
    try:
        inv = _rf_inventory(d, library, cell)
        sch_names = [i["name"] for i in inv["instances"]]
    finally:
        _close_design(d)

    sch = rf_audit.audit_schematic(inv)
    lay_data = _extract_layout(library, cell)
    lay_data["schematic_names"] = sch_names
    lay = rf_audit.analyze_layout(lay_data)

    findings = list(sch["findings"]) + list(lay.get("findings") or [])
    pending = [f for f in findings
               if str(f.get("verification", "")).startswith("未")]
    summary = {
        "n_findings": len(findings),
        "n_error": sum(1 for f in findings if f.get("severity") == "error"),
        "n_warning": sum(1 for f in findings if f.get("severity") == "warning"),
        "n_info": sum(1 for f in findings if f.get("severity") == "info"),
        "n_pending": len(pending),
    }
    return {
        "design": f"{library}:{cell}",
        "principles": sch["principles"],
        "frequency": sch.get("frequency"),
        "tlines": sch.get("tlines", []),
        "layout_verdict": lay.get("verdict"),
        "findings": findings,
        "summary": summary,
        "linecalc": {
            "available": False,
            "evidence": ("keysight.ads Python API 无 LineCalc/合成接口（文档索引 0 命中）；"
                         "安装目录仅有 linecalc.exe 独立 GUI 程序"),
            "how_to": "需要精确合成时请用户在 ADS 里 Tools ▸ LineCalc ▸ Start LineCalc 手工操作",
        },
        "em": lay.get("em") or {
            "available": "emtools.create_empro_view 存在，但本设计暂无可用 EM 流程",
            "note": "EM 仿真自动化未实现，电路与 EM 对比未完成",
            "verified": False,
        },
        "note": ("原理图导线长度只是绘图坐标，不代表微带线物理长度；"
                 "Layout 未生成时本报告不含任何物理铜皮结论"),
    }


# ---------------------------------------------------------------------------
# 结构指纹：VAR 值归一化（纯函数，零 DE 依赖，可离线测试）
# ---------------------------------------------------------------------------

# 独立赋值行：整行就是 "变量名 = 值"（ADS 网表把 VAR 的每个变量写一行）。
# 组件行（如 TL1:n1 n2 TL_MSub W=25 um ...）以实例引用/节点清单开头，
# 不会被这个锚定行首的模式命中 —— 内联参数天然不在归一化范围。
_VAR_ASSIGN_RE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=")
# 裸赋值行（R4）：真实 ADS 网表（generate_netlist, Standard 层次策略）的 VAR 块
# 没有任何 VAR/VAR1/Def Var/Role:Var 关键字头，就是尾部三行裸赋值
# "X=1.0"/"R1=10 Ohm"/"C1=2 pF"。剥值前置条件（见 _structure_netlist_text）：
# 值里不含等号（排双 key/等式混淆）、本行不以续行符 \ 结尾（排控制器续行）、
# 且不在上一行 \ 引出的续行上下文里。
_BARE_ASSIGN_RE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$")
# VAR 关键字行：VAR / Var / var / VAR1 ...（可带 DEF 前缀、任意空白）
_VAR_KEYWORD_RE = re.compile(r"^\s*(?:def\s+)?var[0-9]*\s*$", re.IGNORECASE)
# VAR 角色行：Role: Var / role : var ...（任意空白与大小写）
_VAR_ROLE_RE = re.compile(r"^\s*role\s*:\s*var\s*$", re.IGNORECASE)


def _structure_netlist_text(text: str) -> str:
    """VAR 值归一化：把网表文本变成"只看结构"的文本（纯函数，不动文件）。

    规则（服务优化回路的逐点核对）：
      * VAR 关键字行（VAR/Var/var/VAR1，任意空白）→ 规整成 "VAR"；
      * VAR 角色行（Role: Var，任意空白/大小写）→ 规整成 "Role: Var"；
      * VAR 块内的独立赋值行（"W = 25 um" 这类整行赋值）→ 只保留变量名
        （"W="），值/表达式整个剔除（保持原顺序，R1 既有行为不回退）；
      * **裸赋值行（R4，真实网表格式）**：整行恰一个 key=value 对、值不含
        等号、不以续行符 \\ 结尾、且不在续行上下文 → 归一成 "NAME="；连续被
        剥行作为一组**按行排序**输出（消 VAR 书写顺序敏感，零成本保险）；
      * **续行上下文（R4）**：上一行以 \\ 结尾时，本行是控制器（S_Param:SP1/
        OutputPlan:...）的续行参数（SweepVar="freq"...、Type="Output"...），
        一字不动 —— 它们是控制器参数，绝不能当 VAR 剥；
      * 值里含等号的裸行不剥（保守：与双 key/等式无法区分；带头的 VAR 块
        无此限制）；组件行内联参数本来就不在范围内。

    已知边界：裸 VAR 值若含引号空格（msg="a b"）但不含等号，同样剥值；
    需要值级核对请用默认（含值）指纹模式。
    返回的新文本只用于 exclude_var_values=True 的哈希；原网表不受影响。
    """
    if not text:
        return ""
    out: list[str] = []
    in_var = False
    in_cont = False        # 上一行以续行符 \ 结尾 → 本行是控制器续行
    bare: list[str] = []   # 连续裸赋值剥值组（组内稍后排序输出）

    def _flush_bare() -> None:
        if bare:
            out.extend(sorted(bare))
            bare.clear()

    for raw in text.splitlines(keepends=True):
        m = re.search(r"(\r\n|\n|\r)\Z", raw)
        ending = m.group(1) if m else ""
        body = raw[: len(raw) - len(ending)]
        cont = body.rstrip().endswith("\\")  # 容忍 \ 后尾随空格的书写噪声
        if _VAR_KEYWORD_RE.match(body):
            _flush_bare()
            in_var = True
            out.append("VAR" + ending)
            in_cont = cont
        elif _VAR_ROLE_RE.match(body):
            _flush_bare()
            out.append("Role: Var" + ending)
            in_cont = cont
        elif in_var and _VAR_ASSIGN_RE.match(body):
            name = _VAR_ASSIGN_RE.match(body).group(1)
            out.append(name + "=" + ending)
            in_cont = cont
        else:
            m_bare = _BARE_ASSIGN_RE.match(body)
            if (m_bare is not None and not in_var and not in_cont
                    and not cont and "=" not in m_bare.group(2)):
                # 真实网表的尾部裸 VAR 行：剥值入组（组内排序后输出）
                bare.append(m_bare.group(1) + "=" + ending)
                in_cont = False
            else:
                _flush_bare()
                out.append(raw)
                in_cont = cont
            # 任何别的非空行都结束 VAR 块（组件行/控制器行/注释……）
            if body.strip():
                in_var = False
    _flush_bare()
    return "".join(out)


def design_fingerprint(args: dict, ctx=None) -> dict:
    """只读：返回当前工作区信息、指定设计的网表指纹，以及模型依赖指纹。

    用途：结果页"结果复用"的版本验证 —— 发布结果时记录仿真时的网表指纹，
    复用前重算一次，不一致说明设计（参数/结构/VAR）已经变化，旧数据集
    不能再代表当前设计。同时带回工作区路径，防止跨工作区误操作同名设计。

    **两种指纹模式（exclude_var_values，默认 False）**
    ------------------------------------------
    默认（含值指纹）：网表哈希覆盖 VAR 值 —— 服务"结果复用"防过期：
    参数变了旧数据集就作废，指纹必须跟着变。

    exclude_var_values=True（结构指纹）：哈希前把 VAR 行归一化（_structure_
    netlist_text：只保留变量名、剔除值，大小写/空白变体一并抹平）。参数值
    变化不再改变指纹 —— 服务优化回路逐点核对：参数扫描正是优化本身，不能
    误报 design_changed；结构/控制器/模型变化仍会触发。

    注意：组件行内联参数（如 TL1 行上的 W=25 um）不在归一化范围 ——
    优化/验收 fixture 必须把被扫参数放在 VAR 里参数化，别写死在组件行上。

    **模型依赖指纹（include_models=True）**
    ------------------------------------------
    网表指纹只覆盖网表**文本**。原厂模型的情况是：用户把同一个 .s2p 路径上
    的文件换成新版（原厂重新下载、版本升级、改了偏压条件），网表一个字都不会
    变，但仿真结果完全不同 —— 只比网表会复用出一份过期结论。

    所以这里额外扫一遍设计里引用到的模型文件，返回 ``model_deps``：

        none        没有外部模型依赖；
        complete    依赖全部解析到盘上真实文件并算出内容哈希；
        incomplete  有依赖解析不出来（相对路径 / VAR 表达式 / 层次子图
                    打不开 / 只能用 Design Kit 套件级保守指纹）；
        missing     记录过的模型文件现在不在盘上了。

    拿不到就算不出来，**不返回猜的值**：调用方按保守策略决定是否复用
    （宁可重跑，也不要给错结果）。``model_fingerprint`` 是兼容旧字段的
    "路径 → 内容哈希"字典。
    """
    library = args["library"]
    cell = args["cell"]
    view = args.get("view") or "schematic"
    exclude = bool(args.get("exclude_var_values"))
    name = f"{library}:{cell}:{view}"

    ws = _require_workspace()
    out = {
        "workspace": {
            "name": str(getattr(ws, "name", "") or ""),
            "path": str(getattr(ws, "path", "") or ""),
        },
    }
    design = _open_design(library, cell, view, write=False)
    try:
        try:
            netlist = design.generate_netlist()
        except Exception as e:
            # 指纹拿不到就明说 —— 绝不能返回一个空指纹让调用方误判"没变"
            out["error"] = f"网表生成失败：{type(e).__name__}: {e}"
            out["design_version"] = {}
            return out
        if args.get("include_models"):
            # 设计还开着，正好做需要 DE 对象的那一半（层次展开、VAR 求值）
            plan = _model_dep_plan(design, netlist, ws, library)
            evidence = model_deps.finalize(plan)
            out["model_deps"] = evidence
            out["model_fingerprint"] = evidence.get("model_fingerprint") or {}
    finally:
        _close_design(design)
    netlist = netlist if isinstance(netlist, str) else str(netlist)
    if exclude:
        # 结构指纹模式：VAR 值不参与哈希（两种模式的语义见函数 docstring）
        netlist = _structure_netlist_text(netlist)
    out["design_version"] = _netlist_version(netlist)
    out["design_ref"] = name
    return out


# ---------------------------------------------------------------------------
# 模型依赖指纹（实现见 model_deps；这里只提供"要开设计"的那两个回调）
# ---------------------------------------------------------------------------

# 这些 cell 没有下层电路可展开（控制器 / 端口 / 地 / 变量），跳过能省掉
# 一堆注定失败的子图打开，也避免 hierarchy.failed 里全是噪音。
_NO_DESCEND_CELLS = set(_SIM_CONTROLLERS) | set(_PORT_CELLS) | set(_GND_MASTERS) | {
    "VAR", "VAR1", "MSUB", "MSUB1", "Options", "Eqn", "MeasEqn", "Note",
    "Text", "NodeSet", "Stim", "SweepPlan", "OutputPlan", "Optim", "Goal",
    "ParameterSweep", "DisplayTemplate",
}


def _library_roots(ws) -> dict:
    """库名 -> 盘上路径（Design Kit 套件级保守指纹用）。

    路径优先取**套件根**（往上最多找两级含 ``lib.defs`` 的目录）—— 套件根
    才是"整个套件"的粒度；找不到就退回库目录本身（粒度更细，但仍是保守的）。
    """
    out: dict = {}
    try:
        libs = list(ws.libraries or [])
    except Exception:  # noqa: BLE001
        return out
    for lib in libs:
        try:
            lib_name = str(getattr(lib, "name", "") or "")
            path = str(getattr(lib, "path", "") or getattr(lib, "lib_path", "") or "")
        except Exception:  # noqa: BLE001
            continue
        if not lib_name or not path:
            continue
        absolute = os.path.abspath(path)
        # 往上最多找两级带 lib.defs 的目录 = 套件根；找不到就**保持库目录
        # 本身**（绝不退到工作区根 —— 那会把整个工作区当成套件去算指纹）
        root = absolute
        probe = absolute
        for _ in range(2):
            parent = os.path.dirname(probe)
            if not parent or parent == probe:
                break
            if os.path.isfile(os.path.join(parent, "lib.defs")):
                root = parent
                break
            probe = parent
        out[lib_name] = root
        out.setdefault(lib_name.lower(), root)
    return out


def _model_dep_inventory(design) -> tuple[list, dict]:
    """只读取依赖解析使用的实例参数和 VAR，无需原理图引脚坐标。"""
    entries, vars_table = [], {}
    for inst in list(design.instances or []):
        entries.append({
            "name": _inst_name(inst),
            "master": _inst_master(inst),
            "params": _inst_params(inst),
        })
        try:
            if getattr(inst, "is_var_instance", False):
                for k, v in dict(getattr(inst, "vars", {}) or {}).items():
                    vars_table[str(k)] = str(v)
        except Exception:  # noqa: BLE001
            pass
    return entries, vars_table


def _model_dep_descend(library: str):
    """层次展开回调：打开 ``lib:cell:schematic`` 取其子图清单。

    只在**主线程**调用（``keysight.ads.de`` 的设计对象不能跨线程用）。
    返回 None = 这个 cell 没有可展开的原理图（基本件，正常现象）；
    真的出错就抛出去 —— 由 collect_plan 记进 hierarchy.failed，
    让"有子图但打不开"和"压根没有子图"分得开。
    """
    def _sub(cell, lib):
        lib_name = str(lib or library or "")
        if not lib_name or not cell or cell in _NO_DESCEND_CELLS:
            return None
        design = _open_design(lib_name, cell, "schematic", write=False)
        try:
            try:
                entries, vars_table = _model_dep_inventory(design)
            except Exception as e:  # noqa: BLE001
                raise RuntimeError(f"{type(e).__name__}: {e}") from e
            if not entries:
                return None
            return {"instances": entries, "vars": vars_table, "library": lib_name}
        finally:
            _close_design(design)
    return _sub


def _netlist_libraries(netlist_text) -> list:
    """网表里显式写出的库名（``#load "lib", "cell"`` / ``library="lib"``）。

    套件的 AEL 模型在网表里就是以这种形式引入的 —— 这是"这个设计用了哪个
    套件"的可靠证据（比从元件对象上反查库归属可靠）。
    """
    text = str(netlist_text or "")
    out = []
    for pattern in (r'#\s*load\s+"([^"]+)"', r'\blibrary\s*=\s*"([^"]+)"',
                    r'\blib\s*=\s*"([^"]+)"'):
        for name in re.findall(pattern, text, re.I):
            name = str(name or "").strip()
            if name and name not in out:
                out.append(name)
    return out


def _model_dep_plan(design, netlist_text, ws, library: str) -> dict:
    """阶段一：设计还开着时把模型依赖解析成"待哈希清单"（不读文件内容）。"""
    ws_path = str(getattr(ws, "path", "") or "")
    try:
        instances, vars_table = _model_dep_inventory(design)
    except Exception as e:  # noqa: BLE001 — 取不到实例清单就如实记一条
        return {"workspace": ws_path, "library": library, "instances_scanned": 0,
                "declared": [], "resolved": [], "unresolved": [], "kits": [],
                "hierarchy": {"expanded": [], "failed": [
                    {"cell": library, "library": library,
                     "reason": f"实例清单读取失败: {type(e).__name__}: {e}"}]},
                "notes": [f"模型依赖扫描失败，按无法解析处理: {type(e).__name__}: {e}"]}
    try:
        return model_deps.collect_plan(
            instances, netlist_text=netlist_text or "", workspace=ws_path,
            var_table=vars_table, library=library,
            library_roots=_library_roots(ws),
            descend=_model_dep_descend(library),
            ignored_cells=_NO_DESCEND_CELLS,
            kit_libraries=[library] + _netlist_libraries(netlist_text),
        )
    except Exception as e:  # noqa: BLE001 — 扫描本身出错绝不能挡住仿真
        return {"workspace": ws_path, "library": library,
                "instances_scanned": len(instances),
                "declared": [], "resolved": [], "unresolved": [{
                    "raw": "(扫描失败)", "param": "", "instances": [],
                    "origins": ["scan"], "master": "", "library": library,
                    "reason": f"scan_failed:{type(e).__name__}", "tried": []}],
                "kits": [], "hierarchy": {"expanded": [], "failed": []},
                "notes": [f"模型依赖扫描失败: {type(e).__name__}: {e}"]}


DISPATCH = {
    "get_workspace_info": get_workspace_info,
    "open_workspace": open_workspace,
    "create_workspace": create_workspace,
    "list_workspaces": list_workspaces,
    "list_designs": list_designs,
    "get_design_variables": get_design_variables,
    "set_design_variables": set_design_variables,
    "build_schematic": build_schematic,
    "check_connections": check_connections,
    "run_simulation": run_simulation,
    "read_dataset": read_dataset,
    "read_traces": read_traces,
    "open_schematic": open_schematic,
    "run_python": run_python,
    "audit_rf": audit_rf,
    "design_fingerprint": design_fingerprint,
    # 从子电路原理图的编号端子生成真实 symbol 视图（器件模型库导入用）
    "create_component_symbol": create_component_symbol,
    # 在真 DDS 窗口打开 .dds（P3，契约 §14.1）：exec_python 桥 → startfile
    # 兜底，全部 fail-soft；keysight 在函数内延迟 import，离线可测
    "open_data_display": dds_open.open_data_display,
}

# 原厂模型包工具：实现全在 model_ops（同一套 attach / 只读浏览 / 验证逻辑），
# 这里只做转发 —— 保持 DISPATCH 是"全部工具名"的唯一清单，
# toolserver 的 pump 只认这张表。
#
# 键必须与 backend/model_tools.py 实际派发的名字一致：后端调的是
# attach_design_kit / list_vendor_models / get_vendor_model_info /
# validate_model_import，少一个后端就会拿到"未知工具"。其余四个是语义
# 更细的别名，共用同一批实现，不是两套代码。
DISPATCH.update(model_ops.HANDLERS)
