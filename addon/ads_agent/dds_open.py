# -*- coding: utf-8 -*-
"""在真 DDS 窗口打开 .dds 文件（P3，契约 §14.1，2026-11-05）。

两级策略，全部 fail-soft（返回 dict，绝不抛给调用方）：

1. **进程内桥**（ADS 在跑且 DDS 在线）：``keysight.ads.de.app.dds.exec_python``，
   内部走 ``ael.call.de_call_dds_ael_function("python_exec_and_eval", ...)``。
   import 必须函数内延迟（§0 铁律 1）：模块顶层只允许标准库，没有 keysight
   包时本模块必须可以被 import（离线测试 / run_tests 的前提）。
2. **文件关联兜底**：``os.startfile(dds_path)``（Windows 把 .dds 关联给
   hpeesofdds）。

入参 ``{"dds_path": 绝对路径}``；返回
``{"ok": True, "how": "exec_python"|"startfile"}`` 或 ``{"ok": False, "reason": 人话}``。
"""

from __future__ import annotations

import os


def _bad(reason: str) -> dict:
    return {"ok": False, "reason": reason}


def _validate_path(args: dict):
    """校验 dds_path；不合法时返回错误 dict，合法返回 None。文案风格照
    backend build_data_display / /dds/suggest 的既有校验（缺参点名参数、
    相对路径点名绝对路径、不存在点名文件）。"""
    raw = args.get("dds_path") if isinstance(args, dict) else None
    path = raw.strip() if isinstance(raw, str) else ""
    if not path:
        return _bad("open_data_display 需要 dds_path 参数：.dds 文件的绝对路径"
                    "（build_data_display / dds_runner 返回的 dds_path）")
    if not os.path.isabs(path):
        return _bad(f"dds_path 必须是绝对路径，收到 {path!r}；请原样传"
                    " build_data_display 返回的 dds_path")
    if not os.path.isfile(path):
        return _bad(f"dds_path 不存在：{path}；请先确认该 .dds 已生成在磁盘上")
    return None


def open_data_display(args: dict, ctx=None) -> dict:
    """在真 DDS 窗口打开 ``args["dds_path"]``。

    ctx 是 toolserver.JobContext，与本工具无状态交互（签名与 ads_ops 其余
    工具保持一致，仅占位）。§14.3：exec_python 级若预计超 2s 应由调用方
    （注册层）决定走 ctx.deferred；本函数本身不做线程调度。
    """
    bad = _validate_path(args)
    if bad:
        return bad
    path = args["dds_path"].strip()

    # ---- 1) 进程内桥：延迟 import（§0 铁律 1），任何失败静默落到 2) ----
    try:
        from keysight.ads.de.app import dds as dds_app

        cmd = ("from keysight.ads.dds import open_dds_file\n"
               f"f = open_dds_file(r'{path}')")
        dds_app.exec_python(cmd)
        return {"ok": True, "how": "exec_python", "dds_path": path}
    except Exception:  # noqa: BLE001 — 桥不可用/DDS 不在线，静默兜底
        pass

    # ---- 2) 文件关联兜底 ----
    starter = getattr(os, "startfile", None)
    if starter is None:
        return _bad(f"当前环境既没有 ADS 进程内桥，也没有 os.startfile"
                    f"（仅 Windows 提供），无法打开 {path}；请在 ADS 里手动"
                    "打开该 Data Display")
    try:
        starter(path)
        return {"ok": True, "how": "startfile", "dds_path": path}
    except Exception as e:  # noqa: BLE001
        return _bad(f"打开 Data Display 窗口失败：{type(e).__name__}: {e}；"
                    f"可尝试在 ADS 里手动打开 {path}")
