"""通过 stdio 调用用户安装的 rftools-mcp MCP 服务器。

为什么不用 MCP SDK：项目后端是 OpenAI 风格 function calling，只差"调到
rftools 的 3 个元工具"这一层。MCP stdio 传输就是逐行 JSON-RPC 2.0，百行内
自己写比引入一整套 SDK 依赖干净得多（零第三方依赖，全部标准库）。

服务器是纯离线计算（逆向确认：bundle 里没有任何网络调用），197 个计算器
公式全在本地 JS 里；返回值里的 rftools.io 链接只是拼出来的字符串。

生命周期：懒启动（第一次调用才 spawn）；进程崩溃/退出后下次调用自动重启；
不提供显式 shutdown —— 子进程随后端进程退出而退出（stdin 管道关闭）。
"""

from __future__ import annotations

import json
import math
import os
import queue
import shutil
import subprocess
import threading

import adslog
import paths

log = adslog.get("backend.mcp_bridge")

_MCP_PROTOCOL_VERSION = "2024-11-05"
_RPC_TIMEOUT_S = 30.0
TOOL_NAMES = frozenset({"list_rf_calculators", "rf_calc_info", "rf_quick_calc"})

_lock = threading.Lock()
_client: "McpStdio | None" = None
_calcs_cache: list | None = None


class McpBridgeError(RuntimeError):
    """桥接层错误（node 缺失 / 服务器崩溃 / 协议异常）。统一被捕获成 error dict。"""


def _server_script() -> str:
    """定位显式配置、用户安装或开发目录里的 MCP 服务器。"""
    override = os.environ.get("ADS_AGENT_RFTOOLS_SCRIPT", "").strip()
    if override:
        if os.path.isfile(override):
            return os.path.abspath(override)
        raise McpBridgeError(f"ADS_AGENT_RFTOOLS_SCRIPT 指向的文件不存在：{override}")

    installed = os.path.join(paths.data_root(), "rftools", "node_modules",
                             "rftools-mcp", "dist", "mcp-server.cjs")
    if os.path.isfile(installed):
        return os.path.abspath(installed)

    here = os.path.dirname(os.path.abspath(__file__))
    vendor_dir = os.path.join(os.path.dirname(here), "vendor", "rftools-mcp")
    script = os.path.join(vendor_dir, "mcp-server.cjs")
    modules = os.path.join(vendor_dir, "node_modules")
    if (os.path.isfile(script)
            and os.path.isdir(os.path.join(modules, "@modelcontextprotocol", "sdk"))
            and os.path.isdir(os.path.join(modules, "zod"))):
        return script

    raise McpBridgeError(
        "尚未配置可选的 rftools-mcp 计算器。请按《安装说明》安装，"
        "或用 ADS_AGENT_RFTOOLS_SCRIPT 指向已有的 MCP 服务器入口。")


def _node_exe() -> str:
    exe = (os.environ.get("ADS_AGENT_NODE") or "").strip()
    if exe and os.path.isfile(exe):
        return os.path.abspath(exe)
    found = shutil.which("node")
    if not found:
        raise McpBridgeError(
            "本机没有 node（需要 Node ≥18）——rftools 计算器工具不可用。"
            "安装 Node.js 后重试，或用环境变量 ADS_AGENT_NODE 指向 node.exe。")
    return found


def available() -> bool:
    """检查当前环境能否定位解释器和服务器入口。"""
    try:
        _server_script()
        _node_exe()
    except McpBridgeError:
        return False
    return True


