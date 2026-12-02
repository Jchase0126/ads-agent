"""draw.io 打开工具（2026-11-05）：把图内容压进 app.diagrams.net 的
#create URL 并用系统默认浏览器打开。

这是对 diagrams.net **公开 URL 协议**的独立 Python 实现（encodeURIComponent
→ raw DEFLATE → base64 → #create={type,compressed,data} hash），不引入
drawio-engineering-mcp（AGPL-3.0）的任何代码。

隐私：图内容会随 URL 发送给 diagrams.net（HTTPS 传输，但内容离开本机）。
默认拒绝，需在 config.ini 里加 `allow_drawio_cloud = true`（[agent] 段）
才放行；每次调用都会在返回体里带上这个提示，方便模型向用户解释。
"""

from __future__ import annotations

import base64
import subprocess
import urllib.parse
import zlib

_DRAWIO_BASE = "https://app.diagrams.net/"
#: JS encodeURIComponent 的保留字口径：A-Za-z0-9 - _ . ! ~ * ' ( )
_SAFE = "-_.!~*'()"


def drawio_url(content: str, *, dark: bool = False) -> str:
    """把 mxGraphModel / Mermaid / CSV 文本压进 draw.io 的 #create URL。"""
    if not content or not content.strip():
        raise ValueError("content 为空：需要 mxGraphModel XML / Mermaid / CSV 文本")
    encoded = urllib.parse.quote(content, safe=_SAFE)
    raw = zlib.compressobj(level=6, wbits=-15)  # raw DEFLATE == pako.deflateRaw
    packed = base64.b64encode(raw.compress(encoded.encode("utf-8"))
                              + raw.flush()).decode("ascii")
    create = '{"type":"xml","compressed":true,"data":"%s"}' % packed
    params = ["grid=0", "pv=0", "border=10", "edit=_blank"]
    if dark:
        params.append("dark=1")
    return _DRAWIO_BASE + "?" + "&".join(params) + "#create=" + urllib.parse.quote(
        create, safe="")


def open_in_drawio(cfg: dict, args: dict) -> dict:
    """本地工具入口。args: {content: str, dark?: bool}"""
    allowed = (cfg or {}).get("allow_drawio_cloud") is True
    if not allowed:
        return {
            "error": "draw.io 云端打开被默认关闭：图内容会作为 URL 发送到 "
                     "app.diagrams.net（离开本机）。机密设计请勿开启。",
            "hint": "确认要在 config.ini 的 [agent] 段加 "
                    "allow_drawio_cloud = true 后重启后端；或改用 "
                    "annotate_rf_chain 把链路图直接画进 ADS 原理图第二象限",
        }
    content = str(args.get("content") or "")
    try:
        url = drawio_url(content, dark=bool(args.get("dark")))
    except ValueError as e:
        return {"error": str(e)}
    try:
        import os
        if os.name == "nt":
            os.startfile(url)  # type: ignore[attr-defined]  # noqa: S606
        elif os.uname().sysname == "Darwin":
            subprocess.Popen(["open", url])
        else:
            subprocess.Popen(["xdg-open", url])
    except OSError as e:
        return {"error": f"打开浏览器失败: {e}", "url": url}
    return {"ok": True, "url_bytes": len(url),
            "note": "已在默认浏览器打开 draw.io；URL 含完整图内容（已压缩）"}