class McpStdio:
    """一个 MCP stdio 服务器子进程的最小客户端。"""

    def __init__(self, cmd: list[str]):
        self._proc = subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, encoding="utf-8",
            cwd=os.path.dirname(cmd[-1]))
        self._id = 0
        try:
            self._rpc("initialize", {
                "protocolVersion": _MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "ads-agent", "version": "1.0.0"},
            })
            self._exchange({"jsonrpc": "2.0", "method": "notifications/initialized"})
        except Exception:
            self.close()
            raise

    def close(self) -> None:
        if self._proc.poll() is None:
            self._proc.kill()
        try:
            self._proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            log.warning("rftools 子进程未及时退出")
            return
        self._proc.stdin.close()
        self._proc.stdout.close()

    # -- 底层 ------------------------------------------------------------

    def _send(self, msg: dict) -> None:
        assert self._proc.stdin is not None
        self._proc.stdin.write(json.dumps(msg, allow_nan=False) + "\n")
        self._proc.stdin.flush()

    def _recv(self, want_id: int) -> dict:
        while True:
            line = self._proc.stdout.readline()  # type: ignore[union-attr]
            if not line:
                raise McpBridgeError("rftools 服务器进程意外退出")
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue  # 非 JSON 行（启动噪音）忽略
            if isinstance(msg, dict) and msg.get("id") == want_id:
                if "error" in msg:
                    raise McpBridgeError(f"rftools 返回错误: {msg['error']}")
                result = msg.get("result")
                if not isinstance(result, dict):
                    raise McpBridgeError("rftools 返回了无效的 JSON-RPC result")
                return result

    def _exchange(self, msg: dict, want_id: int | None = None) -> dict:
        # Windows 的匿名管道不能用 select。在线程中读写，调用端独立计时，
        # 超时后关闭子进程，解除阻塞中的管道读写。
        replies = queue.Queue(maxsize=1)

        def io():
            try:
                self._send(msg)
                replies.put(self._recv(want_id) if want_id is not None else {})
            except Exception as exc:
                replies.put(exc)

        threading.Thread(target=io, daemon=True, name="rftools-stdio").start()
        try:
            reply = replies.get(timeout=_RPC_TIMEOUT_S)
        except queue.Empty:
            raise McpBridgeError(f"rftools 服务器响应超时（{_RPC_TIMEOUT_S:g}s）") from None
        if isinstance(reply, Exception):
            raise McpBridgeError(str(reply)) from reply
        return reply

    def _rpc(self, method: str, params: dict | None) -> dict:
        self._id += 1
        return self._exchange({"jsonrpc": "2.0", "id": self._id,
                               "method": method, "params": params or {}}, self._id)

    # -- MCP 面 ----------------------------------------------------------

    def call_tool(self, name: str, args: dict) -> dict:
        result = self._rpc("tools/call", {"name": name, "arguments": args})
        content = result.get("content")
        text = "".join(c["text"] for c in content
                       if isinstance(c, dict) and isinstance(c.get("text"), str)
                       ) if isinstance(content, list) else ""
        out = result.get("structuredContent")
        if not isinstance(out, dict) and text:
            try:
                out = json.loads(text)
            except json.JSONDecodeError:
                out = {"raw": text}
        if result.get("isError"):
            if not isinstance(out, dict) or not out.get("error"):
                msg = (out.get("error") if isinstance(out, dict) else None) \
                    or (text.strip() or "工具执行失败")
                out = {"error": msg}
        if isinstance(out, dict):
            return out
        if isinstance(out, list) and name == "list_calculators":
            return {"calculators": out}
        raise McpBridgeError("rftools 返回了无效的工具结果")


def _call(name: str, args: dict) -> dict:
    """共享 stdio 客户端从启动到完整收发都串行化。"""
    global _client
    with _lock:
        try:
            if _client is not None and _client._proc.poll() is not None:
                _client.close()
                _client = None
            if _client is None:
                _client = McpStdio([_node_exe(), _server_script()])
            return _client.call_tool(name, args)
        except (McpBridgeError, OSError) as exc:
            client, _client = _client, None
            if client is not None:
                try:
                    client.close()
                except OSError:
                    log.exception("关闭 rftools 子进程失败")
            return {"error": str(exc)}


# ---------------------------------------------------------------------------
# 三个对外入口（tools.py / agent.py 调这里）
# ---------------------------------------------------------------------------

VALID_CATEGORIES = ("rf", "pcb", "power", "signal", "antenna", "general",
                    "motor", "protocol", "emc", "thermal", "sensor",
                    "unit-conversion", "audio")


def list_calculators(args: dict) -> dict:
    """列出计算器（可按类别过滤）。全表在首次成功后缓存 —— LLM 反复调
    list 时不该每次都烧一遍 200 行 JSON。"""
    global _calcs_cache
    category = args.get("category", "")
    if not isinstance(category, str):
        return {"error": "category 必须是字符串"}
    category = category.strip()
    if category and category not in VALID_CATEGORIES:
        return {"error": f"未知类别 {category!r}；有效类别: "
                         f"{', '.join(VALID_CATEGORIES)}"}
    listing = _calcs_cache
    if listing is None:
        listing = _call("list_calculators", {})
        if listing.get("error"):
            return listing
        if not isinstance(listing.get("calculators"), list):
            return {"error": "rftools 返回的计算器清单格式无效"}
        _calcs_cache = listing
    if category:
        listing = {"category": category,
                   "calculators": [c for c in listing["calculators"]
                                   if isinstance(c, dict) and c.get("category") == category]}
    return listing


def calculator_info(args: dict) -> dict:
    slug = args.get("slug")
    if not isinstance(slug, str) or not slug.strip():
        return {"error": "需要 slug 参数（计算器名，如 microstrip-impedance）"}
    return _call("get_calculator_info", {"slug": slug.strip()})


def run_calculation(args: dict) -> dict:
    slug = args.get("slug")
    inputs = args.get("inputs")
    if not isinstance(slug, str) or not slug.strip():
        return {"error": "需要 slug 参数（计算器名，如 microstrip-impedance）"}
    if not isinstance(inputs, dict):
        return {"error": "inputs 必须是 {输入名: 数值} 字典"}
    if not inputs:
        return {"error": "inputs 为空或不含数值项；先调 rf_calc_info 看"
                         "该计算器需要哪些输入名"}
    for name, value in inputs.items():
        try:
            valid = type(value) in (int, float) and math.isfinite(value)
        except OverflowError:
            valid = False
        if not valid:
            return {"error": f"inputs.{name} 必须是有限数值"}
    return _call("run_calculation", {"slug": slug.strip(), "inputs": inputs})
